"""快慢双队列调度器：图文/文字并发秒出，视频严格单线程串行护显存。"""
from __future__ import annotations

import re
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Callable

from loguru import logger

from kb_daemon.config import Settings
from kb_daemon.db import StateDB
from kb_daemon.llm_deepseek import DeepSeekClient
from kb_daemon.net_proxy import format_overseas_timeout_hint, resolve_active_proxy
from kb_daemon.processors.article_pipeline import RedirectToVideoError, process_article
from kb_daemon.processors.text_pipeline import process_text_note
from kb_daemon.processors.video_pipeline import process_video
from kb_daemon.router import classify_url, expand_and_canonicalize_url, parse_message
from kb_daemon.scrapers.web_headless import ScrapedArticle
from kb_daemon.vault_writer import append_remark_to_note


class TaskScheduler:
    """管理快队列（图文/文字/备注）与慢队列（视频串行）。"""

    def __init__(
        self,
        *,
        settings: Settings,
        db: StateDB,
        llm: DeepSeekClient,
        reply_fn: Callable[[str, str], str | None],
    ) -> None:
        self.settings = settings
        self.db = db
        self.llm = llm
        self.reply_fn = reply_fn
        self.fast_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="kb-fast")
        self.video_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="kb-video")

    def shutdown(self) -> None:
        self.fast_pool.shutdown(wait=False, cancel_futures=True)
        self.video_pool.shutdown(wait=False, cancel_futures=True)

    def submit_unsupported_message(
        self,
        *,
        feishu_msg_id: str,
        chat_id: str,
        msg_type: str,
        label: str,
    ) -> bool:
        """幂等处理图片/语音/文件等不支持的消息类型，明确回执提示不静默吃消息。"""
        is_new = self.db.enqueue_task_if_new(
            feishu_msg_id=feishu_msg_id,
            chat_id=chat_id,
            parent_msg_id=None,
            raw_text=f"[unsupported:{msg_type}]",
            remark_text=None,
        )
        if not is_new:
            return False
        self.db.update_task_status(feishu_msg_id, "done")
        self.fast_pool.submit(
            self._safe_reply,
            feishu_msg_id,
            f"ℹ️ 暂不支持处理「{label}」消息，请发送文字、链接或带链接的卡片。",
        )
        return True

    def submit_message(
        self,
        *,
        feishu_msg_id: str,
        chat_id: str,
        raw_text: str,
        parent_msg_id: str | None = None,
        parent_raw_text: str | None = None,
    ) -> bool:
        """幂等入队并分流至快队列或视频串行队列。"""
        parsed = parse_message(raw_text)
        is_new = self.db.enqueue_task_if_new(
            feishu_msg_id=feishu_msg_id,
            chat_id=chat_id,
            parent_msg_id=parent_msg_id,
            raw_text=raw_text,
            remark_text=parsed.remark,
        )
        if not is_new:
            logger.info(f"消息 {feishu_msg_id} 已在账本中，跳过重复入队")
            return False
        self._dispatch_message_payload(
            feishu_msg_id=feishu_msg_id,
            raw_text=raw_text,
            parent_msg_id=parent_msg_id,
            parent_raw_text=parent_raw_text,
        )
        return True

    def replay_unfinished_tasks(self, resolver_fn: Callable[[str | None], tuple[str | None, str | None]] | None = None) -> int:
        """重启恢复上次中断遗留的 running / pending 任务。"""
        pending = self.db.recover_unfinished_tasks()
        for row in pending:
            p_id = row.get("parent_msg_id")
            p_text = None
            if p_id and resolver_fn is not None:
                p_id, p_text = resolver_fn(p_id)
            self._dispatch_message_payload(
                feishu_msg_id=str(row["feishu_msg_id"]),
                raw_text=str(row["raw_text"]),
                parent_msg_id=p_id,
                parent_raw_text=p_text,
            )
        if pending:
            logger.info(f"已恢复重放 {len(pending)} 条未完成历史任务")
        return len(pending)

    def _dispatch_message_payload(
        self,
        *,
        feishu_msg_id: str,
        raw_text: str,
        parent_msg_id: str | None = None,
        parent_raw_text: str | None = None,
    ) -> None:
        parsed = parse_message(raw_text)

        # 若为引用回复：支持直接命中原消息 ID 或机器人回执 ID
        if parent_msg_id:
            existing_notes, _resolved_user_id = self.db.find_notes_by_msg_or_reply(parent_msg_id)
            if existing_notes:
                self.fast_pool.submit(
                    self._handle_reply_remark,
                    feishu_msg_id=feishu_msg_id,
                    remark=raw_text.strip(),
                    notes=existing_notes,
                )
                return

            # 若原消息仍在解析中（pending/running），友好提示等待，绝不触发原链接重复解析
            parent_status = self.db.get_task_status(parent_msg_id)
            if parent_status in {"pending", "running"}:
                self.db.update_task_status(feishu_msg_id, "done")
                self.fast_pool.submit(
                    self._safe_reply,
                    feishu_msg_id,
                    "⏳ 原消息仍在解析中，请稍候完成后再引用补备注。",
                )
                return

            if parent_raw_text:
                combined = f"{parent_raw_text.strip()} // {raw_text.strip()}"
                parsed = parse_message(combined)

        if not parsed.urls:
            if parsed.clean_text or parsed.remark:
                self.fast_pool.submit(
                    self._handle_text_task,
                    feishu_msg_id=feishu_msg_id,
                    clean_text=parsed.clean_text or (parsed.remark or ""),
                    remark=parsed.remark if parsed.clean_text else None,
                )
            else:
                self.db.update_task_status(feishu_msg_id, "done")
            return

        # 含链接消息：先在快队列展开短链与判定形态，视频再投递到视频单线程队列
        self.fast_pool.submit(
            self._dispatch_urls_task,
            feishu_msg_id=feishu_msg_id,
            urls=parsed.urls,
            remark=parsed.remark,
        )

    def _safe_reply(self, feishu_msg_id: str, text: str, *, track_user_msg_id: str | None = None) -> None:
        try:
            reply_id = self.reply_fn(feishu_msg_id, text)
            if reply_id and track_user_msg_id:
                self.db.record_bot_reply(reply_id, track_user_msg_id)
        except Exception as exc:
            logger.warning(f"飞书回执发送失败 ({feishu_msg_id}): {exc}")

    def _format_failure_reply(self, prefix: str, exc: Exception, *, target_url: str = "") -> str:
        msg = str(exc)
        if "连接海外超时，请确认代理或 TUN 已开启后重发" in msg:
            return f"❌ {msg}"
        active_proxy = resolve_active_proxy(self.settings.proxy_override)
        if target_url:
            hint = format_overseas_timeout_hint(target_url, exc, active_proxy=active_proxy)
            if hint:
                return f"❌ {hint}"
        return f"❌ {prefix}：{exc}"

    def _handle_reply_remark(self, *, feishu_msg_id: str, remark: str, notes: list) -> None:
        self.db.update_task_status(feishu_msg_id, "running")
        try:
            updated_names: list[str] = []
            for n in notes:
                ok = append_remark_to_note(Path(n.note_path), remark)
                if ok:
                    self.db.append_note_remark_record(n.id, remark)
                    updated_names.append(Path(n.note_path).name)
            self.db.update_task_status(feishu_msg_id, "done")
            if updated_names:
                origin_msg_id = notes[0].feishu_msg_id
                self._safe_reply(
                    feishu_msg_id,
                    f"✅ 已将备注追加至：{'、'.join(updated_names)}",
                    track_user_msg_id=origin_msg_id,
                )
            else:
                self._safe_reply(feishu_msg_id, "⚠️ 原笔记文件未找到，无法追加备注。")
        except Exception as exc:
            logger.exception("追加备注失败")
            self.db.update_task_status(feishu_msg_id, "failed", error_msg=str(exc))
            self._safe_reply(feishu_msg_id, f"❌ 追加备注失败：{exc}")

    def _handle_text_task(self, *, feishu_msg_id: str, clean_text: str, remark: str | None) -> None:
        self.db.update_task_status(feishu_msg_id, "running")
        try:
            note_path, title = process_text_note(
                clean_text=clean_text,
                remark=remark,
                settings=self.settings,
                llm=self.llm,
            )
            self.db.record_note(
                feishu_msg_id=feishu_msg_id,
                canonical_url=None,
                content_type="text",
                title=title,
                note_path=note_path,
                asset_dir=None,
                remark=remark,
            )
            self.db.update_task_status(feishu_msg_id, "done")
            self._safe_reply(
                feishu_msg_id,
                f"✅ 文字摘录已归档：{note_path.name}",
                track_user_msg_id=feishu_msg_id,
            )
        except Exception as exc:
            logger.exception("文字摘录处理失败")
            self.db.update_task_status(feishu_msg_id, "failed", error_msg=str(exc))
            self._safe_reply(feishu_msg_id, self._format_failure_reply("文字摘录处理失败", exc))

    def _dispatch_urls_task(self, *, feishu_msg_id: str, urls: list[str], remark: str | None) -> None:
        self.db.update_task_status(feishu_msg_id, "running")
        article_items: list[str] = []
        video_items: list[str] = []
        video_scraped_map: dict[str, ScrapedArticle] = {}
        replies: list[str] = []
        current_url = urls[0] if urls else ""

        try:
            for raw_url in urls:
                current_url = raw_url
                canon = expand_and_canonicalize_url(raw_url, proxy_override=self.settings.proxy_override)
                dup = self.db.find_note_by_any_url([canon, raw_url])
                if dup is not None:
                    if remark:
                        append_remark_to_note(Path(dup.note_path), remark)
                        self.db.append_note_remark_record(dup.id, remark)
                        replies.append(f"📝 链接已存在，已将新备注追加至：{Path(dup.note_path).name}")
                    else:
                        replies.append(f"ℹ️ 该链接已收藏于：{Path(dup.note_path).name}")
                    continue

                ctype = classify_url(canon)
                if ctype == "video":
                    video_items.append(canon)
                else:
                    article_items.append(canon)

            for art_url in article_items:
                current_url = art_url
                try:
                    note_path, asset_dir, title, final_canon_url = process_article(
                        url=art_url,
                        remark=remark,
                        settings=self.settings,
                        llm=self.llm,
                    )
                except RedirectToVideoError as redir:
                    logger.info(f"检测到 X 视频推文，自动转入视频串行队列解析: {redir.url}")
                    dup_vid = self.db.find_note_by_any_url([redir.url, art_url])
                    if dup_vid is not None:
                        if remark:
                            append_remark_to_note(Path(dup_vid.note_path), remark)
                            self.db.append_note_remark_record(dup_vid.id, remark)
                            replies.append(f"📝 链接已存在，已将新备注追加至：{Path(dup_vid.note_path).name}")
                        else:
                            replies.append(f"ℹ️ 该链接已收藏于：{Path(dup_vid.note_path).name}")
                    else:
                        video_items.append(redir.url)
                        video_scraped_map[redir.url] = redir.scraped
                    continue

                self.db.record_note(
                    feishu_msg_id=feishu_msg_id,
                    canonical_url=final_canon_url or art_url,
                    content_type="article",
                    title=title,
                    note_path=note_path,
                    asset_dir=asset_dir,
                    remark=remark,
                )
                replies.append(f"✅ 图文已收藏：{note_path.name}")

            if replies and not video_items:
                self.db.update_task_status(feishu_msg_id, "done")
                self._safe_reply(feishu_msg_id, "\n".join(replies), track_user_msg_id=feishu_msg_id)
                return

            if replies:
                self._safe_reply(feishu_msg_id, "\n".join(replies), track_user_msg_id=feishu_msg_id)

            if video_items:
                self.video_pool.submit(
                    self._handle_videos_serial,
                    feishu_msg_id=feishu_msg_id,
                    video_urls=video_items,
                    remark=remark,
                    scraped_map=video_scraped_map,
                )
            elif not replies:
                self.db.update_task_status(feishu_msg_id, "done")
        except Exception as exc:
            logger.exception("链接任务处理失败")
            self.db.update_task_status(feishu_msg_id, "failed", error_msg=str(exc))
            self._safe_reply(
                feishu_msg_id,
                self._format_failure_reply("收藏处理失败", exc, target_url=current_url),
            )

    def _handle_videos_serial(
        self,
        *,
        feishu_msg_id: str,
        video_urls: list[str],
        remark: str | None,
        scraped_map: dict[str, ScrapedArticle] | None = None,
    ) -> None:
        replies: list[str] = []
        current_url = video_urls[0] if video_urls else ""
        try:
            for v_url in video_urls:
                current_url = v_url
                pre_scraped = (scraped_map or {}).get(v_url)
                extra_ctx = (
                    re.sub(r"\{\{IMG_\d{2,}\}\}", "", pre_scraped.body_with_placeholders).strip()
                    if pre_scraped is not None
                    else ""
                )
                try:
                    note_path, asset_dir, title, final_canon_url = process_video(
                        url=v_url,
                        remark=remark,
                        settings=self.settings,
                        llm=self.llm,
                        notify_cb=lambda msg: self._safe_reply(feishu_msg_id, msg),
                        extra_context=extra_ctx,
                        fallback_title=(pre_scraped.title if pre_scraped is not None else ""),
                    )
                    self.db.record_note(
                        feishu_msg_id=feishu_msg_id,
                        canonical_url=final_canon_url or v_url,
                        content_type="video",
                        title=title,
                        note_path=note_path,
                        asset_dir=asset_dir,
                        remark=remark,
                    )
                    replies.append(f"✅ 视频已解析：{note_path.name}")
                except Exception as v_exc:
                    if pre_scraped is None:
                        raise
                    active_proxy = resolve_active_proxy(self.settings.proxy_override)
                    if "连接海外超时，请确认代理或 TUN 已开启后重发" in str(v_exc) or format_overseas_timeout_hint(
                        v_url, v_exc, active_proxy=active_proxy
                    ):
                        raise
                    logger.warning(f"X 视频流提取失败，平滑降级为图文收藏 ({v_url}): {v_exc}")
                    note_path, asset_dir, title, final_canon_url = process_article(
                        url=v_url,
                        remark=remark,
                        settings=self.settings,
                        llm=self.llm,
                        allow_video_redirect=False,
                        pre_scraped=pre_scraped,
                    )
                    self.db.record_note(
                        feishu_msg_id=feishu_msg_id,
                        canonical_url=final_canon_url or v_url,
                        content_type="article",
                        title=title,
                        note_path=note_path,
                        asset_dir=asset_dir,
                        remark=remark,
                    )
                    replies.append(f"✅ 检测到 X 视频但视频流暂不可提取，已降级为图文收藏：{note_path.name}")
            self.db.update_task_status(feishu_msg_id, "done")
            self._safe_reply(feishu_msg_id, "\n".join(replies), track_user_msg_id=feishu_msg_id)
        except Exception as exc:
            logger.exception("视频解析处理失败")
            self.db.update_task_status(feishu_msg_id, "failed", error_msg=str(exc))
            self._safe_reply(
                feishu_msg_id,
                self._format_failure_reply("视频解析失败", exc, target_url=current_url),
            )
