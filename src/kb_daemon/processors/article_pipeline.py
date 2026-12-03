"""图文收藏处理流水线（无头优先 + 隔离 Ego 兜底 + 原位保留全量本地图片）。"""
from __future__ import annotations

import re
import shutil
import uuid
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

from loguru import logger

from kb_daemon.config import Settings
from kb_daemon.llm_deepseek import DeepSeekClient
from kb_daemon.router import canonicalize_url
from kb_daemon.scrapers.bilibili_opus import scrape_bilibili_opus
from kb_daemon.scrapers.ego_worker import scrape_with_ego
from kb_daemon.scrapers.web_headless import (
    ScrapedArticle,
    download_and_verify_images,
    scrape_web_headless,
)
from kb_daemon.scrapers.x_twitter import FallbackToEgoError, scrape_twitter_cli
from kb_daemon.vault_writer import (
    STEM_PLACEHOLDER,
    build_tip_callout,
    commit_note_atomically,
    escape_title_hashtags,
    format_tags_line,
)


_X_HOSTS = {"x.com", "www.x.com", "twitter.com", "www.twitter.com"}


class RedirectToVideoError(Exception):
    """检测到 X 等混合平台页面包含视频，需自动改道交由视频流水线解析。"""

    def __init__(self, url: str, scraped: ScrapedArticle) -> None:
        super().__init__(f"检测到页面包含视频，自动转视频解析: {url}")
        self.url = url
        self.scraped = scraped


def _fetch_article_content(url: str, work_dir: Path, settings: Settings) -> ScrapedArticle:
    host = (urlparse(url).hostname or "").lower()
    path = urlparse(url).path.lower()

    # 1. X / Twitter：优先无头 twitter-cli，未认证或失败则切 Ego
    if host in {"x.com", "www.x.com", "twitter.com", "www.twitter.com"}:
        try:
            return scrape_twitter_cli(
                url,
                twitter_exe=settings.twitter_exe,
                auth_token=settings.twitter_auth_token,
                ct0=settings.twitter_ct0,
                proxy_override=settings.proxy_override,
            )
        except FallbackToEgoError as exc:
            logger.info(f"X 无头通道回退 Ego: {exc}")
            return scrape_with_ego(
                url,
                work_dir,
                server_name=settings.ego_server_name,
                proxy_override=settings.proxy_override,
            )

    # 2. B 站专栏与动态：纯无头 bilibili-api-python
    if host in {"bilibili.com", "www.bilibili.com", "t.bilibili.com"} and (
        "/opus/" in path or "/read/cv" in path or host == "t.bilibili.com"
    ):
        try:
            return scrape_bilibili_opus(url)
        except Exception as exc:
            logger.warning(f"B 站无头图文失败，回退 Ego: {exc}")
            return scrape_with_ego(
                url,
                work_dir,
                server_name=settings.ego_server_name,
                proxy_override=settings.proxy_override,
            )

    # 3. 小红书 / 小黑盒：强 JS 页面直走隔离 Ego
    if any(d in host for d in ("xiaohongshu.com", "xhslink.com", "xhslink.cn", "rednote.com", "xiaoheihe.cn")):
        return scrape_with_ego(
            url,
            work_dir,
            server_name=settings.ego_server_name,
            proxy_override=settings.proxy_override,
        )

    # 4. 其余网页/公众号：先 curl_cffi 无头，正文过短或被拦截自动降级 Ego
    try:
        return scrape_web_headless(url, proxy_override=settings.proxy_override, timeout_s=settings.request_timeout_s)
    except Exception as exc:
        logger.info(f"无头抓取回退 Ego ({url}): {exc}")
        return scrape_with_ego(
            url,
            work_dir,
            server_name=settings.ego_server_name,
            proxy_override=settings.proxy_override,
        )


