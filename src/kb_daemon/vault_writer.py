"""Obsidian 知识库原子落盘与原地备注追加模块。"""
from __future__ import annotations

import os
import re
import shutil
import tempfile
import threading
from datetime import datetime
from pathlib import Path

_DIR_LOCKS: dict[str, threading.Lock] = {}
_DIR_LOCKS_GUARD = threading.Lock()
_NUM_PREFIX_RE = re.compile(r"^(\d{3})_.*\.md$")
# 白名单清洗：仅保留汉字、字母、数字、下划线和连字符，彻底杜绝全角冒号/书名号等导致 Obsidian 裂图
_UNSAFE_NAME_RE = re.compile(r"[^\u4e00-\u9fffA-Za-z0-9_-]+")

# 唯一哨兵占位符：杜绝误伤技术文章正文里字面量 `{stem}` / `{seq:03d}`
STEM_PLACEHOLDER = "__KB_NOTE_STEM__"
SEQ_PLACEHOLDER = "__KB_NOTE_SEQ__"


def _get_dir_lock(target_dir: Path) -> threading.Lock:
    key = str(target_dir.resolve())
    with _DIR_LOCKS_GUARD:
        if key not in _DIR_LOCKS:
            _DIR_LOCKS[key] = threading.Lock()
        return _DIR_LOCKS[key]


def sanitize_title_for_filename(title: str, max_len: int = 24) -> str:
    """清洗标题为安全简洁的中文文件名片段（禁空格与易裂图符号）。"""
    clean = _UNSAFE_NAME_RE.sub("_", title.strip()).strip("_")
    clean = re.sub(r"_+", "_", clean)
    if not clean:
        clean = "未命名收藏"
    return clean[:max_len].rstrip("_") or "未命名收藏"


def next_sequence_number(target_dir: Path) -> int:
    """扫描目标目录内已有 NNN_xxx.md，返回 max + 1（空目录从 1 起）。"""
    target_dir.mkdir(parents=True, exist_ok=True)
    max_num = 0
    for p in target_dir.iterdir():
        if p.is_file():
            m = _NUM_PREFIX_RE.match(p.name)
            if m:
                max_num = max(max_num, int(m.group(1)))
    return max_num + 1


def format_tags_line(tags: list[str], category_tag: str) -> str:
    """生成规范的 Obsidian 原生 #标签 行。"""
    cleaned: list[str] = []
    seen: set[str] = set()
    for raw in [category_tag, *tags]:
        t = re.sub(r"[\s#]+", "", str(raw)).strip()
        if t and t not in seen:
            seen.add(t)
            cleaned.append(f"#{t}")
    return " ".join(cleaned)


def escape_title_hashtags(raw_title: str) -> str:
    """把原标题里的 #话题 用反引号包裹，避免污染 Obsidian 标签索引。"""
    return re.sub(r"(#[^\s#`]+)", r"`\1`", raw_title.strip())


def build_tip_callout(remarks: list[str]) -> str:
    """构造 > [!tip] 我的灵感与备注 独立高亮块。"""
    lines = ["> [!tip] 我的灵感与备注"]
    for item in remarks:
        clean = item.strip().replace("\r\n", "\n").replace("\n", " ")
        if clean:
            lines.append(f"> - {clean}")
    return "\n".join(lines)


def _atomic_write_text(target: Path, content: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            suffix=".md.tmp",
            dir=str(target.parent),
            delete=False,
        ) as tf:
            tmp_path = Path(tf.name)
            tf.write(content)
        os.replace(tmp_path, target)
        tmp_path = None
    finally:
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink(missing_ok=True)


