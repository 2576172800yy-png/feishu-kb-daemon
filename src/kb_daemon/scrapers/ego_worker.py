"""Ego 浏览器后台静默渲染抓取通道（支持 X、小红书滚图、小黑盒、公众号及通用强 JS 页）。"""
from __future__ import annotations

import json
import re
import subprocess
import threading
from dataclasses import dataclass
from pathlib import Path

from curl_cffi import requests as cf_requests
from loguru import logger

from kb_daemon.net_proxy import (
    build_clean_subprocess_env,
    format_overseas_timeout_hint,
    resolve_active_proxy,
)
from kb_daemon.scrapers.web_headless import ScrapedArticle

_EGO_LOCK = threading.Lock()
_DOUYIN_VID_RE = re.compile(r"/video/(\d+)")


@dataclass(slots=True)
class EgoVideoResult:
    video_path: Path
    title: str
    canonical_url: str
    platform: str = "抖音"


def _run_ego_mjs(mjs_path: Path, server_name: str, timeout_s: int = 75, *, proxy_override: str = "") -> str:
    file_url = mjs_path.resolve().as_uri()
    cmd = ["ego-browser.exe"]
    if server_name.strip():
        cmd.append(f"--ego-server-name={server_name.strip()}")
    cmd.extend(["nodejs", "-e", f"await import('{file_url}')"])

    active_proxy = resolve_active_proxy(proxy_override)
    env = build_clean_subprocess_env(active_proxy=active_proxy)
    proc = subprocess.run(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout_s,
        env=env,
    )
    output = (proc.stdout or "") + "\n" + (proc.stderr or "")
    if proc.returncode != 0:
        raise RuntimeError(f"ego-browser 执行失败 (code={proc.returncode}): {output[-400:]}")
    return output


