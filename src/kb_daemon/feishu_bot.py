"""飞书长连接机器人：实时收信、卡片/富文本解析、引用反查、回执与 72 小时开机历史回补。"""
from __future__ import annotations

import json
import os
import re
import threading
import time
from contextlib import contextmanager
from typing import Any

import lark_oapi as lark
import requests
from lark_oapi.api.im.v1 import (
    GetMessageRequest,
    ListMessageRequest,
    P2ImMessageReceiveV1,
    ReplyMessageRequest,
    ReplyMessageRequestBody,
)
from loguru import logger

from kb_daemon.config import Settings
from kb_daemon.db import StateDB
from kb_daemon.net_proxy import (
    read_windows_system_proxy,
    resolve_active_proxy,
)
from kb_daemon.queues import TaskScheduler

_URL_IN_CARD_RE = re.compile(r"https?://[^\s<>\"'\]\)}，。！？、；：“”‘’]+", re.IGNORECASE)
_ENV_SYNC_LOCK = threading.RLock()

_UNSUPPORTED_TYPE_LABELS = {
    "image": "图片",
    "file": "文件",
    "audio": "语音",
    "media": "视频文件",
    "sticker": "表情包",
    "share_chat": "群名片",
    "share_user": "个人名片",
    "merge_forward": "合并转发消息",
    "location": "位置",
}


def describe_unsupported_msg_type(msg_type: str) -> str:
    return _UNSUPPORTED_TYPE_LABELS.get((msg_type or "").lower(), msg_type or "未知类型")


def _extract_post_body(data: dict[str, Any]) -> tuple[str, list]:
    """兼容飞书 post 的直接结构与 zh_cn/en_us 多语言包裹结构。"""
    if isinstance(data.get("content"), list):
        return str(data.get("title") or "").strip(), data.get("content") or []

    for lang_key in ("zh_cn", "en_us", "ja_jp"):
        sub = data.get(lang_key)
        if isinstance(sub, dict) and isinstance(sub.get("content"), list):
            return str(sub.get("title") or "").strip(), sub.get("content") or []

    for val in data.values():
        if isinstance(val, dict) and isinstance(val.get("content"), list):
            return str(val.get("title") or "").strip(), val.get("content") or []

    return str(data.get("title") or "").strip(), []


def _extract_interactive_card_text(data: Any) -> str:
    """递归从飞书 interactive 卡片 JSON 中提取可读文本与外链 URL。"""
    texts: list[str] = []
    urls: list[str] = []
    seen_urls: set[str] = set()

    def _add_url(candidate: Any) -> None:
        if not isinstance(candidate, str):
            return
        u = candidate.strip()
        if u.startswith(("http://", "https://")) and u not in seen_urls:
            seen_urls.add(u)
            urls.append(u)

    def _walk(node: Any) -> None:
        if isinstance(node, dict):
            # 常见链接字段
            for url_key in ("url", "href", "pc_url", "android_url", "ios_url"):
                _add_url(node.get(url_key))
            # 常见文本字段
            for txt_key in ("content", "text"):
                val = node.get(txt_key)
                if isinstance(val, str) and val.strip():
                    s = val.strip()
                    texts.append(s)
                    for m in _URL_IN_CARD_RE.findall(s):
                        _add_url(m)
            # 标题字段（可能是字符串或 {"content": ...}）
            title_val = node.get("title")
            if isinstance(title_val, str) and title_val.strip():
                texts.append(title_val.strip())
            for k, v in node.items():
                if k in ("url", "href", "pc_url", "android_url", "ios_url"):
                    continue
                if isinstance(v, (dict, list)):
                    _walk(v)
        elif isinstance(node, list):
            for item in node:
                _walk(item)

    _walk(data)
    # 去重保序合并文本与未被正文包含的链接
    dedup_texts: list[str] = []
    seen_txt: set[str] = set()
    for t in texts:
        if t not in seen_txt:
            seen_txt.add(t)
            dedup_texts.append(t)

    joined_text = "\n".join(dedup_texts)
    extra_urls = [u for u in urls if u not in joined_text]
    if extra_urls:
        return (joined_text + "\n" + "\n".join(extra_urls)).strip()
    return joined_text.strip()