def commit_note_atomically(
    *,
    target_dir: Path,
    title_for_filename: str,
    markdown_template: str,
    staged_assets: list[tuple[Path, str]] | None = None,
) -> tuple[Path, Path | None]:
    """加目录锁分配 NNN_ 编号，先搬运图片至 ./assets/ 再原子写 .md（失败回滚图片）。

    markdown_template 中使用唯一哨兵 `STEM_PLACEHOLDER` / `SEQ_PLACEHOLDER` 替换封面与配图文件名，
    避免误伤技术文章正文中的 `{stem}` 代码字面量。
    """
    lock = _get_dir_lock(target_dir)
    with lock:
        seq = next_sequence_number(target_dir)
        safe_title = sanitize_title_for_filename(title_for_filename)
        stem = f"{seq:03d}_{safe_title}"
        note_path = target_dir / f"{stem}.md"
        while note_path.exists():
            seq += 1
            stem = f"{seq:03d}_{safe_title}"
            note_path = target_dir / f"{stem}.md"

        assets_dir = target_dir / "assets"
        copied_assets: list[Path] = []
        seq_str = f"{seq:03d}"
        try:
            if staged_assets:
                assets_dir.mkdir(parents=True, exist_ok=True)
                for src_file, dst_rel_name in staged_assets:
                    final_name = (
                        dst_rel_name.replace(STEM_PLACEHOLDER, stem)
                        .replace(SEQ_PLACEHOLDER, seq_str)
                        .replace("{stem}", stem)
                        .replace("{seq:03d}", seq_str)
                    )
                    dst_file = assets_dir / final_name
                    shutil.copy2(src_file, dst_file)
                    copied_assets.append(dst_file)

            final_md = markdown_template.replace(STEM_PLACEHOLDER, stem).replace(SEQ_PLACEHOLDER, seq_str)
            _atomic_write_text(note_path, final_md)
            return note_path, (assets_dir if copied_assets else None)
        except Exception:
            for p in copied_assets:
                p.unlink(missing_ok=True)
            raise


def append_remark_to_note(note_path: Path, remark: str, ts_label: str | None = None) -> bool:
    """原地向已存在的笔记追加 > [!tip] 我的灵感与备注。

    位置规范：
    1. 若已有 > [!tip] 我的灵感与备注 块，在该块末尾原地追加一行；
    2. 否则若存在文末折叠逐字稿块（> [!quote]-），插入在 > [!quote]- 正上方；
    3. 否则（图文/纯文字无逐字稿块），放在文档最末尾。
    """
    if not note_path.is_file():
        return False
    stamp = ts_label or datetime.now().strftime("%Y-%m-%d %H:%M")
    clean_remark = remark.strip().replace("\r\n", "\n").replace("\n", " ")
    new_line = f"> - `{stamp}` {clean_remark}"
    lock = _get_dir_lock(note_path.parent)
    with lock:
        text = note_path.read_text(encoding="utf-8")
        lines = text.splitlines()
        tip_header = "> [!tip] 我的灵感与备注"

        # 情况 1：已有 [!tip] 块，在其末尾追加一行
        for idx, line in enumerate(lines):
            if line.strip() == tip_header:
                end = idx + 1
                while end < len(lines) and lines[end].startswith(">"):
                    end += 1
                lines.insert(end, new_line)
                _atomic_write_text(note_path, "\n".join(lines) + "\n")
                return True

        # 情况 2：无 [!tip] 块，查找文末折叠逐字稿 > [!quote]- 并在其正上方插入
        quote_pos = None
        for idx, line in enumerate(lines):
            if line.strip().startswith("> [!quote]-"):
                quote_pos = idx
                break

        if quote_pos is not None:
            before = lines[:quote_pos]
            after = lines[quote_pos:]
            while before and not before[-1].strip():
                before.pop()
            merged = before + ["", tip_header, new_line, ""] + after
            _atomic_write_text(note_path, "\n".join(merged) + "\n")
            return True

        # 情况 3：无逐字稿块（图文/纯文字），直接放在文档最末尾
        while lines and not lines[-1].strip():
            lines.pop()
        merged = lines + ["", tip_header, new_line]
        _atomic_write_text(note_path, "\n".join(merged) + "\n")
        return True
