"""消息解析、脏文案清洗、短链 302 展开与内容形态路由。"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from curl_cffi import requests as cf_requests
from loguru import logger

from kb_daemon.net_proxy import resolve_active_proxy

# 匹配位于行首或空白/中英文标点之后的 `// 备注`（确保不会误伤 https:// 或路径双斜杠）
_REMARK_RE = re.compile(r"(?:^|(?<=[\s！。，、？；：）\]】!?,;)]))//\s*(.+?)\s*$", re.DOTALL)
_URL_RE = re.compile(r"https?://[^\s<>\"'\]\)}，。！？、；：“”‘’]+", re.IGNORECASE)

SHORT_LINK_HOSTS = {
    "v.douyin.com",
    "b23.tv",
    "bili2233.cn",
    "t.co",
    "url.cn",
    "dwz.cn",
    "u.jd.com",
    "163cn.tv",
    "s.click.taobao.com",
}

# 小红书短链若用纯 HTTP 客户端展开易被风控重定向至 rednote.com/404 并丢失 xsec_token，必须留给 Ego 浏览器直接跳转
BROWSER_EXPAND_HOSTS = {
    "xhslink.com",
    "xhslink.cn",
    "www.xhslink.com",
}

TRACKING_PARAMS = {
    "utm_source",
    "utm_medium",
    "utm_campaign",
    "utm_term",
    "utm_content",
    "spm_id_from",
    "vd_source",
    "from_spmid",
    "share_source",
    "share_medium",
    "share_plat",
    "share_session_id",
    "share_tag",
    "share_times",
    "xsec_source",
    "xsec_token",
    "fbclid",
    "gclid",
    "igshid",
    "tt_from",
    "u_code",
    "timestamp",
    "app_id",
    "sec_uid",
    "iid",
    "did",
    "mid",  # 注意：微信 mp.weixin.qq.com 的 mid 是文章必需参数，下方会按域名豁免
}


@dataclass(slots=True)
class ParsedMessage:
    urls: list[str]
    remark: str | None
    clean_text: str


def _strip_remark(raw_text: str) -> tuple[str, str | None]:
    """剥离末尾 `// 备注内容`，避免把 http:// 或 https:// 误认为分隔符。"""
    text = raw_text.strip()
    m = _REMARK_RE.search(text)
    if not m:
        return text, None
    before = text[: m.start()].strip()
    remark = m.group(1).strip()
    return before, (remark or None)


def _strip_dirty_share_noise(text: str) -> str:
    """丢弃抖音/小红书/B站等 App 分享口令中的固定垃圾提示词。"""
    patterns = [
        r"\d+\.\d+\s+[A-Za-z0-9/]+:\s*",
        r"复制打开抖音[^。！\n]*[。！]?",
        r"长按复制此条消息[^。！\n]*[。！]?",
        r"打开抖音搜索[^。！\n]*[。！]?",
        r"打开小红书[^。！\n]*[。！]?",
        r"复制后打开.*?App[^。！\n]*[。！]?",
        r"【[^】]*(?:抖音|小红书|哔哩哔哩|B站)[^】]*】",
    ]
    cleaned = text
    for pat in patterns:
        cleaned = re.sub(pat, " ", cleaned, flags=re.IGNORECASE)
    return re.sub(r"\s+", " ", cleaned).strip()


def parse_message(raw_text: str) -> ParsedMessage:
    """解析单条飞书消息：提取全部链接（去重保序）、// 备注及纯文字。"""
    body, remark = _strip_remark(raw_text)
    raw_urls = _URL_RE.findall(body)
    urls: list[str] = []
    seen: set[str] = set()
    for u in raw_urls:
        u_clean = u.rstrip(".,;:!?，。；：！？、")
        if u_clean and u_clean not in seen:
            seen.add(u_clean)
            urls.append(u_clean)

    if urls:
        clean_text = _strip_dirty_share_noise(_URL_RE.sub(" ", body))
    else:
        clean_text = body.strip()

    return ParsedMessage(urls=urls, remark=remark, clean_text=clean_text)


def canonicalize_url(url: str) -> str:
    """清理 URL 追踪参数并规范化，用于精准查重。"""
    p = urlparse(url.strip())
    host = (p.hostname or "").lower()
    is_weixin = host == "mp.weixin.qq.com"

    kept_qs = []
    for k, v in parse_qsl(p.query, keep_blank_values=False):
        kl = k.lower()
        if kl in TRACKING_PARAMS:
            if is_weixin and kl == "mid":
                kept_qs.append((k, v))
            continue
        kept_qs.append((k, v))

    # 微信保留关键文章参数并去 chksm
    if is_weixin:
        kept_qs = [(k, v) for k, v in kept_qs if k.lower() in {"__biz", "mid", "idx", "sn"}]

    new_query = urlencode(kept_qs, doseq=True)
    path = p.path.rstrip("/") or "/"
    return urlunparse((p.scheme.lower(), p.netloc.lower(), path, "", new_query, ""))


def expand_and_canonicalize_url(url: str, proxy_override: str = "", timeout_s: int = 15, *, proxy: str | None = None) -> str:
    """对短链追随 302 重定向获取真实目标 URL，再执行规范化。"""
    host = (urlparse(url).hostname or "").lower()
    if host in BROWSER_EXPAND_HOSTS:
        return url.strip()
    final_url = url
    if host in SHORT_LINK_HOSTS or len(urlparse(url).path) <= 14:
        effective_override = proxy_override if proxy is None else proxy
        active_proxy = resolve_active_proxy(effective_override)
        proxies = {"http": active_proxy, "https": active_proxy} if active_proxy else {}
        try:
            resp = cf_requests.get(
                url,
                impersonate="chrome",
                allow_redirects=True,
                timeout=timeout_s,
                proxies=proxies,
            )
            if resp.url and resp.url.startswith("http"):
                final_url = resp.url
        except Exception as exc:
            logger.warning(f"短链展开失败，回退原链接 ({url}): {exc}")

    return canonicalize_url(final_url)


def classify_url(url: str) -> Literal["video", "article"]:
    """根据展开后的规范化 URL 判定进入视频解析还是图文收藏。"""
    p = urlparse(url)
    host = (p.hostname or "").lower()
    path = p.path.lower()

    if host in {"youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be"}:
        return "video"
    if host in {"bilibili.com", "www.bilibili.com", "m.bilibili.com"}:
        if path.startswith("/video/"):
            return "video"
        return "article"
    if host in {"douyin.com", "www.douyin.com", "m.douyin.com", "v.douyin.com", "iesdouyin.com", "www.iesdouyin.com"}:
        if "/note/" in path:
            return "article"
        if "/video/" in path or "/share/video/" in path:
            return "video"
        return "video"
    if "tiktok.com" in host and "/video/" in path:
        return "video"
    return "article"