def scrape_with_ego(url: str, work_dir: Path, *, server_name: str = "", proxy_override: str = "") -> ScrapedArticle:
    """在独立 TaskSpace 中无感抓取强 JS 页面，并在单独 Round 2 脚本中安全收尾（异常亦保证关闭空间）。"""
    work_dir.mkdir(parents=True, exist_ok=True)
    probe_mjs = work_dir / "ego_scrape.mjs"
    finish_mjs = work_dir / "ego_finish.mjs"

    probe_code = f"""
const targetUrl = {json.dumps(url)};
const task = await taskSpace("kb-worker-scrape");
const page = task.page("p1");
let scrapeErr = "";
let data = {{}};

try {{
  await page.goto(targetUrl, {{ waitUntil: "domcontentloaded", timeout: 25000 }});
  await page.waitForTimeout(4000);

  const hostNow = new URL(await page.url()).hostname.toLowerCase();

  // 小红书多图笔记：自动点击轮播下一张箭头展开全部懒加载图片
  if (hostNow.includes("xiaohongshu.com")) {{
    for (let step = 0; step < 14; step++) {{
      const clicked = await page.evaluate(() => {{
        const btn = document.querySelector(".swiper-button-next, .arrow-right, [class*='next'][class*='btn'], [class*='right'][class*='arrow']");
        if (!btn) return false;
        const cls = String(btn.className || "");
        if (cls.includes("disabled")) return false;
        btn.click();
        return true;
      }});
      if (!clicked) break;
      await page.waitForTimeout(350);
    }}
  }}

  data = await page.evaluate(() => {{
    const host = location.hostname.toLowerCase();
    const images = [];
    const seen = new Set();
    const pushImg = (rawSrc) => {{
      if (!rawSrc || !rawSrc.startsWith("http")) return -1;
      const low = rawSrc.toLowerCase();
      if (low.includes("avatar") || low.includes("profile_images") || low.includes("emoji") || low.includes("qrcode") || low.includes("icon")) {{
        return -1;
      }}
      if (!seen.has(rawSrc)) {{
        seen.add(rawSrc);
        images.push(rawSrc);
      }}
      return images.indexOf(rawSrc) + 1;
    }};

    // 0. 拦截 404 / 风控错误页
    if (location.pathname.startsWith("/404") || location.search.includes("error_code=")) {{
      return {{ errorPage: true, finalUrl: location.href, title: document.title }};
    }}

    // 1. X / Twitter 专属提取（支持推文 + X Article）
    if (host.includes("x.com") || host.includes("twitter.com")) {{
      const artView = document.querySelector('[data-testid="twitterArticleReadView"]');
      if (artView) {{
        const artTitle = artView.querySelector("h1, [data-testid='twitter-article-title']")?.innerText?.trim() || document.title || "X长文";
        artView.querySelectorAll("img").forEach((img) => {{
          const src = img.currentSrc || img.src || "";
          const idx = pushImg(src);
          if (idx > 0) img.replaceWith(document.createTextNode(`\\n\\n{{{{IMG_${{String(idx).padStart(2, "0")}}}}}}\\n\\n`));
        }});
        const text = (artView.innerText || "").replace(/\\n{{3,}}/g, "\\n\\n").trim();
        return {{ platform: "X Article", title: artTitle, text, images, finalUrl: location.href }};
      }}

      const firstTweet = document.querySelector('article[data-testid="tweet"]');
      if (firstTweet) {{
        const authorEl = firstTweet.querySelector('[data-testid="User-Name"]');
        const author = (authorEl?.innerText || "").split("\\n")[0].trim();
        const tweetTextEl = firstTweet.querySelector('[data-testid="tweetText"]');
        const tweetText = (tweetTextEl?.innerText || "").trim();
        const hasVideo = Boolean(
          firstTweet.querySelector('[data-testid="videoPlayer"], [data-testid="videoComponent"], video')
        );
        firstTweet.querySelectorAll('[data-testid="tweetPhoto"] img, [data-testid="card.layoutLarge.media"] img, img[src*="pbs.twimg.com/media"]').forEach((img) => {{
          pushImg(img.currentSrc || img.src || "");
        }});
        const imgTokens = images.map((_, i) => `{{{{IMG_${{String(i + 1).padStart(2, "0")}}}}}}`).join("\\n");
        const fullText = [tweetText, imgTokens].filter(Boolean).join("\\n\\n");
        return {{
          platform: "X (Twitter)",
          title: author ? `${{author}}的X动态：${{tweetText.slice(0, 18)}}` : (document.title || "X动态"),
          text: fullText,
          images,
          finalUrl: location.href,
          hasVideo,
        }};
      }}
    }}

    // 2. 小红书专属提取（优先读取 window.__INITIAL_STATE__ 拿全量高清图与完整正文，无需登录/无视弹窗）
    if (host.includes("xiaohongshu.com")) {{
      const s = window.__INITIAL_STATE__;
      const noteMap = s?.note?.noteDetailMap || s?.note?.note || null;
      if (noteMap) {{
        const keys = Object.keys(noteMap).filter((k) => k && (noteMap[k]?.note || noteMap[k]?.title || noteMap[k]?.desc));
        if (keys.length > 0) {{
          const firstNote = noteMap[keys[0]]?.note || noteMap[keys[0]];
          const title = String(firstNote?.title || "").trim() || document.title || "小红书笔记";
          const desc = String(firstNote?.desc || "").trim();
          for (const item of (firstNote?.imageList || [])) {{
            let u = item?.urlDefault || item?.urlPre || item?.infoList?.[0]?.url || "";
            if (u.startsWith("http://")) u = "https://" + u.slice(7);
            pushImg(u);
          }}
          const imgTokens = images.map((_, i) => `{{{{IMG_${{String(i + 1).padStart(2, "0")}}}}}}`).join("\\n");
          const fullText = [desc, imgTokens].filter(Boolean).join("\\n\\n");
          if (fullText) {{
            return {{ platform: "小红书", title, text: fullText, images, finalUrl: location.href }};
          }}
        }}
      }}
      const title = document.querySelector("#detail-title, .title")?.innerText?.trim() || document.title || "小红书笔记";
      const desc = document.querySelector("#detail-desc, .note-content, .desc")?.innerText?.trim() || "";
      document.querySelectorAll(".swiper-slide img, .media-container img, .note-slider img, [class*='carousel'] img").forEach((img) => {{
        const src = img.getAttribute("data-src") || img.currentSrc || img.src || "";
        pushImg(src);
      }});
      const imgTokens = images.map((_, i) => `{{{{IMG_${{String(i + 1).padStart(2, "0")}}}}}}`).join("\\n");
      const fullText = [desc, imgTokens].filter(Boolean).join("\\n\\n");
      return {{ platform: "小红书", title, text: fullText, images, finalUrl: location.href }};
    }}

    // 3. 通用强 JS 页面（小黑盒、公众号、其他站点）
    const title = document.querySelector("h1")?.innerText?.trim() || document.title || "";
    const bodyRoot = document.querySelector("#js_content")
      || document.querySelector("article")
      || document.querySelector("main")
      || document.body;

    const imgs = [...(bodyRoot || document.body).querySelectorAll("img")];
    imgs.forEach((img) => {{
      const src = img.getAttribute("data-src") || img.getAttribute("data-original") || img.currentSrc || img.src || "";
      if ((img.naturalWidth || 0) > 0 && img.naturalWidth < 180) return;
      if (img.alt === "QR Code") return;
      const idx = pushImg(src);
      if (idx > 0) {{
        img.replaceWith(document.createTextNode(`\\n\\n{{{{IMG_${{String(idx).padStart(2, "0")}}}}}}\\n\\n`));
      }}
    }});

    const text = ((bodyRoot || document.body).innerText || "")
      .replace(/\\n{{3,}}/g, "\\n\\n")
      .trim();
    const platform = host.includes("xiaoheihe.cn") ? "小黑盒" : (host.includes("weixin.qq.com") ? "微信公众号" : host);
    return {{ platform, title, text, images, finalUrl: location.href }};
  }});
}} catch (err) {{
  scrapeErr = String(err?.message || err);
}} finally {{
  console.log("__EGO_JSON_START__");
  console.log(JSON.stringify({{ spaceId: task.spaceId, scrapeErr, ...data }}));
  console.log("__EGO_JSON_END__");
}}
"""
    probe_mjs.write_text(probe_code, encoding="utf-8")

    with _EGO_LOCK:
        space_id: int | None = None
        payload: dict = {}
        try:
            raw_out = _run_ego_mjs(probe_mjs, server_name, timeout_s=75, proxy_override=proxy_override)
            start = raw_out.find("__EGO_JSON_START__")
            end = raw_out.find("__EGO_JSON_END__")
            if start == -1 or end == -1:
                raise RuntimeError(f"Ego 输出缺少 JSON 标记: {raw_out[-300:]}")
            payload = json.loads(raw_out[start + len("__EGO_JSON_START__") : end].strip())
            space_id = payload.get("spaceId")
        finally:
            if space_id is not None:
                finish_mjs.write_text(
                    f"const task = await taskSpace({int(space_id)}); await task.finish({{ keep: [] }});\n",
                    encoding="utf-8",
                )
                try:
                    _run_ego_mjs(finish_mjs, server_name, timeout_s=20, proxy_override=proxy_override)
                except Exception as exc:
                    logger.warning(f"Ego TaskSpace 收尾异常 (space={space_id}): {exc}")

    scrape_err = str(payload.get("scrapeErr") or "").strip()
    if scrape_err:
        err_obj = RuntimeError(f"Ego 渲染页面异常: {scrape_err}")
        hint = format_overseas_timeout_hint(url, err_obj, active_proxy=resolve_active_proxy(proxy_override))
        if hint:
            raise RuntimeError(hint) from err_obj
        raise err_obj

    if payload.get("errorPage"):
        raise RuntimeError(f"目标页面返回错误页/404 ({payload.get('finalUrl')})")
    text = str(payload.get("text") or "").strip()
    if len(text) < 15 and not payload.get("images"):
        raise RuntimeError("Ego 渲染后仍未获取到正文或图片（可能遇到登录墙或验证码）")

    return ScrapedArticle(
        platform=str(payload.get("platform") or "网页渲染抓取"),
        url=str(payload.get("finalUrl") or url),
        title=str(payload.get("title") or "网页收藏"),
        author="",
        body_with_placeholders=text,
        image_urls=list(payload.get("images") or []),
        referer=str(payload.get("finalUrl") or url),
        has_video=bool(payload.get("hasVideo", False)),
    )


