"""结构化切片。

首期策略保持可解释、可测试：
1. 先按章节标题分组，尽量不把同一条款拆到不同组；
2. 组内按目标长度切窗，优先在句末标点处断开；
3. 相邻切片保留配置数量的重叠字符，避免答案正好落在切口；
4. 记录页码、章节、字符偏移与序号，供引用定位与排障使用。

不引入语义切片或 Parent-Child，避免首期范围失控。
"""

import hashlib
from dataclasses import dataclass

from app.knowledge.parsing import ParsedBlock, ParsedDocument


@dataclass
class ChunkDraft:
    """尚未写入数据库的切片草稿。"""

    chunk_index: int
    content: str
    content_hash: str
    section_title: str | None
    page_number: int | None
    start_offset: int
    end_offset: int


def _hash(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def _iter_windows(text: str, size: int, overlap: int):
    """按长度切窗并尽量对齐句末标点。"""

    if size <= 0:
        raise ValueError("chunk_size 必须大于 0。")
    overlap = max(0, min(overlap, size - 1))
    length = len(text)
    position = 0
    while position < length:
        end = min(position + size, length)
        if end < length:
            # 只在窗口后半段寻找断点，防止窗口过短导致切片数量爆炸。
            search_from = position + max(size // 2, 1)
            cut = -1
            for marker in "。！？；!?;\n":
                index = text.rfind(marker, search_from, end)
                cut = max(cut, index)
            if cut >= position:
                end = cut + 1
        yield position, end
        if end >= length:
            return
        position = max(end - overlap, position + 1)


def _group_sections(blocks: list[ParsedBlock]) -> list[list[ParsedBlock]]:
    """把连续的、章节标题相同的文本块归为一组。"""

    groups: list[list[ParsedBlock]] = []
    current: list[ParsedBlock] = []
    current_title: str | None = None
    for block in blocks:
        if current and block.section_title != current_title:
            groups.append(current)
            current = []
        current_title = block.section_title
        current.append(block)
    if current:
        groups.append(current)
    return groups


def chunk_document(
    parsed: ParsedDocument, *, chunk_size: int, chunk_overlap: int
) -> list[ChunkDraft]:
    """把解析结果切成带来源信息的切片。"""

    if not parsed.blocks:
        return []

    drafts: list[ChunkDraft] = []
    index = 0
    for group in _group_sections(parsed.blocks):
        if not group:
            continue
        # 组内文本是规范化全文的连续片段，偏移可以直接映射回原文。
        section_start = group[0].start_offset
        section_end = group[-1].end_offset
        section_text = parsed.full_text[section_start:section_end]
        if not section_text.strip():
            continue

        for window_start, window_end in _iter_windows(
            section_text, chunk_size, chunk_overlap
        ):
            raw = section_text[window_start:window_end]
            content = raw.strip()
            if not content:
                continue
            # strip 会改变边界，重新计算真实偏移。
            leading = len(raw) - len(raw.lstrip())
            trailing = len(raw) - len(raw.rstrip())
            start_offset = section_start + window_start + leading
            end_offset = section_start + window_end - trailing
            if end_offset <= start_offset:
                continue

            # 页码取切片起点所在的文本块。
            page_number = group[0].page_number
            for block in group:
                if block.start_offset <= start_offset < block.end_offset:
                    page_number = block.page_number
                    break

            # 相邻窗口重叠时可能产生完全相同的文本，直接跳过。
            if drafts and drafts[-1].content == content:
                continue

            drafts.append(
                ChunkDraft(
                    chunk_index=index,
                    content=content,
                    content_hash=_hash(content),
                    section_title=group[0].section_title,
                    page_number=page_number,
                    start_offset=start_offset,
                    end_offset=end_offset,
                )
            )
            index += 1

    return drafts
