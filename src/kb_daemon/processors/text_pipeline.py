"""纯文字摘录处理流水线。"""
from __future__ import annotations

from datetime import datetime
from pathlib import Path

from kb_daemon.config import Settings
from kb_daemon.llm_deepseek import DeepSeekClient
from kb_daemon.vault_writer import (
    build_tip_callout,
    commit_note_atomically,
    format_tags_line,
)


def process_text_note(
    *,
    clean_text: str,
    remark: str | None,
    settings: Settings,
    llm: DeepSeekClient,
) -> tuple[Path, str]:
    """整理纯文字摘录并原子写入文字摘录文件夹（灵感备注统一置于文档最末尾）。"""
    fmt = llm.format_text_note(raw_text=clean_text, thinking=settings.text_thinking)
    today = datetime.now().strftime("%Y-%m-%d")
    tags_line = format_tags_line(fmt.tags, "文字摘录")

    sections = [
        f"# {fmt.title}",
        "",
        "> [!info] 摘录档案",
        f"> - **来源方式**：飞书私聊摘录 ｜ 收藏日期 `{today}`",
        f"> - **知识标签**：{tags_line}",
        "",
        "---",
        "",
        fmt.body_markdown.strip(),
    ]
    if remark:
        sections.extend(["", build_tip_callout([remark])])

    md_content = "\n".join(sections) + "\n"

    note_path, _ = commit_note_atomically(
        target_dir=settings.category_dir("text"),
        title_for_filename=fmt.title,
        markdown_template=md_content,
        staged_assets=None,
    )
    return note_path, fmt.title
