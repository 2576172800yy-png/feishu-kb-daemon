"""通用 OpenAI 兼容大模型客户端封装：视频多模态解析（含 Map-Reduce 分段）与图文/文字排版。"""
from __future__ import annotations

import base64
import json
import re
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, TypeVar

import httpx
from loguru import logger
from openai import APIConnectionError, APIStatusError, APITimeoutError, OpenAI, RateLimitError

from kb_daemon.net_proxy import format_overseas_timeout_hint, resolve_llm_proxy

T = TypeVar("T")


def build_openai_chat_kwargs(
    *,
    model: str,
    messages: list[dict],
    max_tokens: int,
    thinking_mode: str = "off",
    reasoning_effort: str = "",
    task_thinking: bool = True,
) -> dict:
    """构造多平台兼容的 OpenAI chat.completions 参数，避免向不兼容平台注入多余字段。"""
    kwargs: dict = {
        "model": model,
        "messages": messages,
        "max_tokens": max_tokens,
    }
    mode = (thinking_mode or "off").strip().lower()
    effort = (reasoning_effort or "").strip().lower()

    if mode == "deepseek":
        kwargs["extra_body"] = {"thinking": {"type": "enabled" if task_thinking else "disabled"}}
        if task_thinking and effort in {"low", "medium", "high", "xhigh", "max"}:
            kwargs["reasoning_effort"] = effort
    elif mode == "qianfan_enable":
        kwargs["extra_body"] = {"enable_thinking": True}
        if effort in {"low", "medium", "high", "xhigh", "max"}:
            kwargs["reasoning_effort"] = effort
    elif mode == "qianfan_disable":
        kwargs["extra_body"] = {"enable_thinking": False}
    elif mode == "openai_effort":
        if effort in {"none", "minimal", "low", "medium", "high", "xhigh", "max"}:
            kwargs["reasoning_effort"] = effort
    return kwargs


@dataclass(slots=True)
class VideoAnalysisResult:
    title: str
    tags: list[str]
    cover_timestamps: list[str]
    body_markdown: str
    timeline_quote_block: str
    asr_note: str = ""
    visual_notes: list[dict] = field(default_factory=list)


@dataclass(slots=True)
class ArticleFormatResult:
    title: str
    tags: list[str]
    summary: str
    body_markdown: str


@dataclass(slots=True)
class TextFormatResult:
    title: str
    tags: list[str]
    body_markdown: str


def _extract_json_block(text: str) -> dict:
    m = re.search(r"```json\s*(.*?)\s*```", text, re.S)
    if not m:
        return {}
    raw_json = m.group(1).strip()
    try:
        parsed = json.loads(raw_json)
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        start = raw_json.find("{")
        end = raw_json.rfind("}")
        if start != -1 and end > start:
            try:
                parsed = json.loads(raw_json[start : end + 1])
                return parsed if isinstance(parsed, dict) else {}
            except Exception:
                return {}
        return {}


def _strip_leading_json_block(text: str) -> str:
    cleaned = re.sub(r"^\s*```json\s*.*?\s*```\s*", "", text, count=1, flags=re.S).strip()
    lines = cleaned.splitlines()
    if lines and re.match(r"^#\s+[^#]", lines[0].strip()):
        lines = lines[1:]
        while lines and not lines[0].strip():
            lines.pop(0)
        cleaned = "\n".join(lines).strip()
    return cleaned


def _encode_image_b64(img_path: Path) -> dict:
    b64 = base64.b64encode(img_path.read_bytes()).decode("ascii")
    return {
        "type": "image_url",
        "image_url": {"url": f"data:image/jpeg;base64,{b64}", "detail": "original"},
    }


def _split_timeline_chunks(timeline_md: str, max_chars: int = 18000) -> list[tuple[str, list[str]]]:
    """按关键帧小节切分超长 timeline.md，并返回每段对应的 contact_sheet 文件名列表。"""
    parts = re.split(r"(?=^### \[#\d+)", timeline_md, flags=re.M)
    header = parts[0] if parts and not parts[0].startswith("### [#") else ""
    sections = [p for p in parts[1:] if p.strip()] if header else [p for p in parts if p.strip()]
    if not sections:
        sheets = sorted(set(re.findall(r"contact_sheet_\d+\.jpg", timeline_md)))
        return [(timeline_md, sheets)]

    chunks: list[tuple[str, list[str]]] = []
    cur: list[str] = []
    cur_len = 0
    for sec in sections:
        if cur and cur_len + len(sec) > max_chars:
            block = "\n".join(cur)
            sheets = sorted(set(re.findall(r"contact_sheet_\d+\.jpg", block)))
            chunks.append((block, sheets))
            cur = [sec]
            cur_len = len(sec)
        else:
            cur.append(sec)
            cur_len += len(sec)
    if cur:
        block = "\n".join(cur)
        sheets = sorted(set(re.findall(r"contact_sheet_\d+\.jpg", block)))
        chunks.append((block, sheets))
    return chunks


