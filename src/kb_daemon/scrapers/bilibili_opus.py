"""B 站专栏 (cv) 与图文动态 (opus / t.bilibili.com) 纯无头抓取通道。"""
from __future__ import annotations

import asyncio
import re
from urllib.parse import urlparse

from bilibili_api import article, dynamic, opus

from kb_daemon.scrapers.web_headless import ScrapedArticle


async def _fetch_opus_or_article(url: str) -> ScrapedArticle:
    parsed = urlparse(url)
    path = parsed.path

    # 1. 专栏 /read/cv12345
    m_cv = re.search(r"/read/cv(\d+)", path, re.I)
    if m_cv:
        cvid = int(m_cv.group(1))
        art = article.Article(cvid)
        await art.fetch_content()
        info = await art.get_info()
        md = art.markdown()
        imgs = re.findall(r"!\[[^\]]*\]\((https?://[^)]+)\)", md)
        body = md
        for idx, im_url in enumerate(imgs, start=1):
            placeholder = f"{{{{IMG_{idx:02d}}}}}"
            body = body.replace(f"({im_url})", f" {placeholder}", 1)
            body = re.sub(r"!\[[^\]]*\]\s*" + re.escape(placeholder), placeholder, body)
        return ScrapedArticle(
            platform="B站专栏",
            url=url,
            title=str(info.get("title") or f"B站专栏 cv{cvid}"),
            author=str((info.get("author") or {}).get("name") or ""),
            body_with_placeholders=body.strip(),
            image_urls=imgs,
            referer="https://www.bilibili.com/",
        )

    # 2. 动态 /opus/12345 或 t.bilibili.com/12345
    m_id = re.search(r"/(?:opus/)?(\d{10,})", path)
    if not m_id:
        raise ValueError(f"无法识别的 B 站图文链接: {url}")
    dyn_id = int(m_id.group(1))
    op = opus.Opus(dyn_id) if "/opus/" in path else await dynamic.Dynamic(dyn_id).turn_to_opus()
    info = await op.get_info()
    md = await op.markdown()
    raw_imgs = await op.get_images_raw_info()
    imgs = [str(i["url"]) for i in raw_imgs if isinstance(i, dict) and i.get("url")]
    body = md
    for idx, im_url in enumerate(imgs, start=1):
        placeholder = f"{{{{IMG_{idx:02d}}}}}"
        body = re.sub(rf"!\[[^\]]*\]\({re.escape(im_url)}\)", placeholder, body, count=1)

    item = info.get("item") or info
    title = ""
    modules = item.get("modules") or []
    for mod in modules:
        if isinstance(mod, dict) and mod.get("module_type") == "MODULE_TYPE_TITLE":
            title = str((mod.get("module_title") or {}).get("text") or "")
            break
    if not title:
        title = re.sub(r"\s+", " ", re.sub(r"\{\{IMG_\d+\}\}", "", body)).strip()[:20] or f"B站动态 {dyn_id}"

    return ScrapedArticle(
        platform="B站图文动态",
        url=url,
        title=title,
        author="",
        body_with_placeholders=body.strip(),
        image_urls=imgs,
        referer="https://www.bilibili.com/",
    )


def scrape_bilibili_opus(url: str) -> ScrapedArticle:
    return asyncio.run(_fetch_opus_or_article(url))
