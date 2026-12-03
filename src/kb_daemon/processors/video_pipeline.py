"""视频解析流水线：零改动复用 vext 内核 + 实时系统代理动态同步 + 超长视频 480p 预下载。"""
from __future__ import annotations

import copy
import json
import re
import shutil
import subprocess
import sys
import tomllib
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse, urlunparse

from curl_cffi import requests as cf_requests
from loguru import logger

from kb_daemon.config import Settings
from kb_daemon.llm_deepseek import DeepSeekClient
from kb_daemon.net_proxy import (
    build_clean_subprocess_env,
    format_overseas_timeout_hint,
    resolve_active_proxy,
)
from kb_daemon.router import canonicalize_url
from kb_daemon.scrapers.ego_worker import EgoVideoResult, download_douyin_video_with_ego
from kb_daemon.vault_writer import (
    STEM_PLACEHOLDER,
    build_tip_callout,
    commit_note_atomically,
    escape_title_hashtags,
    format_tags_line,
)


def _format_duration(seconds: float) -> str:
    total = max(0, int(round(seconds)))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h:02d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def _is_douyin_url(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return "douyin.com" in host or "iesdouyin.com" in host


def _normalize_platform_name(raw_platform: str, url: str) -> str:
    raw = raw_platform.strip()
    low_raw = raw.lower()
    host = (urlparse(url).hostname or "").lower()
    if "douyin" in low_raw or "douyin.com" in host or "iesdouyin.com" in host:
        return "抖音"
    if "bilibili" in low_raw or "bilibili.com" in host or "b23.tv" in host or "bili2233.cn" in host:
        return "B站"
    if "youtube" in low_raw or "youtube.com" in host or "youtu.be" in host:
        return "YouTube"
    if "twitter" in low_raw or "x.com" in host or "twitter.com" in host:
        return "X (Twitter)"
    if not raw or low_raw == "local":
        return "在线视频"
    return raw


def _parse_ts_seconds(ts: str) -> float | None:
    s = str(ts).strip()
    if not s:
        return None
    if re.fullmatch(r"\d+(?:\.\d+)?", s):
        return float(s)
    parts = s.split(":")
    if len(parts) not in (2, 3):
        return None
    try:
        nums = [float(p) for p in parts]
    except ValueError:
        return None
    if len(nums) == 2:
        return nums[0] * 60 + nums[1]
    return nums[0] * 3600 + nums[1] * 60 + nums[2]


def _ensure_four_timestamps(timestamps: list[str], duration_s: float) -> list[str]:
    """清洗封面时间戳；不足 4 个时按时长比例补齐 4 个升序时间戳。"""
    valid: list[tuple[float, str]] = []
    seen_sec: set[int] = set()
    for ts in timestamps:
        sec = _parse_ts_seconds(ts)
        if sec is None or sec < 0:
            continue
        if duration_s > 0 and sec > duration_s:
            sec = max(0.0, duration_s - 1.0)
        key = int(round(sec))
        if key not in seen_sec:
            seen_sec.add(key)
            valid.append((sec, _format_duration(sec)))

    if len(valid) >= 4:
        valid.sort(key=lambda x: x[0])
        return [item[1] for item in valid[:4]]

    if duration_s >= 4.0:
        fallback_ratios = [0.15, 0.40, 0.65, 0.85]
        for ratio in fallback_ratios:
            if len(valid) >= 4:
                break
            sec = max(1.0, min(duration_s - 1.0, duration_s * ratio))
            key = int(round(sec))
            if key not in seen_sec:
                seen_sec.add(key)
                valid.append((sec, _format_duration(sec)))
        valid.sort(key=lambda x: x[0])
        return [item[1] for item in valid[:4]]

    return [item[1] for item in valid]


BILI_UPOS_MIRRORS = [
    "upos-sz-mirror08c.bilivideo.com",
    "upos-sz-mirrorcos.bilivideo.com",
    "upos-sz-mirrorali.bilivideo.com",
    "upos-sz-mirrorhw.bilivideo.com",
    "upos-sz-mirroraliov.bilivideo.com",
    "upos-hz-mirrorakam.akamaized.net",
]
_FFMPEG_CACHE: dict[str, str | None] = {}


def _is_bilibili_url(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return "bilibili.com" in host or "b23.tv" in host or "bili2233.cn" in host


def _deep_merge_dict(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge_dict(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def _format_toml_value(val: Any) -> str:
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, (int, float)):
        return str(val)
    if isinstance(val, str):
        return json.dumps(val, ensure_ascii=False)
    if isinstance(val, list):
        return "[" + ", ".join(_format_toml_value(x) for x in val) + "]"
    return json.dumps(str(val), ensure_ascii=False)


def _dump_toml_sections(cfg: dict[str, Any]) -> str:
    lines: list[str] = []
    for key, val in cfg.items():
        if not isinstance(val, dict):
            lines.append(f"{key} = {_format_toml_value(val)}")
    for sec, body in cfg.items():
        if isinstance(body, dict):
            lines.append(f"\n[{sec}]")
            for k, v in body.items():
                lines.append(f"{k} = {_format_toml_value(v)}")
    return "\n".join(lines).strip() + "\n"


def _build_vext_runtime_config(
    out_path: Path,
    *,
    active_proxy: str,
    is_long: bool,
    settings: Settings,
) -> Path:
    """只读合并用户私有 vext 配置与长视频覆盖，动态注入实时 proxy 写到临时 TOML（绝不修改原仓库/原配置）。"""
    merged: dict[str, Any] = {}
    user_vext_cfg = Path.home() / ".config" / "video-extractor" / "config.local.toml"
    if user_vext_cfg.is_file():
        try:
            merged = _deep_merge_dict(merged, tomllib.loads(user_vext_cfg.read_text(encoding="utf-8")))
        except Exception as exc:
            logger.debug(f"读取用户 vext config.local.toml 失败，使用默认合并: {exc}")

    if is_long and settings.long_video_config.is_file():
        try:
            long_cfg = tomllib.loads(settings.long_video_config.read_text(encoding="utf-8"))
            merged = _deep_merge_dict(merged, long_cfg)
        except Exception as exc:
            logger.warning(f"读取长视频配置文件失败: {exc}")

    merged.setdefault("network", {})
    merged["network"]["proxy"] = active_proxy
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(_dump_toml_sections(merged), encoding="utf-8")
    return out_path


def _resolve_vext_ffmpeg(settings: Settings) -> str | None:
    """探测系统 PATH 或 vext 虚拟环境自带的 imageio-ffmpeg 可执行文件。"""
    cache_key = str(settings.vext_python)
    if cache_key in _FFMPEG_CACHE:
        return _FFMPEG_CACHE[cache_key]

    which_exe = shutil.which("ffmpeg")
    if which_exe and Path(which_exe).is_file():
        _FFMPEG_CACHE[cache_key] = which_exe
        return which_exe

    try:
        proc = subprocess.run(
            [str(settings.vext_python), "-c", "import imageio_ffmpeg; print(imageio_ffmpeg.get_ffmpeg_exe())"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
        )
        exe = (proc.stdout or "").strip().splitlines()[-1].strip() if proc.stdout else ""
        if proc.returncode == 0 and exe and Path(exe).is_file():
            _FFMPEG_CACHE[cache_key] = exe
            return exe
    except Exception as exc:
        logger.debug(f"探测 vext imageio-ffmpeg 失败: {exc}")

    _FFMPEG_CACHE[cache_key] = None
    return None


def _probe_video_meta(url: str, settings: Settings) -> dict:
    active_proxy = resolve_active_proxy(settings.proxy_override)
    cmd = [sys.executable, "-m", "yt_dlp", "--dump-single-json", "--skip-download", "--no-playlist", "--socket-timeout", "15"]
    if active_proxy:
        cmd += ["--proxy", active_proxy]
    cmd.append(url)
    env = build_clean_subprocess_env(active_proxy=active_proxy)
    try:
        proc = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=45,
            env=env,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return json.loads(proc.stdout)
    except Exception as exc:
        logger.warning(f"预探测视频元信息失败（将按常规流程尝试）: {exc}")
    return {}


def _download_bili_stream_via_upos(
    stream_url: str,
    dst: Path,
    *,
    referer: str,
    proxy_override: str,
    timeout_s: float = 180.0,
) -> str:
    """用 B 站 UPOS 镜像域名轮询流式下载媒体流，实时跟随当前系统代理。"""
    parsed = urlparse(stream_url)
    candidates = [stream_url]
    for host in BILI_UPOS_MIRRORS:
        if host and host != parsed.hostname:
            candidates.append(urlunparse(parsed._replace(netloc=host)))

    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        ),
        "Referer": referer or "https://www.bilibili.com/",
        "Origin": "https://www.bilibili.com",
        "Accept": "*/*",
    }
    active_proxy = resolve_active_proxy(proxy_override)
    proxies = {"http": active_proxy, "https": active_proxy} if active_proxy else {}

    last_err = "unknown"
    for cand in candidates:
        try:
            resp = cf_requests.get(
                cand,
                headers=headers,
                impersonate="chrome",
                stream=True,
                allow_redirects=True,
                timeout=timeout_s,
                proxies=proxies,
            )
            if resp.status_code not in (200, 206):
                last_err = f"HTTP {resp.status_code} on {urlparse(cand).hostname}"
                continue
            written = 0
            with dst.open("wb") as fp:
                for chunk in resp.iter_content(chunk_size=256 * 1024):
                    if chunk:
                        fp.write(chunk)
                        written += len(chunk)
            if written > 0:
                return urlparse(cand).hostname or "origin"
            dst.unlink(missing_ok=True)
        except Exception as exc:
            last_err = f"{type(exc).__name__}: {exc}"
            dst.unlink(missing_ok=True)
    raise RuntimeError(f"B 站 UPOS 镜像流式下载全部失败: {last_err}")


def _bili_upos_pre_download(meta: dict, dl_dir: Path, ffmpeg_exe: str | None, settings: Settings) -> Path:
    """从 B 站元数据挑选 <=480p（回退 <=720p/可用流）音视频流，经 UPOS 镜像下载并无损合流。"""
    formats = meta.get("formats") or []
    referer = str(meta.get("webpage_url") or "https://www.bilibili.com/")
    timeout_s = float(min(600, max(120, settings.pre_download_timeout_s // 2)))

    combined = [
        f
        for f in formats
        if f.get("url")
        and f.get("vcodec") not in (None, "none")
        and f.get("acodec") not in (None, "none")
        and (f.get("height") or 0) <= 480
    ]
    if combined:
        best = max(combined, key=lambda f: (f.get("height") or 0, f.get("tbr") or 0))
        out_path = dl_dir / f"source.{best.get('ext') or 'mp4'}"
        _download_bili_stream_via_upos(
            best["url"],
            out_path,
            referer=referer,
            proxy_override=settings.proxy_override,
            timeout_s=timeout_s,
        )
        return out_path

    v_cands = [
        f
        for f in formats
        if f.get("url") and f.get("vcodec") not in (None, "none") and (f.get("height") or 0) <= 480
    ]
    if not v_cands:
        v_cands = [
            f
            for f in formats
            if f.get("url") and f.get("vcodec") not in (None, "none") and (f.get("height") or 0) <= 720
        ]
    if not v_cands:
        v_cands = [f for f in formats if f.get("url") and f.get("vcodec") not in (None, "none")]
    if not v_cands:
        raise RuntimeError("B 站元数据中未找到可用视频流")

    v_best = max(v_cands, key=lambda f: (f.get("height") or 0, f.get("tbr") or 0))
    v_tmp = dl_dir / f"_v_tmp.{v_best.get('ext') or 'm4s'}"
    _download_bili_stream_via_upos(
        v_best["url"],
        v_tmp,
        referer=referer,
        proxy_override=settings.proxy_override,
        timeout_s=timeout_s,
    )

    a_cands = [
        f
        for f in formats
        if f.get("url") and f.get("acodec") not in (None, "none") and f.get("vcodec") in (None, "none")
    ]
    if not a_cands:
        a_cands = [f for f in formats if f.get("url") and f.get("acodec") not in (None, "none")]
    if not a_cands:
        final_v = dl_dir / "source.mp4"
        v_tmp.rename(final_v)
        return final_v

    a_best = max(a_cands, key=lambda f: f.get("abr") or f.get("tbr") or 0)
    a_tmp = dl_dir / f"_a_tmp.{a_best.get('ext') or 'm4s'}"
    merged = dl_dir / "source.mkv"
    try:
        _download_bili_stream_via_upos(
            a_best["url"],
            a_tmp,
            referer=referer,
            proxy_override=settings.proxy_override,
            timeout_s=timeout_s,
        )
        if not ffmpeg_exe:
            raise RuntimeError("未找到可用的 ffmpeg，无法合并 B 站分离音视频流")
        proc = subprocess.run(
            [ffmpeg_exe, "-y", "-i", str(v_tmp), "-i", str(a_tmp), "-c", "copy", str(merged)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=180,
        )
        if proc.returncode != 0 or not merged.is_file():
            raise RuntimeError(f"ffmpeg 合流失败: {proc.stderr[-300:]}")
    except Exception:
        v_tmp.unlink(missing_ok=True)
        a_tmp.unlink(missing_ok=True)
        merged.unlink(missing_ok=True)
        raise

    v_tmp.unlink(missing_ok=True)
    a_tmp.unlink(missing_ok=True)
    return merged


def _pre_download_long_video(
    url: str,
    dl_dir: Path,
    settings: Settings,
    *,
    meta: dict | None = None,
) -> tuple[Path, Path | None]:
    """为 >45 分钟或 >400MB 超长视频预拉取 <=480p 本地文件与字幕，绕过 vext 500MB/240s 限制。"""
    dl_dir.mkdir(parents=True, exist_ok=True)
    ffmpeg_exe = _resolve_vext_ffmpeg(settings)
    is_bili = _is_bilibili_url(url)
    active_proxy = resolve_active_proxy(settings.proxy_override)

    cmd = [
        sys.executable,
        "-m",
        "yt_dlp",
        "--no-playlist",
        "-f",
        "bv*[height<=480]+ba/b[height<=480]/bv*+ba/b",
        "--write-subs",
        "--write-auto-subs",
        "--sub-langs",
        "zh-Hans,zh,zh-CN,en",
        "--socket-timeout",
        "30",
        "--retries",
        "5",
        "-o",
        str(dl_dir / "source.%(ext)s"),
    ]
    if ffmpeg_exe:
        cmd += ["--ffmpeg-location", ffmpeg_exe]
    if is_bili:
        cmd += ["--add-header", "Referer:https://www.bilibili.com/"]
    if active_proxy:
        cmd += ["--proxy", active_proxy]
    cmd.append(url)

    env = build_clean_subprocess_env(active_proxy=active_proxy)
    proc = subprocess.run(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=settings.pre_download_timeout_s,
        env=env,
    )

    sub_files = [p for p in dl_dir.glob("source.*") if p.is_file() and p.suffix.lower() in {".vtt", ".srt", ".json"}]
    sub_file = sub_files[0] if sub_files else None
    media_files = [
        p for p in dl_dir.glob("source.*") if p.is_file() and p.suffix.lower() not in {".vtt", ".srt", ".json", ".part", ".ytdl"}
    ]

    if proc.returncode == 0 and len(media_files) == 1:
        return media_files[0], sub_file

    if is_bili:
        logger.warning(f"B 站长视频 yt-dlp 预下载失败，切换 UPOS 镜像流式下载与无损合流兜底: {proc.stderr[-300:]}")
        for leftover in dl_dir.glob("source.*"):
            if leftover.is_file() and leftover.suffix.lower() not in {".vtt", ".srt", ".json"}:
                leftover.unlink(missing_ok=True)
        meta_use = meta if (meta and meta.get("formats")) else _probe_video_meta(url, settings)
        merged_path = _bili_upos_pre_download(meta_use, dl_dir, ffmpeg_exe, settings)
        return merged_path, sub_file

    if proc.returncode != 0:
        err = RuntimeError(f"长视频预下载失败: {proc.stderr[-400:]}")
        hint = format_overseas_timeout_hint(url, err, active_proxy=active_proxy)
        if hint:
            raise RuntimeError(hint) from err
        raise err
    raise RuntimeError("长视频预下载后未找到有效视频文件")


def _run_vext(
    *,
    source: str,
    extract_dir: Path,
    settings: Settings,
    subtitle_file: Path | None = None,
    is_long: bool = False,
    duration_s: float = 0.0,
) -> dict:
    active_proxy = resolve_active_proxy(settings.proxy_override)
    runtime_cfg = _build_vext_runtime_config(
        extract_dir.parent / "vext_runtime.toml",
        active_proxy=active_proxy,
        is_long=is_long,
        settings=settings,
    )

    cmd = [
        str(settings.vext_exe),
        "extract",
        source,
        "--output-dir",
        str(extract_dir),
        "--config",
        str(runtime_cfg),
        "--keep-work",
    ]
    if subtitle_file is not None:
        cmd += ["--subtitle-file", str(subtitle_file)]
    if is_long and duration_s > 0:
        interval = max(15.0, round(duration_s / 60.0, 1))
        max_frames = 90 if duration_s > 5400 else 72
        cmd += [
            "--interval",
            str(interval),
            "--max-frames",
            str(max_frames),
        ]

    env = build_clean_subprocess_env(active_proxy=active_proxy)
    env["PYTHONIOENCODING"] = "utf-8"
    proc = subprocess.run(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=max(600, settings.pre_download_timeout_s),
        env=env,
    )
    if proc.returncode != 0:
        err = RuntimeError(f"vext 提取失败: {proc.stderr[-500:]}")
        hint = format_overseas_timeout_hint(source, err, active_proxy=active_proxy)
        if hint:
            raise RuntimeError(hint) from err
        raise err
    return json.loads(proc.stdout)


def _generate_cover(
    *,
    video_source_dir: Path,
    timestamps: list[str],
    stage_cover_target: Path,
    settings: Settings,
) -> Path | None:
    if len(timestamps) < 4:
        return None
    cmd = [
        str(settings.vext_python),
        str(settings.cover_script),
        "--video",
        str(video_source_dir),
        "--timestamps",
        ",".join(timestamps[:4]),
        "--output",
        str(stage_cover_target),
        "--json",
    ]
    try:
        proc = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
        )
        if proc.returncode == 0 and stage_cover_target.is_file():
            return stage_cover_target
        logger.warning(f"封面拼图生成失败，跳过封面写入: {proc.stderr[-300:]}")
    except Exception as exc:
        logger.warning(f"封面拼图调用异常，跳过封面写入: {exc}")
    return None


def process_video(
    *,
    url: str,
    remark: str | None,
    settings: Settings,
    llm: DeepSeekClient,
    notify_cb: Callable[[str], None] | None = None,
    extra_context: str = "",
    fallback_title: str = "",
) -> tuple[Path, Path | None, str, str]:
    """全自动处理在线视频并原子落盘至视频解析文件夹。

    返回 `(note_path, asset_dir, title, canonical_url)`。
    """
    task_tmp = settings.tmp_dir / f"vid_{uuid.uuid4().hex[:10]}"
    extract_dir = task_tmp / "extract"
    try:
        meta = _probe_video_meta(url, settings)
        duration_s = float(meta.get("duration") or 0.0)
        approx_mb = float(meta.get("filesize_approx") or meta.get("filesize") or 0.0) / (1024 * 1024)
        is_long = (duration_s > settings.long_video_minutes * 60) or (approx_mb > settings.long_video_mb)

        if is_long and notify_cb is not None:
            dur_txt = _format_duration(duration_s) if duration_s > 0 else "超长"
            notify_cb(f"⏳ 检测到长视频（时长 `{dur_txt}`），预计耗时较长，正在后台分段处理，完成后通知你。")

        ego_res: EgoVideoResult | None = None
        if is_long:
            local_video, sub_file = _pre_download_long_video(url, task_tmp / "pre_dl", settings, meta=meta)
            manifest = _run_vext(
                source=str(local_video),
                extract_dir=extract_dir,
                settings=settings,
                subtitle_file=sub_file,
                is_long=True,
                duration_s=duration_s,
            )
            cover_video_input = local_video
        else:
            try:
                manifest = _run_vext(source=url, extract_dir=extract_dir, settings=settings)
                cover_video_input = extract_dir
            except Exception as exc:
                if not _is_douyin_url(url):
                    raise
                logger.warning(f"vext 直连抖音触发风控/失败，自动降级 Ego 浏览器拉取本地视频兜底: {exc}")
                shutil.rmtree(extract_dir, ignore_errors=True)
                ego_res = download_douyin_video_with_ego(
                    url,
                    task_tmp / "ego_dl",
                    server_name=settings.ego_server_name,
                    proxy_override=settings.proxy_override,
                )
                manifest = _run_vext(
                    source=str(ego_res.video_path),
                    extract_dir=extract_dir,
                    settings=settings,
                )
                cover_video_input = ego_res.video_path

        timeline_md = (extract_dir / "timeline.md").read_text(encoding="utf-8")
        sheet_paths = sorted((extract_dir / "sheets").glob("contact_sheet_*.jpg"))
        src_info = manifest.get("source") or {}
        media_info = manifest.get("media") or {}
        routes_info = manifest.get("routes") or {}
        real_duration_s = float(media_info.get("duration_s") or duration_s or 0.0)
        duration_str = _format_duration(real_duration_s)

        vext_title = str(src_info.get("title") or "").strip()
        if vext_title.lower() in {"source", "douyin_ego", "douyin_ego.mp4", "source.mp4"}:
            vext_title = ""
        if ego_res is not None and ego_res.title:
            raw_title = ego_res.title
        else:
            raw_title = str(vext_title or meta.get("title") or fallback_title or "未命名视频")

        platform = _normalize_platform_name(str(src_info.get("platform") or ""), url)
        raw_canonical = str(src_info.get("canonical_url") or "").strip()
        if ego_res is not None and ego_res.canonical_url:
            canonical = ego_res.canonical_url
        elif raw_canonical.startswith("http"):
            canonical = raw_canonical
        else:
            canonical = url
        final_canonical = canonicalize_url(canonical) if canonical.startswith("http") else url

        analysis = llm.analyze_video(
            timeline_md=timeline_md,
            sheet_paths=sheet_paths,
            video_title=raw_title,
            platform=platform,
            duration_str=duration_str,
            source_url=canonical,
            media_info={**media_info, "text_route": routes_info.get("text_route", "asr")},
            thinking=settings.video_thinking,
            long_threshold_chars=settings.long_timeline_chars,
            extra_context=extra_context,
        )

        cover_timestamps = _ensure_four_timestamps(analysis.cover_timestamps, real_duration_s)
        cover_staged = _generate_cover(
            video_source_dir=cover_video_input,
            timestamps=cover_timestamps,
            stage_cover_target=task_tmp / "stage_cover.jpg",
            settings=settings,
        )

        today = datetime.now().strftime("%Y-%m-%d")
        tags_line = format_tags_line(analysis.tags, "视频解析")
        safe_raw_title = escape_title_hashtags(raw_title)

        blocks: list[str] = []
        staged_assets: list[tuple[Path, str]] = []
        if cover_staged is not None:
            blocks.append(f"![核心画面导览](./assets/{STEM_PLACEHOLDER}_cover.jpg)")
            blocks.append("")
            staged_assets.append((cover_staged, f"{STEM_PLACEHOLDER}_cover.jpg"))

        blocks.extend(
            [
                f"# {analysis.title}",
                "",
                "> [!info] 视频档案",
                f"> - **原视频标题**：{safe_raw_title}",
                f"> - **基础信息**：{platform} ｜ 时长 `{duration_str}` ｜ 解析日期 `{today}` ｜ [查看原视频]({canonical})",
                f"> - **知识标签**：{tags_line}",
                "",
                analysis.body_markdown.strip(),
                "",
                "---",
            ]
        )

        # 灵感备注统一插在文末折叠逐字稿 (> [!quote]-) 正上方
        if remark:
            blocks.extend(["", build_tip_callout([remark])])

        blocks.extend(
            [
                "",
                analysis.timeline_quote_block.strip(),
                "",
            ]
        )

        note_path, asset_dir = commit_note_atomically(
            target_dir=settings.category_dir("video"),
            title_for_filename=analysis.title,
            markdown_template="\n".join(blocks),
            staged_assets=staged_assets or None,
        )
        return note_path, asset_dir, analysis.title, final_canonical
    finally:
        shutil.rmtree(task_tmp, ignore_errors=True)
