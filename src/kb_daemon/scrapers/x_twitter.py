"""X / Twitter 无头抓取通道（复用 .agent-reach-venv 的 twitter.exe，支持推文与 X 长文）。"""
from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

from kb_daemon.net_proxy import build_clean_subprocess_env, resolve_active_proxy
from kb_daemon.scrapers.web_headless import ScrapedArticle


class FallbackToEgoError(RuntimeError):
    """未配置 X Cookie 或抓取失败时触发 Ego 兜底。"""


def _run_twitter_cmd(args: list[str], *, twitter_exe: Path, auth_token: str, ct0: str, proxy_override: str) -> subprocess.CompletedProcess[str]:
    active_proxy = resolve_active_proxy(proxy_override)
    env = build_clean_subprocess_env(active_proxy=active_proxy)
    env["TWITTER_AUTH_TOKEN"] = auth_token
    env["TWITTER_CT0"] = ct0
    return subprocess.run(
        [str(twitter_exe), *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=40,
        env=env,
    )


def scrape_twitter_cli(
    url: str,
    *,
    twitter_exe: Path,
    auth_token: str,
    ct0: str,
    proxy_override: str = "",
    proxy: str | None = None,
) -> ScrapedArticle:
    if not auth_token or not ct0:
        raise FallbackToEgoError("未配置 TWITTER_AUTH_TOKEN / TWITTER_CT0")
    if not twitter_exe.is_file():
        raise FallbackToEgoError(f"未找到 twitter.exe: {twitter_exe}")

    eff_override = proxy_override if proxy is None else proxy
    # 1. 若是 X 长文链接或普通推文内嵌文章，优先尝试 tweet，必要时补充 article -m
    proc = _run_twitter_cmd(["tweet", url, "--json"], twitter_exe=twitter_exe, auth_token=auth_token, ct0=ct0, proxy_override=eff_override)
    if proc.returncode != 0 or not proc.stdout.strip():
        # 尝试直接按 article 读取
        art_proc = _run_twitter_cmd(["article", url, "-m"], twitter_exe=twitter_exe, auth_token=auth_token, ct0=ct0, proxy_override=eff_override)
        if art_proc.returncode == 0 and len(art_proc.stdout.strip()) > 100:
            md = art_proc.stdout.strip()
            imgs = re.findall(r"!\[[^\]]*\]\((https?://[^)]+)\)", md)
            body = md
            for idx, im_url in enumerate(imgs, start=1):
                placeholder = f"{{{{IMG_{idx:02d}}}}}"
                body = re.sub(rf"!\[[^\]]*\]\({re.escape(im_url)}\)", placeholder, body, count=1)
            first_line = next((ln.lstrip("# ").strip() for ln in body.splitlines() if ln.strip()), "X长文收藏")
            return ScrapedArticle(
                platform="X Article",
                url=url,
                title=first_line[:24],
                author="",
                body_with_placeholders=body,
                image_urls=imgs,
                referer="https://x.com/",
            )
        raise FallbackToEgoError(f"twitter.exe 调用失败: {proc.stderr[:300]}")

    payload = json.loads(proc.stdout)
    data = payload.get("data") or payload
    if isinstance(data, list) and data:
        tweet = data[0]
    elif isinstance(data, dict):
        tweet = data.get("tweet") or data
    else:
        raise FallbackToEgoError("twitter.exe 返回结构为空")

    text = str(tweet.get("text") or tweet.get("full_text") or "").strip()
    author_obj = tweet.get("author") or {}
    author = str(author_obj.get("name") or author_obj.get("screen_name") or "X用户")

    imgs: list[str] = []
    has_video = False
    for m in tweet.get("media") or []:
        if isinstance(m, dict):
            m_type = str(m.get("type") or "").lower()
            if m_type in {"video", "animated_gif"} or m.get("video_info"):
                has_video = True
            if m.get("type") in (None, "photo") and m.get("url"):
                imgs.append(str(m["url"]))
        elif isinstance(m, str) and m.startswith("http"):
            imgs.append(m)

    # 若正文极短且可能关联 Twitter Article，追加尝试 article -m
    if len(text) < 120 and ("article" in url.lower() or "t.co/" in text):
        art_proc = _run_twitter_cmd(["article", url, "-m"], twitter_exe=twitter_exe, auth_token=auth_token, ct0=ct0, proxy_override=eff_override)
        if art_proc.returncode == 0 and len(art_proc.stdout.strip()) > len(text) + 80:
            md = art_proc.stdout.strip()
            art_imgs = re.findall(r"!\[[^\]]*\]\((https?://[^)]+)\)", md)
            body = md
            for idx, im_url in enumerate(art_imgs, start=1):
                placeholder = f"{{{{IMG_{idx:02d}}}}}"
                body = re.sub(rf"!\[[^\]]*\]\({re.escape(im_url)}\)", placeholder, body, count=1)
            return ScrapedArticle(
                platform="X Article",
                url=url,
                title=f"{author}的X长文",
                author=author,
                body_with_placeholders=body,
                image_urls=art_imgs or imgs,
                referer="https://x.com/",
            )

    placeholders = "\n".join(f"{{{{IMG_{i:02d}}}}}" for i in range(1, len(imgs) + 1))
    body = f"{text}\n\n{placeholders}".strip() if placeholders else text
    if not body:
        raise FallbackToEgoError("推文正文与图片均为空")

    return ScrapedArticle(
        platform="X (Twitter)",
        url=url,
        title=f"{author}的X动态：{text[:18]}",
        author=author,
        body_with_placeholders=body,
        image_urls=imgs,
        referer="https://x.com/",
        has_video=has_video,
    )