def _is_valid_video_file(path: Path) -> bool:
    """校验下载文件为有效视频而非 HTML/JSON 错误页。"""
    if not path.is_file() or path.stat().st_size < 64 * 1024:
        return False
    head = path.read_bytes()[:4096]
    head_stripped = head.lstrip().lower()
    if head_stripped.startswith((b"<html", b"<!doc", b"{")):
        return False
    first32 = head[:32]
    if b"ftyp" in first32 or first32.startswith(b"FLV") or first32.startswith(b"\x1a\x45\xdf\xa3"):
        return True
    return b"<html" not in head.lower()


def _download_video_stream(
    url: str,
    out_path: Path,
    *,
    user_agent: str,
    cookie_header: str,
    referer: str,
    proxy_override: str = "",
    timeout_s: int = 120,
) -> bool:
    """流式下载视频（实时跟随 Windows 系统代理），并校验文件头。"""
    headers = {
        "Referer": referer or "https://www.douyin.com/",
        "User-Agent": user_agent or (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        ),
    }
    if cookie_header.strip():
        headers["Cookie"] = cookie_header.strip()

    active_proxy = resolve_active_proxy(proxy_override)
    proxies = {"http": active_proxy, "https": active_proxy} if active_proxy else {}
    try:
        resp = cf_requests.get(
            url,
            headers=headers,
            impersonate="chrome",
            stream=True,
            allow_redirects=True,
            timeout=timeout_s,
            proxies=proxies,
        )
        if resp.status_code not in (200, 206):
            return False
        with out_path.open("wb") as fp:
            for chunk in resp.iter_content(chunk_size=128 * 1024):
                if chunk:
                    fp.write(chunk)
        if _is_valid_video_file(out_path):
            return True
        out_path.unlink(missing_ok=True)
    except Exception as exc:
        logger.debug(f"抖音流式拉取尝试失败 (proxy={bool(active_proxy)}): {exc}")
        out_path.unlink(missing_ok=True)
    return False