def _ts_to_seconds(ts: str) -> float | None:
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


def _build_local_quote_block(
    timeline_md: str,
    media_info: dict,
    *,
    visual_notes: list[dict] | None = None,
    asr_note: str = "",
) -> str:
    """将 timeline.md 转换为文末折叠引用块，完整保留口播并融合关键画面细节（无死链）。"""
    w = media_info.get("width", "?")
    h = media_info.get("height", "?")
    fps = media_info.get("fps", "?")
    route = media_info.get("text_route", "asr")
    asr_extra = f"；{asr_note.strip()}" if asr_note and asr_note.strip() else ""
    lines = [
        "> [!quote]- 原始解析数据参考（完整口播与画面细节，点击展开）",
        f"> - **参考参数**：`{w}×{h} @ {fps}fps` ｜ 双轨提取（文本轨 `{route}`{asr_extra}）",
        ">",
        "> **时间轴对照（口播文稿 + 关键画面细节）**：",
    ]

    speech_entries: list[dict] = []
    speech_re = re.compile(r"^-\s+`(\d{1,2}:\d{2}(?::\d{2})?)`\s+(.+)$")
    for line in timeline_md.splitlines():
        s = line.strip()
        if not s or s.startswith("### [#") or "无口播/字幕" in s:
            continue
        m = speech_re.match(s)
        if m:
            ts_str = m.group(1)
            sec = _ts_to_seconds(ts_str)
            speech_entries.append(
                {
                    "ts": ts_str,
                    "sec": sec if sec is not None else 0.0,
                    "text": m.group(2).strip(),
                    "notes": [],
                }
            )

    standalone_visuals: list[tuple[float, str, str]] = []
    for item in visual_notes or []:
        if not isinstance(item, dict):
            continue
        v_ts = str(item.get("ts") or "").strip()
        v_note = str(item.get("note") or "").strip()
        if not v_ts or not v_note:
            continue
        v_sec = _ts_to_seconds(v_ts)
        if v_sec is None:
            continue
        if speech_entries:
            best_idx = min(range(len(speech_entries)), key=lambda i: abs(speech_entries[i]["sec"] - v_sec))
            if abs(speech_entries[best_idx]["sec"] - v_sec) <= 15.0:
                speech_entries[best_idx]["notes"].append(v_note)
                continue
        standalone_visuals.append((v_sec, v_ts, v_note))

    merged_rows: list[tuple[float, str]] = []
    for ent in speech_entries:
        note_suffix = f" `[画面：{'；'.join(ent['notes'])}]`" if ent["notes"] else ""
        merged_rows.append((ent["sec"], f"> - `[{ent['ts']}]` {ent['text']}{note_suffix}"))
    for v_sec, v_ts, v_note in standalone_visuals:
        merged_rows.append((v_sec, f"> - `[{v_ts}]` `[画面：{v_note}]`"))

    merged_rows.sort(key=lambda r: r[0])
    if merged_rows:
        lines.extend(row[1] for row in merged_rows)
    else:
        lines.append("> - *（无口播或画面文本记录）*")
    return "\n".join(lines)