def process_article(
    *,
    url: str,
    remark: str | None,
    settings: Settings,
    llm: DeepSeekClient,
    allow_video_redirect: bool = True,
    pre_scraped: ScrapedArticle | None = None,
) -> tuple[Path, Path | None, str, str]:
    """抓取图文网页，全量本地化原图并原子落盘至图文收藏文件夹。

    返回 `(note_path, asset_dir, title, canonical_url)`。
    """
    task_tmp = settings.tmp_dir / f"art_{uuid.uuid4().hex[:10]}"
    stage_dir = task_tmp / "stage"
    try:
        scraped = pre_scraped if pre_scraped is not None else _fetch_article_content(url, task_tmp / "ego", settings)
        final_canonical_url = canonicalize_url(scraped.url) if scraped.url.startswith("http") else canonicalize_url(url)

        url_host = (urlparse(url).hostname or "").lower()
        scraped_host = (urlparse(scraped.url).hostname or "").lower()
        if allow_video_redirect and scraped.has_video and (url_host in _X_HOSTS or scraped_host in _X_HOSTS):
            raise RedirectToVideoError(final_canonical_url, scraped)

        saved_imgs = download_and_verify_images(
            scraped.image_urls,
            stage_dir,
            referer=scraped.referer,
            proxy_override=settings.proxy_override,
            timeout_s=settings.request_timeout_s,
        )

        fmt = llm.format_article(
            raw_title=scraped.title,
            body_with_placeholders=scraped.body_with_placeholders,
            platform=scraped.platform,
            url=scraped.url,
            thinking=settings.article_thinking,
        )

        body = fmt.body_markdown
        staged_assets: list[tuple[Path, str]] = []
        used_indices: set[int] = set()

        for idx, img_path in sorted(saved_imgs.items()):
            asset_rel_name = f"{STEM_PLACEHOLDER}_img_{idx:02d}{img_path.suffix}"
            token = f"{{{{IMG_{idx:02d}}}}}"
            md_img = f"![插图{idx}](./assets/{asset_rel_name})"
            if token in body:
                body = body.replace(token, md_img)
                staged_assets.append((img_path, asset_rel_name))
                used_indices.add(idx)

        # 移除未下载成功的悬空占位符（兼容超 99 张图）
        body = re.sub(r"\{\{IMG_\d{2,}\}\}", "", body)

        # 若有有效图片被 LLM 意外遗漏，在文末补充全量图集，保证“全量保留”
        missed = [idx for idx in sorted(saved_imgs) if idx not in used_indices]
        if missed:
            extra_lines = ["", "### 附：原帖其余配图", ""]
            for idx in missed:
                img_path = saved_imgs[idx]
                asset_rel_name = f"{STEM_PLACEHOLDER}_img_{idx:02d}{img_path.suffix}"
                staged_assets.append((img_path, asset_rel_name))
                extra_lines.append(f"![插图{idx}](./assets/{asset_rel_name})")
            body = body.rstrip() + "\n" + "\n".join(extra_lines)

        today = datetime.now().strftime("%Y-%m-%d")
        tags_line = format_tags_line(fmt.tags, "图文收藏")
        safe_raw_title = escape_title_hashtags(scraped.title)

        header = [
            f"# {fmt.title}",
            "",
            "> [!info] 图文档案",
            f"> - **原标题**：{safe_raw_title}",
            f"> - **基础信息**：{scraped.platform} ｜ 收藏日期 `{today}` ｜ [查看原文]({scraped.url})",
            f"> - **知识标签**：{tags_line}",
        ]
        if fmt.summary:
            header.extend(["", f"> **核心摘要**：{fmt.summary.strip()}"])

        sections = ["\n".join(header), "---", body.strip()]
        # 灵感备注统一放在图文文档最末尾
        if remark:
            sections.append(build_tip_callout([remark]))

        md_template = "\n\n".join(sections) + "\n"
        note_path, asset_dir = commit_note_atomically(
            target_dir=settings.category_dir("article"),
            title_for_filename=fmt.title,
            markdown_template=md_template,
            staged_assets=staged_assets or None,
        )
        return note_path, asset_dir, fmt.title, final_canonical_url
    finally:
        shutil.rmtree(task_tmp, ignore_errors=True)