def download_douyin_video_with_ego(
    url: str,
    work_dir: Path,
    *,
    server_name: str = "",
    proxy_override: str = "",
    proxy: str | None = None,
    timeout_s: int = 120,
) -> EgoVideoResult:
    """当 vext 直连抖音触发 403/风控时，通过默认 Ego 实例静默提取并拉取本地视频。"""
    eff_override = proxy_override if proxy is None else proxy
    work_dir.mkdir(parents=True, exist_ok=True)
    m_vid = _DOUYIN_VID_RE.search(url)
    target_url = f"https://www.douyin.com/video/{m_vid.group(1)}" if m_vid else url
    default_canonical = target_url if m_vid else url

    probe_mjs = work_dir / "ego_douyin_probe.mjs"
    fetch_mjs = work_dir / "ego_douyin_fetch.mjs"
    finish_mjs = work_dir / "ego_douyin_finish.mjs"
    out_path = work_dir / "douyin_ego.mp4"

    probe_code = f"""
const targetUrl = {json.dumps(target_url)};
const task = await taskSpace("kb-worker-douyin-video");
const page = task.page("p1");
let probeErr = "";
let payloadData = {{}};
let cookieHeader = "";

try {{
  await page.goto(targetUrl, {{ waitUntil: "domcontentloaded", timeout: 30000 }});
  for (let i = 0; i < 10; i++) {{
    await page.waitForTimeout(1000);
    const ready = await page.evaluate(() => {{
      const closeBtn = document.querySelector('.dy-account-close, [class*="login-guide"] [class*="close"]');
      if (closeBtn && typeof closeBtn.click === "function") {{
        try {{ closeBtn.click(); }} catch (_e) {{}}
      }}
      const hasVideo = [...document.querySelectorAll("video, video source")].some((el) => {{
        const s = el.currentSrc || el.src || el.getAttribute("src") || "";
        return s.startsWith("http");
      }});
      const hasRes = performance.getEntriesByType("resource").some((r) => {{
        const n = r.name || "";
        return /(douyinvod\\.com|bytevcloud|snssdk\\.com\\/aweme|aweme\\/v1\\/play|\\/video\\/tos\\/)/i.test(n)
          && !/\\.(js|css|jpg|jpeg|png|webp|gif|svg|woff2?|m3u8)(\\?|$)/i.test(n);
      }});
      return hasVideo || hasRes;
    }});
    if (ready) {{
      await page.waitForTimeout(500);
      break;
    }}
  }}

  payloadData = await page.evaluate(() => {{
    const urls = [];
    const seen = new Set();
    const pushUrl = (raw) => {{
      if (!raw || typeof raw !== "string") return;
      let u = raw.trim();
      if (u.startsWith("//")) u = "https:" + u;
      if (!u.startsWith("http")) return;
      if (u.startsWith("blob:")) return;
      if (/\\.(js|css|jpg|jpeg|png|webp|gif|svg|woff2?|m3u8)(\\?|$)/i.test(u)) return;
      if (!seen.has(u)) {{
        seen.add(u);
        urls.push(u);
      }}
    }};

    // 1. DOM <video> / <source>
    document.querySelectorAll("video, video source").forEach((el) => {{
      pushUrl(el.currentSrc || el.src || el.getAttribute("src") || "");
    }});

    // 2. Performance Resource Timing
    performance.getEntriesByType("resource").forEach((r) => {{
      const n = r.name || "";
      if (/(douyinvod\\.com|bytevcloud|snssdk\\.com\\/aweme|aweme\\/v1\\/play|\\/video\\/tos\\/)/i.test(n)) {{
        pushUrl(n);
      }}
    }});

    // 3. RENDER_DATA / window._ROUTER_DATA
    const collectPlayAddr = (obj, depth = 0) => {{
      if (!obj || typeof obj !== "object" || depth > 12) return;
      if (Array.isArray(obj)) {{
        for (const item of obj) collectPlayAddr(item, depth + 1);
        return;
      }}
      for (const [k, v] of Object.entries(obj)) {{
        if ((k === "play_addr" || k === "playAddr") && v && typeof v === "object") {{
          const list = v.url_list || v.urlList || (Array.isArray(v) ? v : []);
          if (Array.isArray(list)) {{
            for (const item of list) {{
              if (typeof item === "string") pushUrl(item);
              else if (item && typeof item.src === "string") pushUrl(item.src);
            }}
          }}
        }} else if (v && typeof v === "object") {{
          collectPlayAddr(v, depth + 1);
        }}
      }}
    }};

    const rdEl = document.querySelector("script#RENDER_DATA");
    if (rdEl && rdEl.textContent) {{
      try {{
        collectPlayAddr(JSON.parse(decodeURIComponent(rdEl.textContent)));
      }} catch (_e) {{}}
    }}
    if (window._ROUTER_DATA) {{
      try {{
        collectPlayAddr(window._ROUTER_DATA);
      }} catch (_e) {{}}
    }}

    const rawTitle = (
      document.querySelector('[data-e2e="video-desc"]')?.innerText?.trim()
      || document.querySelector("h1")?.innerText?.trim()
      || document.querySelector('meta[name="description"]')?.getAttribute("content")?.trim()
      || document.title
      || ""
    );
    const title = rawTitle.replace(/\\s*[-_]\\s*抖音.*$/, "").trim();
    return {{
      title,
      finalUrl: location.href,
      userAgent: navigator.userAgent,
      videoUrls: urls,
      docCookie: document.cookie || "",
    }};
  }});

  try {{
    const cdpRes = await page.cdp("Network.getCookies");
    const cookies = (cdpRes?.cookies || []).filter((c) => {{
      const d = String(c.domain || "").toLowerCase();
      return d.includes("douyin.com") || d.includes("douyinvod.com") || d.includes("iesdouyin.com");
    }});
    if (cookies.length > 0) {{
      cookieHeader = cookies.map((c) => `${{c.name}}=${{c.value}}`).join("; ");
    }}
  }} catch (_e) {{
    cookieHeader = payloadData.docCookie || "";
  }}
}} catch (err) {{
  probeErr = String(err?.message || err);
}} finally {{
  console.log("__EGO_JSON_START__");
  console.log(JSON.stringify({{ spaceId: task.spaceId, probeErr, cookieHeader, ...payloadData }}));
  console.log("__EGO_JSON_END__");
}}
"""
    probe_mjs.write_text(probe_code, encoding="utf-8")

    with _EGO_LOCK:
        space_id: int | None = None
        payload: dict = {}
        try:
            raw_out = _run_ego_mjs(probe_mjs, server_name, timeout_s=75, proxy_override=eff_override)
            start = raw_out.find("__EGO_JSON_START__")
            end = raw_out.find("__EGO_JSON_END__")
            if start == -1 or end == -1:
                raise RuntimeError(f"Ego 抖音探测缺少 JSON 标记: {raw_out[-300:]}")
            payload = json.loads(raw_out[start + len("__EGO_JSON_START__") : end].strip())
            space_id = payload.get("spaceId")

            video_urls: list[str] = [str(u) for u in (payload.get("videoUrls") or []) if u]
            final_url = str(payload.get("finalUrl") or default_canonical)
            user_agent = str(payload.get("userAgent") or "")
            cookie_header = str(payload.get("cookieHeader") or payload.get("docCookie") or "")

            downloaded = False
            for cand_url in video_urls:
                if _download_video_stream(
                    cand_url,
                    out_path,
                    user_agent=user_agent,
                    cookie_header=cookie_header,
                    referer=final_url,
                    proxy_override=eff_override,
                    timeout_s=timeout_s,
                ):
                    downloaded = True
                    break

            if not downloaded and space_id is not None and video_urls:
                out_posix = out_path.resolve().as_posix()
                fetch_code = f"""
const task = await taskSpace({int(space_id)});
const page = task.page("p1");
const urls = {json.dumps(video_urls[:2])};
let okUrl = "";
for (const u of urls) {{
  try {{
    const res = await page.fetch(u, {{ saveAs: {json.dumps(out_posix)}, timeout: 90000 }});
    if (res && res.ok) {{
      okUrl = u;
      break;
    }}
  }} catch (_e) {{}}
}}
console.log(JSON.stringify({{ okUrl }}));
"""
                fetch_mjs.write_text(fetch_code, encoding="utf-8")
                try:
                    _run_ego_mjs(fetch_mjs, server_name, timeout_s=110, proxy_override=eff_override)
                    if _is_valid_video_file(out_path):
                        downloaded = True
                    else:
                        out_path.unlink(missing_ok=True)
                except Exception as exc:
                    logger.warning(f"Ego page.fetch 抖音视频兜底失败: {exc}")
                    out_path.unlink(missing_ok=True)

            if not downloaded:
                probe_err = payload.get("probeErr") or ""
                raise RuntimeError(
                    f"Ego 抖音视频拉取失败（候选视频流 {len(video_urls)} 条"
                    f"{f'，探测异常: {probe_err}' if probe_err else ''}）"
                )
        finally:
            if space_id is not None:
                finish_mjs.write_text(
                    f"const task = await taskSpace({int(space_id)}); await task.finish({{ keep: [] }});\n",
                    encoding="utf-8",
                )
                try:
                    _run_ego_mjs(finish_mjs, server_name, timeout_s=20, proxy_override=eff_override)
                except Exception as exc:
                    logger.warning(f"Ego 抖音 TaskSpace 收尾异常 (space={space_id}): {exc}")

    clean_title = str(payload.get("title") or "").strip()
    final_canonical = str(payload.get("finalUrl") or default_canonical)
    return EgoVideoResult(
        video_path=out_path,
        title=clean_title,
        canonical_url=final_canonical,
        platform="抖音",
    )