def extract_feishu_text(msg_type: str, content_json: str) -> str:
    """从飞书 text / post（含多语言层）/ interactive 卡片消息体提取纯文本与链接。"""
    if not content_json:
        return ""
    try:
        data = json.loads(content_json)
    except Exception:
        return content_json.strip() if msg_type == "text" else ""

    if not isinstance(data, dict):
        return ""

    if msg_type == "text":
        return str(data.get("text") or "").strip()

    if msg_type == "post":
        parts: list[str] = []
        title, content_lines = _extract_post_body(data)
        if title:
            parts.append(title)
        for line in content_lines:
            if not isinstance(line, list):
                continue
            line_strs: list[str] = []
            for elem in line:
                if not isinstance(elem, dict):
                    continue
                tag = elem.get("tag")
                if tag == "text":
                    line_strs.append(str(elem.get("text") or ""))
                elif tag == "a":
                    href = str(elem.get("href") or "").strip()
                    txt = str(elem.get("text") or "").strip()
                    line_strs.append(f"{txt} {href}".strip() if href else txt)
                elif tag == "at":
                    name = str(elem.get("user_name") or "").strip()
                    if name:
                        line_strs.append(f"@{name}")
            if line_strs:
                parts.append(" ".join(line_strs).strip())
        return "\n".join(p for p in parts if p).strip()

    if msg_type == "interactive":
        return _extract_interactive_card_text(data)

    return ""


@contextmanager
def _sync_requests_proxy_env(proxy_override: str):
    """临时同步进程代理环境变量给 lark-oapi/requests，防死代理端口卡死且实时跟随系统代理。"""
    active_proxy = resolve_active_proxy(proxy_override)
    enabled_in_reg, _ = read_windows_system_proxy()
    keys = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy", "NO_PROXY", "no_proxy")
    with _ENV_SYNC_LOCK:
        saved = {k: os.environ.get(k) for k in keys}
        try:
            for k in keys:
                os.environ.pop(k, None)
            if active_proxy:
                os.environ["HTTP_PROXY"] = active_proxy
                os.environ["HTTPS_PROXY"] = active_proxy
                os.environ["http_proxy"] = active_proxy
                os.environ["https_proxy"] = active_proxy
            elif enabled_in_reg or proxy_override.strip():
                # 当系统注册表标为启用但端口实际未监听（或手动禁用）时，屏蔽 urllib.getproxies 读到死端口
                os.environ["NO_PROXY"] = "*"
                os.environ["no_proxy"] = "*"
            yield active_proxy
        finally:
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


