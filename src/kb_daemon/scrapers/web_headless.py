"""通用无头网页抓取与图片下载校验模块（含轻量重试、分平台 Referer 与原图去压缩）。"""
from __future__ import annotations

import io
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse

from bs4 import BeautifulSoup, Tag
from curl_cffi import requests as cf_requests
from loguru import logger
from PIL import Image

from kb_daemon.net_proxy import format_overseas_timeout_hint, resolve_active_proxy


@dataclass(slots=True)
class ScrapedArticle:
    platform: str
    url: str
    title: str
    author: str
    body_with_placeholders: str
    image_urls: list[str] = field(default_factory=list)
    referer: str = ""
    has_video: bool = False


def _build_orig_and_fallback_url(url: str, host: str = "") -> tuple[str, str]:
    """生成（去压缩原图URL, 原始URL）二元组，兼顾最高清与防403兜底。"""
    raw = url.strip()
    p = urlparse(raw)
    im_host = (p.hostname or "").lower()

    # 小黑盒图床：去 ?imageMogr2...
    if "xiaoheihe.cn" in host or "max-c.com" in im_host:
        return raw.split("?imageMogr2")[0], raw

    # X / Twitter：name=... 改为 orig
    if "twimg.com" in im_host:
        qs = [(k, ("orig" if k == "name" else v)) for k, v in parse_qsl(p.query, keep_blank_values=True)]
        if not any(k == "name" for k, _ in qs):
            qs.append(("name", "orig"))
        orig = urlunparse((p.scheme, p.netloc, p.path, "", urlencode(qs), ""))
        return orig, raw

    # 微信公众号：保留 wx_fmt，去掉 tp=webp 尝试原格式
    if "qpic.cn" in im_host:
        qs = [(k, v) for k, v in parse_qsl(p.query, keep_blank_values=True) if k.lower() != "tp"]
        orig = urlunparse((p.scheme, p.netloc, p.path, "", urlencode(qs), ""))
        return orig, raw

    # 小红书图床：仅去掉 ?imageView2...，不再硬砍带签名的 !nd_... 后缀（硬砍必 403）
    if "xhscdn.com" in im_host:
        base = raw.split("?imageView2")[0]
        return base, raw

    return raw, raw


def _resolve_platform_referer(img_url: str, default_referer: str) -> str:
    """按图床域名自动注入防盗链所需的精确 Referer。"""
    im_host = (urlparse(img_url).hostname or "").lower()
    if any(d in im_host for d in ("hdslb.com", "bilivideo.com", "bilibili.com")):
        return "https://www.bilibili.com/"
    if any(d in im_host for d in ("qpic.cn", "weixin.qq.com")):
        return "https://mp.weixin.qq.com/"
    if "xhscdn.com" in im_host:
        return "https://www.xiaohongshu.com/"
    if "max-c.com" in im_host:
        return "https://www.xiaoheihe.cn/"
    if "twimg.com" in im_host:
        return "https://x.com/"
    return default_referer


def _is_noise_image(url: str) -> bool:
    low = url.lower()
    if not low.startswith("http"):
        return True
    noise_kw = ("avatar", "emoji", "favicon", "icon_", "/icon/", "qrcode", "qr_code", "logo", "badge")
    return any(k in low for k in noise_kw)


def _cf_get_with_retry(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    proxy_override: str = "",
    timeout_s: int = 20,
    retries: int = 2,
):
    """带 2 次轻量重试的 curl_cffi GET 请求，实时跟随 Windows 系统代理。"""
    last_exc: Exception | None = None
    last_active_proxy = ""
    for attempt in range(retries + 1):
        active_proxy = resolve_active_proxy(proxy_override)
        last_active_proxy = active_proxy
        proxies = {"http": active_proxy, "https": active_proxy} if active_proxy else {}
        try:
            resp = cf_requests.get(
                url,
                impersonate="chrome",
                headers=headers or {},
                proxies=proxies,
                timeout=timeout_s,
                allow_redirects=True,
            )
            if resp.status_code >= 500 and attempt < retries:
                time.sleep(1.5 * (attempt + 1))
                continue
            return resp
        except Exception as exc:
            last_exc = exc
            if attempt >= retries:
                break
            time.sleep(1.5 * (attempt + 1))
    assert last_exc is not None
    hint = format_overseas_timeout_hint(url, last_exc, active_proxy=last_active_proxy)
    if hint:
        raise RuntimeError(hint) from last_exc
    raise last_exc