class DeepSeekClient:
    """通用 OpenAI 兼容 LLM 客户端（支持 DeepSeek/Gemini/百度千帆/中转站与实时系统代理切换）。"""

    def __init__(
        self,
        api_key: str,
        base_url: str,
        model: str = "deepseek-flash",
        max_retries: int = 3,
        *,
        thinking_mode: str = "deepseek",
        reasoning_effort: str = "",
        llm_use_proxy: str = "system",
        proxy_override: str = "",
        timeout_s: float = 240.0,
    ) -> None:
        if not api_key:
            raise ValueError("缺少 LLM_API_KEY（或 DEEPSEEK_API_KEY）")
        self.api_key = api_key
        self.base_url = base_url
        self.model = model
        self.max_retries = max_retries
        self.thinking_mode = (thinking_mode or "off").strip().lower()
        self.reasoning_effort = (reasoning_effort or "").strip().lower()
        self.llm_use_proxy = (llm_use_proxy or "system").strip()
        self.proxy_override = (proxy_override or "").strip()
        self.timeout_s = timeout_s

        self._client_lock = threading.Lock()
        self._cached_proxy: str | None = None
        self._http_client: httpx.Client | None = None
        self._client: OpenAI | None = None

    def _get_client(self) -> tuple[OpenAI, str]:
        """按当前实时代理获取/刷新 OpenAI 客户端，shield 陈旧环境变量并在代理切换时重建连接池。"""
        active_proxy = resolve_llm_proxy(self.llm_use_proxy, self.proxy_override)
        with self._client_lock:
            if self._client is not None and self._cached_proxy == active_proxy:
                return self._client, active_proxy
            old_http = self._http_client
            http_client = httpx.Client(
                proxy=active_proxy or None,
                trust_env=False,
                timeout=self.timeout_s,
            )
            self._http_client = http_client
            self._client = OpenAI(
                api_key=self.api_key,
                base_url=self.base_url,
                http_client=http_client,
                timeout=self.timeout_s,
            )
            self._cached_proxy = active_proxy
            if old_http is not None:
                try:
                    old_http.close()
                except Exception:
                    pass
            return self._client, active_proxy

    def close(self) -> None:
        with self._client_lock:
            if self._http_client is not None:
                try:
                    self._http_client.close()
                except Exception:
                    pass
                self._http_client = None
                self._client = None
                self._cached_proxy = None

    def _build_chat_kwargs(self, messages: list[dict], *, thinking: bool, max_tokens: int) -> dict:
        return build_openai_chat_kwargs(
            model=self.model,
            messages=messages,
            max_tokens=max_tokens,
            thinking_mode=self.thinking_mode,
            reasoning_effort=self.reasoning_effort,
            task_thinking=thinking,
        )

    def _with_retry(self, fn: Callable[[], T]) -> T:
        delays = [5, 15, 45]
        last_exc: Exception | None = None
        for attempt in range(self.max_retries + 1):
            try:
                return fn()
            except (APITimeoutError, APIConnectionError, RateLimitError) as exc:
                last_exc = exc
            except APIStatusError as exc:
                if exc.status_code < 500 and exc.status_code != 429:
                    raise
                last_exc = exc
            if attempt >= self.max_retries:
                break
            wait_s = delays[min(attempt, len(delays) - 1)]
            logger.warning(f"LLM 接口瞬态异常，{wait_s}s 后第 {attempt + 1} 次重试: {last_exc}")
            time.sleep(wait_s)
        assert last_exc is not None
        active_proxy = resolve_llm_proxy(self.llm_use_proxy, self.proxy_override)
        hint = format_overseas_timeout_hint(self.base_url, last_exc, active_proxy=active_proxy)
        if hint:
            raise RuntimeError(f"{hint}（LLM 端点不可达: {type(last_exc).__name__}）") from last_exc
        raise last_exc

    def _chat(self, messages: list[dict], *, thinking: bool, max_tokens: int):
        kwargs = self._build_chat_kwargs(messages, thinking=thinking, max_tokens=max_tokens)

        def _call():
            client, _active_proxy = self._get_client()
            return client.chat.completions.create(**kwargs)

        return self._with_retry(_call)

    def analyze_video(
        self,
        *,
        timeline_md: str,
        sheet_paths: list[Path],
        video_title: str,
        platform: str,
        duration_str: str,
        source_url: str,
        media_info: dict,
        thinking: bool = True,
        long_threshold_chars: int = 25000,
        extra_context: str = "",
    ) -> VideoAnalysisResult:
        """分析视频时间轴与拼贴图墙，超长视频自动切换 Map-Reduce，并构建完整逐字稿折叠块。"""
        res: VideoAnalysisResult | None = None
        if len(timeline_md) <= long_threshold_chars:
            res = self._analyze_video_single(
                timeline_md=timeline_md,
                sheet_paths=sheet_paths,
                video_title=video_title,
                platform=platform,
                duration_str=duration_str,
                source_url=source_url,
                thinking=thinking,
                extra_context=extra_context,
            )

        if res is None:
            res = self._analyze_video_mapreduce(
                timeline_md=timeline_md,
                sheet_paths=sheet_paths,
                video_title=video_title,
                platform=platform,
                duration_str=duration_str,
                source_url=source_url,
                thinking=thinking,
                extra_context=extra_context,
            )

        res.timeline_quote_block = _build_local_quote_block(
            timeline_md,
            media_info,
            visual_notes=res.visual_notes,
            asr_note=res.asr_note,
        )
        return res

    def _analyze_video_single(
        self,
        *,
        timeline_md: str,
        sheet_paths: list[Path],
        video_title: str,
        platform: str,
        duration_str: str,
        source_url: str,
        thinking: bool,
        extra_context: str = "",
    ) -> VideoAnalysisResult | None:
        sys_prompt = (
            "你是专业的技术与知识类视频深度解析专家。请结合时间轴文稿和附带的 3x3 关键帧拼贴图墙，按顺序输出：\n"
            "1. 顶部一个 ```json 代码块，必须包含以下字段：\n"
            "   - `title`：6-20字中文主标题，凝练准确，不含特殊符号。\n"
            "   - `tags`：3-4个精准主题标签数组（不含 `#`）。\n"
            "   - `cover_timestamps`：按时间严格升序的 4 个高信息密度封面时间戳（格式 `HH:MM:SS` 或 `MM:SS`，不得超出总时长）。"
            "选帧优先级：PPT/架构图/对比卡片/软件操作界面 > 带核心关键词花字或情绪转折画面 > 纯口播代表性画面；"
            "若某格恰好处于镜头刚切换的首帧，时间戳建议 +1 秒，避开模糊转场、闭眼瞬间和纯黑屏。\n"
            "   - `asr_note`：一句简短说明硬字幕/语境校对情况（如「已结合画面硬字幕修正部分专业术语同音错别字」）。\n"
            "   - `visual_notes`：数组，格式 `[{\"ts\": \"00:18\", \"note\": \"该时刻关键画面/PPT/代码/操作界面/对比卡片细节\"}]`，"
            "挑选 4-12 个真正有信息增量的画面节点用于补充时间轴。\n"
            "2. 紧接输出结构化深度解析正文 Markdown（严禁 YAML Frontmatter，严禁自己写 `# 主标题`、`> [!info]` 档案卡和末尾逐字稿，由系统统一生成）：\n"
            "   - 开头先写一段 `> **全片主线**：...`（一段话完整概括视频叙事脉络与核心内容），随后写 `---` 分隔线。\n"
            "   - 按原视频讲解脉络分小节（`## 一、 ...`、`## 二、 ...`），段落保持简洁（**每段不超过 3 行**），"
            "多要点逻辑使用 `- **加粗引导词**：...` 或有序列表拆解，关键结论、命令或对比公式用反引号高亮。\n"
            "   - **深度还原铁律**：必须完整、通顺地还原原视频表达的所有核心观点、比喻/类比、具体案例、实操步骤、关键命令/代码/数据指标和因果逻辑，"
            "并将拼贴图墙中看到的架构图、PPT 要点、代码片段、操作界面细节自然融入正文；绝不能写成几百字的干瘪摘要或提纲流水账！\n"
            "   - **三项禁止红线**：① 禁止写成干瘪流水账；② 禁止在正文堆砌分辨率/帧率等工具日志；③ 禁止擅自编造原视频没有的「思考延伸」或「个人建议」。"
        )
        extra_sec = f"\n原帖附带文案（请结合视频画面与口播一并完整还原）：\n{extra_context.strip()}\n" if extra_context.strip() else ""
        user_text = (
            f"原标题：{video_title}\n平台：{platform} ｜ 时长：{duration_str} ｜ 链接：{source_url}\n"
            f"{extra_sec}\n"
            f"时间轴文稿：\n{timeline_md}"
        )
        img_parts = [_encode_image_b64(p) for p in sheet_paths[:20]]
        resp = self._chat(
            [
                {"role": "system", "content": sys_prompt},
                {"role": "user", "content": [{"type": "text", "text": user_text}, *img_parts]},
            ],
            thinking=thinking,
            max_tokens=32768,
        )
        choice = resp.choices[0]
        if choice.finish_reason == "length":
            logger.warning("单次视频解析触发 length 截断，自动切入 Map-Reduce 分段模式")
            return None
        raw = choice.message.content or ""
        meta = _extract_json_block(raw)
        body = _strip_leading_json_block(raw)
        return VideoAnalysisResult(
            title=str(meta.get("title") or video_title),
            tags=list(meta.get("tags") or ["视频解析"]),
            cover_timestamps=[str(t) for t in (meta.get("cover_timestamps") or [])],
            body_markdown=body,
            timeline_quote_block="",
            asr_note=str(meta.get("asr_note") or ""),
            visual_notes=list(meta.get("visual_notes") or []),
        )

    def _analyze_video_mapreduce(
        self,
        *,
        timeline_md: str,
        sheet_paths: list[Path],
        video_title: str,
        platform: str,
        duration_str: str,
        source_url: str,
        thinking: bool,
        extra_context: str = "",
    ) -> VideoAnalysisResult:
        sheet_map = {p.name: p for p in sheet_paths}
        chunks = _split_timeline_chunks(timeline_md, max_chars=18000)
        logger.info(f"启用超长视频 Map-Reduce 分段解析：共 {len(chunks)} 段")

        part_summaries: list[str] = []
        candidate_ts: list[str] = []
        all_visual_notes: list[dict] = []

        for idx, (chunk_text, sheet_names) in enumerate(chunks, start=1):
            imgs = [_encode_image_b64(sheet_map[n]) for n in sheet_names if n in sheet_map][:8]
            map_prompt = (
                f"这是长视频的第 {idx}/{len(chunks)} 段。请结合本段口播与关键帧拼贴墙，**完整保留**本段全部核心观点、类比、具体案例、"
                "操作步骤、命令/代码、数据指标、因果逻辑与画面关键细节（架构图/PPT/表格/软件界面），切勿压缩成几句空泛摘要。\n"
                "先输出 ```json {\"timestamps\": [\"t1\", \"t2\"], \"visual_notes\": [{\"ts\": \"MM:SS\", \"note\": \"画面细节\"}]} ```"
                "（给出本段最值得做封面的 2 个高信息密度时间戳和 2-4 个关键画面节点），再输出本段详细结构化还原内容。"
            )
            resp = self._chat(
                [
                    {"role": "system", "content": map_prompt},
                    {"role": "user", "content": [{"type": "text", "text": chunk_text}, *imgs]},
                ],
                thinking=thinking,
                max_tokens=16384,
            )
            raw = resp.choices[0].message.content or ""
            j = _extract_json_block(raw)
            candidate_ts.extend([str(t) for t in (j.get("timestamps") or [])])
            for vn in (j.get("visual_notes") or []):
                if isinstance(vn, dict):
                    all_visual_notes.append(vn)
            part_summaries.append(f"### 分段 {idx}\n{_strip_leading_json_block(raw)}")

        reduce_sys = (
            "请将以下长视频各分段详细还原内容合成为一篇结构严密、通顺连贯的知识库深度解析正文"
            "（严禁 YAML Frontmatter，严禁自己写 `# 主标题`、`> [!info]` 档案卡和末尾逐字稿）：\n"
            "1. 顶部输出 ```json {\"title\": \"6-20字中文主标题\", \"tags\": [\"标签1\", \"标签2\", \"标签3\"], "
            "\"cover_timestamps\": [\"t1\", \"t2\", \"t3\", \"t4\"], \"asr_note\": \"硬字幕与语境校对说明\"} ```"
            "（从候选时间戳中选 4 个严格升序的高信息密度封面时间戳）。\n"
            "2. 紧接输出 `> **全片主线**：...`（完整概括全片叙事脉络与核心内容）、`---` 分隔线以及按逻辑重组的 `## 一、 ...` 各小节正文。\n"
            "3. **深度还原与排版规范**：完整保留各分段中的所有观点、类比、案例、命令/代码、数据与画面细节，不丢失干货；"
            "每段不超过 3 行，多要点用 `- **加粗引导词**：...` 或有序列表拆解，关键结论用反引号高亮；"
            "严禁写成干瘪流水账、严禁堆砌分辨率/帧率等工具日志、严禁编造原视频没有的个人建议。"
        )
        extra_sec = f"\n原帖附带文案：\n{extra_context.strip()}\n" if extra_context.strip() else ""
        reduce_user = (
            f"原标题：{video_title}\n平台：{platform} ｜ 时长：{duration_str} ｜ 链接：{source_url}\n"
            f"{extra_sec}"
            f"候选封面时间戳：{candidate_ts}\n\n" + "\n\n".join(part_summaries)
        )
        resp = self._chat(
            [{"role": "system", "content": reduce_sys}, {"role": "user", "content": reduce_user}],
            thinking=thinking,
            max_tokens=32768,
        )
        raw = resp.choices[0].message.content or ""
        meta = _extract_json_block(raw)
        body = _strip_leading_json_block(raw)
        return VideoAnalysisResult(
            title=str(meta.get("title") or video_title),
            tags=list(meta.get("tags") or ["视频解析"]),
            cover_timestamps=[str(t) for t in (meta.get("cover_timestamps") or candidate_ts[:4])],
            body_markdown=body,
            timeline_quote_block="",
            asr_note=str(meta.get("asr_note") or ""),
            visual_notes=all_visual_notes,
        )

    def format_article(
        self,
        *,
        raw_title: str,
        body_with_placeholders: str,
        platform: str,
        url: str,
        thinking: bool = False,
    ) -> ArticleFormatResult:
        """整理图文正文：提炼标题与摘要，原位保留全部 {{IMG_XX}} 图片占位符。"""
        sys_prompt = (
            "你是专业的技术文章整理助手。请整理用户抓取的图文网页正文。\n"
            "硬性要求：\n"
            "1. 顶部先输出 ```json {\"title\": \"6-20字中文标题\", \"tags\": [\"标签1\", \"标签2\"], \"summary\": \"一段话概括核心内容\"} ```。\n"
            "2. 正文中出现的图片占位符（形如 `{{IMG_01}}`、`{{IMG_02}}`）**必须原封不动保留在最贴近上下文的独立行上，绝对不能删掉或改名**！\n"
            "3. 去除页面导航、广告、点赞关注按钮残留等噪声，保留完整干货内容，不要写 `# 主标题` 和 `[!info]` 档案卡。"
        )
        if len(body_with_placeholders) > 60000:
            logger.warning(f"图文正文过长 ({len(body_with_placeholders)} 字)，将截取前 60000 字送入 LLM")
        user_text = f"原标题：{raw_title}\n来源：{platform} ({url})\n\n正文内容：\n{body_with_placeholders[:60000]}"
        resp = self._chat(
            [{"role": "system", "content": sys_prompt}, {"role": "user", "content": user_text}],
            thinking=thinking,
            max_tokens=16384,
        )
        raw = resp.choices[0].message.content or ""
        meta = _extract_json_block(raw)
        body = _strip_leading_json_block(raw)
        return ArticleFormatResult(
            title=str(meta.get("title") or raw_title),
            tags=list(meta.get("tags") or ["图文收藏"]),
            summary=str(meta.get("summary") or ""),
            body_markdown=body,
        )

    def format_text_note(self, *, raw_text: str, thinking: bool = False) -> TextFormatResult:
        """为纯文字摘录提炼标题、标签并做轻度排版整理（不改变原意）。"""
        sys_prompt = (
            "请为这段文字摘录提炼标题与标签，并保持原意做清晰排版。\n"
            "先输出 ```json {\"title\": \"6-20字中文标题\", \"tags\": [\"标签1\", \"标签2\"]} ```，"
            "随后输出整理后的正文（不要写 `# 主标题` 和 `[!info]` 档案卡）。"
        )
        if len(raw_text) > 30000:
            logger.warning(f"纯文字摘录过长 ({len(raw_text)} 字)，将截取前 30000 字送入 LLM")
        resp = self._chat(
            [{"role": "system", "content": sys_prompt}, {"role": "user", "content": raw_text[:30000]}],
            thinking=thinking,
            max_tokens=4096,
        )
        raw = resp.choices[0].message.content or ""
        meta = _extract_json_block(raw)
        body = _strip_leading_json_block(raw) or raw_text.strip()
        return TextFormatResult(
            title=str(meta.get("title") or raw_text.strip()[:16]),
            tags=list(meta.get("tags") or ["文字摘录"]),
            body_markdown=body,
        )


LLMClient = DeepSeekClient