class FeishuBotService:
    """封装飞书 REST 客户端与 WebSocket 长连接生命周期。"""

    def __init__(self, settings: Settings, db: StateDB) -> None:
        if not settings.feishu_app_id or not settings.feishu_app_secret:
            raise ValueError("缺少 FEISHU_APP_ID 或 FEISHU_APP_SECRET")
        self.settings = settings
        self.db = db
        self.client = (
            lark.Client.builder()
            .app_id(settings.feishu_app_id)
            .app_secret(settings.feishu_app_secret)
            .timeout(15)
            .log_level(lark.LogLevel.WARNING)
            .build()
        )
        self.scheduler: TaskScheduler | None = None

    def attach_scheduler(self, scheduler: TaskScheduler) -> None:
        self.scheduler = scheduler

    def _call_feishu_resilient(self, fn):
        """执行飞书 REST API 调用：动态同步实时代理，遇到中途切换代理引发的网络异常自动重试 1 次。"""
        last_exc: Exception | None = None
        for attempt in range(2):
            with _sync_requests_proxy_env(self.settings.proxy_override):
                try:
                    return fn()
                except Exception as exc:
                    last_exc = exc
                    if attempt == 0:
                        logger.warning(f"飞书接口调用网络抖动，重新检测代理后重试 1 次: {exc}")
                        time.sleep(0.6)
                    else:
                        raise
        assert last_exc is not None
        raise last_exc

    def reply_message(self, message_id: str, text: str) -> str | None:
        body = (
            ReplyMessageRequestBody.builder()
            .msg_type("text")
            .content(json.dumps({"text": text}, ensure_ascii=False))
            .build()
        )
        req = ReplyMessageRequest.builder().message_id(message_id).request_body(body).build()
        resp = self._call_feishu_resilient(lambda: self.client.im.v1.message.reply(req))
        if not resp.success():
            logger.warning(f"飞书回复失败 (code={resp.code}): {resp.msg}")
            return None
        if resp.data and getattr(resp.data, "message_id", None):
            return str(resp.data.message_id)
        return None

    def fetch_message_context(self, message_id: str) -> tuple[str | None, str | None, bool]:
        """通过 im.v1.message.get 反查原消息内容、其上级 parent_id 及是否为机器人发送。"""
        req = GetMessageRequest.builder().message_id(message_id).build()
        resp = self._call_feishu_resilient(lambda: self.client.im.v1.message.get(req))
        if not resp.success() or not resp.data or not resp.data.items:
            return None, None, False
        item = resp.data.items[0]
        msg_type = str(item.msg_type or "text")
        content = str(item.body.content if item.body else "")
        sender_type = str(item.sender.sender_type if item.sender else "")
        grand_parent = str(getattr(item, "parent_id", "") or "") or None
        return extract_feishu_text(msg_type, content), grand_parent, (sender_type == "app")

    def _resolve_parent(self, parent_id: str | None) -> tuple[str | None, str | None]:
        """解析引用目标：若指向机器人回执，优先本地查表，未命中则沿 parent_id 再溯源一层。"""
        if not parent_id:
            return None, None
        notes, resolved_user_msg_id = self.db.find_notes_by_msg_or_reply(parent_id)
        if notes and resolved_user_msg_id:
            return resolved_user_msg_id, None

        p_text, grand_parent, is_bot = self.fetch_message_context(parent_id)
        if is_bot and grand_parent:
            gp_notes, gp_user_msg_id = self.db.find_notes_by_msg_or_reply(grand_parent)
            if gp_notes and gp_user_msg_id:
                return gp_user_msg_id, None
            gp_text, _, _ = self.fetch_message_context(grand_parent)
            return grand_parent, gp_text
        return parent_id, p_text

    def backfill_recent_messages(self, hours: int | None = None) -> int:
        """开机/重连后回补最近 N 小时私聊消息，配合 SQLite 幂等去重。"""
        if self.scheduler is None:
            return 0
        chat_id = self.db.get_kv("p2p_chat_id")
        if not chat_id:
            logger.info("尚无已记录的私聊 chat_id，首次收到飞书消息后将自动开启 72h 回补")
            return 0

        win_hours = hours if hours is not None else self.settings.backfill_hours
        now_s = int(time.time())
        start_s = now_s - win_hours * 3600
        floor_raw = self.db.get_kv("backfill_floor_ts")
        if floor_raw and str(floor_raw).isdigit():
            start_s = max(start_s, int(floor_raw))
        page_token: str | None = None
        enqueued = 0

        while True:
            builder = (
                ListMessageRequest.builder()
                .container_id_type("chat")
                .container_id(chat_id)
                .start_time(str(start_s))
                .end_time(str(now_s))
                .sort_type("ByCreateTimeAsc")
                .page_size(50)
            )
            if page_token:
                builder = builder.page_token(page_token)
            req = builder.build()
            resp = self._call_feishu_resilient(lambda: self.client.im.v1.message.list(req))
            if not resp.success() or not resp.data:
                logger.warning(f"回补历史消息失败 (code={resp.code}): {resp.msg}")
                break

            for item in resp.data.items or []:
                sender_type = str(item.sender.sender_type if item.sender else "")
                if sender_type == "app":
                    continue
                if getattr(item, "deleted", False):
                    continue
                msg_id = str(item.message_id or "")
                msg_type = str(item.msg_type or "")
                content = str(item.body.content if item.body else "")
                if not msg_id:
                    continue
                text = extract_feishu_text(msg_type, content)
                if not text:
                    if msg_type and msg_type not in {"text", "post"}:
                        self.scheduler.submit_unsupported_message(
                            feishu_msg_id=msg_id,
                            chat_id=chat_id,
                            msg_type=msg_type,
                            label=describe_unsupported_msg_type(msg_type),
                        )
                    continue
                parent_id = str(getattr(item, "parent_id", "") or "") or None
                eff_parent_id, parent_text = self._resolve_parent(parent_id)
                before = self.db.find_notes_by_msg_id(msg_id)
                if not before:
                    if self.scheduler.submit_message(
                        feishu_msg_id=msg_id,
                        chat_id=chat_id,
                        raw_text=text,
                        parent_msg_id=eff_parent_id,
                        parent_raw_text=parent_text,
                    ):
                        enqueued += 1

            if not resp.data.has_more or not resp.data.page_token:
                break
            page_token = resp.data.page_token

        logger.info(f"72小时开机回补扫描完成，新入队 {enqueued} 条消息")
        return enqueued

    def _on_message_receive(self, data: P2ImMessageReceiveV1) -> None:
        if self.scheduler is None or not data.event or not data.event.message:
            return
        msg = data.event.message
        sender = data.event.sender
        if sender and str(sender.sender_type or "") == "app":
            return

        msg_id = str(msg.message_id or "")
        chat_id = str(msg.chat_id or "")
        chat_type = str(msg.chat_type or "")
        msg_type = str(msg.message_type or "")
        parent_id = str(getattr(msg, "parent_id", "") or "") or None
        raw_text = extract_feishu_text(msg_type, str(msg.content or ""))

        if chat_id and chat_type == "p2p":
            self.db.set_kv("p2p_chat_id", chat_id)

        if not msg_id:
            return

        if not raw_text:
            if msg_type:
                logger.info(f"收到暂不支持或空内容飞书消息 msg_id={msg_id} msg_type={msg_type}")
                self.scheduler.submit_unsupported_message(
                    feishu_msg_id=msg_id,
                    chat_id=chat_id,
                    msg_type=msg_type,
                    label=describe_unsupported_msg_type(msg_type),
                )
            return

        logger.info(f"收到飞书消息 msg_id={msg_id} msg_type={msg_type} chat_type={chat_type} parent_id={parent_id}")
        eff_parent_id, parent_text = self._resolve_parent(parent_id)
        self.scheduler.submit_message(
            feishu_msg_id=msg_id,
            chat_id=chat_id,
            raw_text=raw_text,
            parent_msg_id=eff_parent_id,
            parent_raw_text=parent_text,
        )

    def build_ws_client(self, *, log_level: lark.LogLevel = lark.LogLevel.INFO) -> lark.ws.Client:
        handler = (
            lark.EventDispatcherHandler.builder("", "")
            .register_p2_im_message_receive_v1(self._on_message_receive)
            .build()
        )
        return lark.ws.Client(
            self.settings.feishu_app_id,
            self.settings.feishu_app_secret,
            event_handler=handler,
            log_level=log_level,
            auto_reconnect=True,
        )

    def start_ws_forever(self) -> None:
        """带代理变动韧性的长连接主循环：不在阻塞循环内持锁，异常退出时自动刷新环境并重连。"""
        while True:
            try:
                # 保持进程环境无陈旧代理变量，让 lark-oapi/requests 在 Windows 上实时读取系统注册表；
                # 仅在手动覆盖 PROXY_OVERRIDE 或注册表指向死端口时按需设置快照
                active_proxy = resolve_active_proxy(self.settings.proxy_override)
                enabled_in_reg, _ = read_windows_system_proxy()
                with _ENV_SYNC_LOCK:
                    for k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy", "NO_PROXY", "no_proxy"):
                        os.environ.pop(k, None)
                    if self.settings.proxy_override.strip():
                        if active_proxy:
                            os.environ["HTTP_PROXY"] = active_proxy
                            os.environ["HTTPS_PROXY"] = active_proxy
                            os.environ["http_proxy"] = active_proxy
                            os.environ["https_proxy"] = active_proxy
                        else:
                            os.environ["NO_PROXY"] = "*"
                            os.environ["no_proxy"] = "*"
                    elif enabled_in_reg and not active_proxy:
                        os.environ["NO_PROXY"] = "*"
                        os.environ["no_proxy"] = "*"

                ws_client = self.build_ws_client()
                ws_client.start()
                return
            except KeyboardInterrupt:
                raise
            except Exception as exc:
                logger.warning(f"飞书长连接异常退出，3s 后刷新实时代理环境并重连: {exc}")
                time.sleep(3.0)

    def check_credentials(self) -> dict:
        """向飞书拉取 tenant_access_token 验证 App ID / App Secret 有效（遵循实时系统代理）。"""
        active_proxy = resolve_active_proxy(self.settings.proxy_override)
        sess = requests.Session()
        sess.trust_env = False
        proxies = {"http": active_proxy, "https": active_proxy} if active_proxy else {}
        try:
            r = sess.post(
                "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal",
                json={"app_id": self.settings.feishu_app_id, "app_secret": self.settings.feishu_app_secret},
                proxies=proxies,
                timeout=15,
            )
            data = r.json()
            return {"http_status": r.status_code, "code": data.get("code"), "msg": data.get("msg"), "expire": data.get("expire")}
        finally:
            sess.close()