def scrape_web_headless(url: str, *, proxy_override: str = "", proxy: str | None = None, timeout_s: int = 20) -> ScrapedArticle:
    """用 curl_cffi 模拟 Chrome 请求静态/半静态网页并提取图文与图片占位符。"""
    eff_override = proxy_override if proxy is None else proxy
    resp = _cf_get_with_retry(url, proxy_override=eff_override, timeout_s=timeout_s, retries=2)
    resp.raise_for_status()
    final_url = resp.url or url
    host = (urlparse(final_url).hostname or "").lower()

    soup = BeautifulSoup(resp.text, "lxml")
    for tag in soup(["script", "style", "noscript", "header", "footer", "nav", "aside"]):
        tag.decompose()

    if host == "mp.weixin.qq.com":
        h1 = soup.select_one("#activity-name") or soup.select_one("h1")
        title = h1.get_text(" ", strip=True) if h1 else ""
        author_el = soup.select_one("#js_name")
        author = author_el.get_text(" ", strip=True) if author_el else ""
        container = soup.select_one("#js_content") or soup.body
        platform = "微信公众号"
    else:
        h1 = soup.select_one("h1") or soup.title
        title = h1.get_text(" ", strip=True) if h1 else ""
        author = ""
        container = soup.select_one("article") or soup.select_one("main") or soup.body
        platform = host

    if not container:
        raise RuntimeError("未能解析网页正文容器")

    image_urls: list[str] = []
    seen_imgs: set[str] = set()

    for img in list(container.find_all("img")):
        if not isinstance(img, Tag):
            continue
        raw_src = img.get("data-src") or img.get("data-original") or img.get("src") or ""
        abs_src = urljoin(final_url, str(raw_src).strip())
        if _is_noise_image(abs_src):
            img.decompose()
            continue
        if abs_src not in seen_imgs:
            seen_imgs.add(abs_src)
            image_urls.append(abs_src)
        idx = image_urls.index(abs_src) + 1
        img.replace_with(f"\n\n{{{{IMG_{idx:02d}}}}}\n\n")

    raw_text = container.get_text("\n")
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in raw_text.splitlines()]
    body = "\n".join(ln for ln in lines if ln)
    body = re.sub(r"\n{3,}", "\n\n", body).strip()

    if len(body) < 80:
        raise RuntimeError(f"无头抓取正文过短 ({len(body)} 字)，需切换浏览器渲染")

    return ScrapedArticle(
        platform=platform,
        url=final_url,
        title=title or "网页收藏",
        author=author,
        body_with_placeholders=body,
        image_urls=image_urls,
        referer=final_url,
    )


def download_and_verify_images(
    image_urls: list[str],
    stage_dir: Path,
    *,
    referer: str = "",
    proxy_override: str = "",
    proxy: str | None = None,
    timeout_s: int = 20,
) -> dict[int, Path]:
    """批量下载并用 Pillow 校验有效图片（优先去压缩原图，失败自动回退原 URL，含 2 次重试）。"""
    stage_dir.mkdir(parents=True, exist_ok=True)
    saved: dict[int, Path] = {}
    eff_override = proxy_override if proxy is None else proxy

    for idx, raw_url in enumerate(image_urls, start=1):
        orig_url, fallback_url = _build_orig_and_fallback_url(raw_url)
        candidates = [orig_url] if orig_url == fallback_url else [orig_url, fallback_url]

        for cand_url in candidates:
            ref = _resolve_platform_referer(cand_url, referer)
            headers = {"Referer": ref} if ref else {}
            try:
                r = _cf_get_with_retry(cand_url, headers=headers, proxy_override=eff_override, timeout_s=timeout_s, retries=2)
                if r.status_code != 200 or len(r.content) < 1024:
                    logger.warning(f"图片下载非200或过小 #{idx} ({r.status_code}): {cand_url}")
                    continue
                with Image.open(io.BytesIO(r.content)) as im:
                    fmt = (im.format or "JPEG").upper()
                    ext = {"JPEG": ".jpg", "PNG": ".png", "WEBP": ".webp", "GIF": ".gif"}.get(fmt, ".jpg")
                    if im.width < 120 or im.height < 120:
                        break
                    out_path = stage_dir / f"img_{idx:02d}{ext}"
                    out_path.write_bytes(r.content)
                    saved[idx] = out_path
                    break
            except Exception as exc:
                logger.warning(f"图片下载异常 #{idx} ({cand_url}): {exc}")
    return saved
