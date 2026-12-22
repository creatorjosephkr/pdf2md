"""Post-pass helper shared by parser adapters to group callout boxes and plan layout bands."""

from __future__ import annotations

from statistics import median
from typing import Any

from pdf_convert_engine.ir.schema import (
    Alignment,
    BBox,
    BlockType,
    CalloutBoxBlock,
    DocumentBlock,
    FigureBlock,
    MarginBox,
    PageIR,
    TableBlock,
    TableCellIR,
    TextBlock,
    TextRun,
)
from pdf_convert_engine.parsers.column_planner import plan_page_bands
from pdf_convert_engine.parsers.typography import detect_callout_rects


def _group_callout_blocks(
    page_no: int,
    blocks: list[DocumentBlock],
    plumber_page: Any,
    excluded_bboxes: list[BBox],
) -> list[DocumentBlock]:
    """Wrap TextBlocks falling inside colored/bordered callout rectangles into CalloutBoxBlock."""
    rects = detect_callout_rects(plumber_page, excluded_bboxes=excluded_bboxes)
    if not rects:
        return blocks

    consumed_ids: set[str] = set()
    callout_blocks: list[CalloutBoxBlock] = []

    for r_idx, rect_info in enumerate(rects):
        rbox: BBox = rect_info["bbox"]
        inner: list[TextBlock] = []
        for blk in blocks:
            if blk.id in consumed_ids:
                continue
            if isinstance(blk, TextBlock) and blk.block_type not in (
                BlockType.PAGE_HEADER,
                BlockType.PAGE_FOOTER,
            ):
                if rbox.contains(blk.bbox, tol=5.0) or blk.bbox.intersection_ratio(rbox) > 0.75:
                    inner.append(blk)

        if inner:
            inner.sort(key=lambda b: (b.bbox.y0, b.bbox.x0))
            for ib in inner:
                consumed_ids.add(ib.id)
            title = inner[0].plain_text if inner[0].block_type == BlockType.HEADING else None
            callout_blocks.append(
                CalloutBoxBlock(
                    id=f"p{page_no}_callout_{r_idx}",
                    page_no=page_no,
                    bbox=rbox,
                    title=title,
                    blocks=inner,
                    fill_hex=rect_info["fill_hex"],
                    border_hex=rect_info["border_hex"],
                    border_width_pt=rect_info["border_width_pt"],
                    accent_left_only=rect_info["accent_left_only"],
                    source=inner[0].source,
                )
            )

    remaining = [b for b in blocks if b.id not in consumed_ids]
    remaining.extend(callout_blocks)
    return remaining


def _is_small_icon_figure(blk: DocumentBlock) -> bool:
    if not isinstance(blk, FigureBlock):
        return False
    if blk.alt_text == "Icon":
        return True
    w, h = blk.bbox.width, blk.bbox.height
    if max(w, h) > 64.0 or min(w, h) < 12.0:
        return False
    ratio = w / max(1.0, h)
    return 0.60 <= ratio <= 1.65


def _merge_text_blocks_for_cell(items: list[TextBlock]) -> tuple[str, list[TextRun]]:
    items_sorted = sorted(items, key=lambda b: (b.bbox.y0, b.bbox.x0))
    runs: list[TextRun] = []
    plain_parts: list[str] = []

    for idx, tb in enumerate(items_sorted):
        part_plain = tb.plain_text.strip()
        if not part_plain:
            continue
        if plain_parts:
            runs.append(TextRun(text="\n", font_size_pt=10.0))
        plain_parts.append(part_plain)

        is_heading_like = tb.block_type in (BlockType.TITLE, BlockType.HEADING)
        if tb.runs:
            for r in tb.runs:
                if not r.text:
                    continue
                if is_heading_like and not r.bold:
                    runs.append(r.model_copy(update={"bold": True}))
                else:
                    runs.append(r)
        else:
            runs.append(TextRun(text=part_plain, font_size_pt=10.0, bold=is_heading_like))

    return "\n".join(plain_parts), runs


def _row_max_font_size(tlist: list[TextBlock]) -> float:
    sizes = [r.font_size_pt for tb in tlist for r in tb.runs if r.text.strip()]
    return max(sizes) if sizes else 10.0


def _is_header_row_before_items(
    grp: list[tuple[FigureBlock, list[TextBlock]]],
) -> bool:
    """Detect whether the first icon-text row is a document title/header above item cards."""
    if len(grp) < 3:
        return False

    first_ic, first_texts = grp[0]
    rest = grp[1:]

    if any(tb.block_type == BlockType.TITLE for tb in first_texts):
        return True

    first_max_fs = _row_max_font_size(first_texts)
    rest_max_fs = median(_row_max_font_size(tlist) for _, tlist in rest)
    if rest_max_fs > 0 and first_max_fs >= rest_max_fs * 1.22:
        return True

    rest_x0_med = median(ic.bbox.x0 for ic, _ in rest)
    if rest_x0_med - first_ic.bbox.x0 >= 6.0:
        return True

    if len(rest) >= 2:
        first_bot = max([first_ic.bbox.y1] + [t.bbox.y1 for t in first_texts])
        second_top = min([rest[0][0].bbox.y0] + [t.bbox.y0 for t in rest[0][1]])
        first_gap = second_top - first_bot
        rest_gaps = [
            min([nxt[0].bbox.y0] + [t.bbox.y0 for t in nxt[1]])
            - max([prv[0].bbox.y1] + [t.bbox.y1 for t in prv[1]])
            for prv, nxt in zip(rest, rest[1:])
        ]
        rest_gap_med = median(rest_gaps) if rest_gaps else 0.0
        if rest_gap_med > 2.0 and first_gap >= rest_gap_med * 1.5 and first_gap >= 12.0:
            return True

    return False


def _group_icon_text_table_blocks(
    page_no: int,
    blocks: list[DocumentBlock],
) -> list[DocumentBlock]:
    """Group vertically stacked icon-left + text-right rows into a 2-column TableBlock."""
    icon_blocks = [b for b in blocks if _is_small_icon_figure(b)]
    if len(icon_blocks) < 2:
        return blocks

    # Find dominant left-aligned icon column
    x0_med = median(b.bbox.x0 for b in icon_blocks)
    col_icons = sorted(
        [b for b in icon_blocks if abs(b.bbox.x0 - x0_med) <= 24.0],
        key=lambda b: (b.bbox.y0, b.bbox.x0),
    )
    if len(col_icons) < 2:
        return blocks

    # Keep only vertically distinct icons (ignore horizontally adjacent icons)
    distinct_icons: list[FigureBlock] = []
    for ic in col_icons:
        if distinct_icons and ic.bbox.y0 < distinct_icons[-1].bbox.y1 - 4.0:
            continue
        distinct_icons.append(ic)  # type: ignore[arg-type]
    if len(distinct_icons) < 2:
        return blocks

    pairable_text_types = (
        BlockType.TITLE,
        BlockType.HEADING,
        BlockType.PARAGRAPH,
        BlockType.LIST_ITEM,
    )
    text_blocks = [
        b for b in blocks
        if isinstance(b, TextBlock) and b.block_type in pairable_text_types
    ]

    # Pair each icon with right-side TextBlocks in its vertical row band
    raw_rows: list[tuple[FigureBlock, list[TextBlock]]] = []
    for i, ic in enumerate(distinct_icons):
        if i == 0:
            row_top = ic.bbox.y0 - 20.0
        else:
            row_top = (distinct_icons[i - 1].bbox.center_y + ic.bbox.center_y) / 2.0

        if i == len(distinct_icons) - 1:
            row_bot = ic.bbox.y1 + 48.0
        else:
            row_bot = (ic.bbox.center_y + distinct_icons[i + 1].bbox.center_y) / 2.0

        gap_limit = max(72.0, ic.bbox.width * 2.2)
        matched: list[TextBlock] = []
        for tb in text_blocks:
            if tb.bbox.x0 < ic.bbox.x1 - 4.0:
                continue
            if tb.bbox.x0 - ic.bbox.x1 > gap_limit:
                continue
            if not (row_top <= tb.bbox.center_y < row_bot):
                continue
            if i == len(distinct_icons) - 1 and tb.bbox.y0 > ic.bbox.y1 + 20.0:
                continue
            matched.append(tb)

        if matched:
            raw_rows.append((ic, matched))

    if len(raw_rows) < 2:
        return blocks

    # Split runs when a wide/left-side non-icon block sits between consecutive rows
    groups: list[list[tuple[FigureBlock, list[TextBlock]]]] = [[raw_rows[0]]]
    used_ids: set[str] = {raw_rows[0][0].id} | {t.id for t in raw_rows[0][1]}
    for prev_row, cur_row in zip(raw_rows, raw_rows[1:]):
        prev_y = max([prev_row[0].bbox.y1] + [t.bbox.y1 for t in prev_row[1]])
        cur_y = min([cur_row[0].bbox.y0] + [t.bbox.y0 for t in cur_row[1]])
        has_interrupt = any(
            b.id not in used_ids
            and not isinstance(b, FigureBlock)
            and prev_y - 2.0 <= b.bbox.center_y <= cur_y + 2.0
            and b.bbox.x0 < min(prev_row[0].bbox.x0, cur_row[0].bbox.x0) + 10.0
            and not (isinstance(b, TextBlock) and b.block_type in (BlockType.PAGE_HEADER, BlockType.PAGE_FOOTER))
            for b in blocks
        )
        if has_interrupt:
            groups.append([cur_row])
        else:
            groups[-1].append(cur_row)
        used_ids.add(cur_row[0].id)
        for t in cur_row[1]:
            used_ids.add(t.id)

    consumed_ids: set[str] = set()
    new_tables: list[TableBlock] = []
    tbl_counter = sum(1 for b in blocks if isinstance(b, TableBlock))

    for grp in groups:
        if len(grp) < 2:
            continue
        # Keep document title/header row outside the card table
        if _is_header_row_before_items(grp):
            _hdr_ic, hdr_texts = grp[0]
            hdr_texts_sorted = sorted(hdr_texts, key=lambda b: (b.bbox.y0, b.bbox.x0))
            if hdr_texts_sorted and hdr_texts_sorted[0].block_type == BlockType.PARAGRAPH:
                lead = hdr_texts_sorted[0]
                if _row_max_font_size([lead]) >= 1.22 * median(
                    _row_max_font_size(tl) for _, tl in grp[1:]
                ):
                    lead.block_type = BlockType.TITLE
            grp = grp[1:]
        if len(grp) < 2:
            continue
        cells: list[TableCellIR] = []
        all_boxes: list[BBox] = []
        for r_idx, (ic, tlist) in enumerate(grp):
            consumed_ids.add(ic.id)
            all_boxes.append(ic.bbox)
            for t in tlist:
                consumed_ids.add(t.id)
                all_boxes.append(t.bbox)

            plain_cell, runs_cell = _merge_text_blocks_for_cell(tlist)
            cells.append(
                TableCellIR(
                    row=r_idx,
                    col=0,
                    text="",
                    image_path=ic.image_path,
                    image_alt=ic.alt_text or "Icon",
                    is_header=(r_idx == 0),
                    alignment=Alignment.CENTER,
                )
            )
            cells.append(
                TableCellIR(
                    row=r_idx,
                    col=1,
                    text=plain_cell,
                    runs=runs_cell,
                    is_header=(r_idx == 0),
                    alignment=Alignment.LEFT,
                )
            )

        tbox = BBox(
            x0=min(b.x0 for b in all_boxes),
            y0=min(b.y0 for b in all_boxes),
            x1=max(b.x1 for b in all_boxes),
            y1=max(b.y1 for b in all_boxes),
        )
        icon_col_w = round(max(36.0, max(ic.bbox.width for ic, _ in grp) + 16.0), 2)
        text_col_w = round(max(80.0, tbox.width - icon_col_w), 2)
        new_tables.append(
            TableBlock(
                id=f"p{page_no}_tbl_{tbl_counter}",
                page_no=page_no,
                bbox=tbox,
                num_rows=len(grp),
                num_cols=2,
                col_widths_pt=[icon_col_w, text_col_w],
                cells=cells,
                style_hint="grid",
                source="hybrid",
            )
        )
        tbl_counter += 1

    if not new_tables:
        return blocks
    remaining = [b for b in blocks if b.id not in consumed_ids]
    remaining.extend(new_tables)
    return remaining


def finalize_page_ir(
    page_no: int,
    width_pt: float,
    height_pt: float,
    margins: MarginBox,
    blocks: list[DocumentBlock],
    plumber_page: Any,
    excluded_callout_bboxes: list[BBox],
    is_scanned: bool = False,
    has_broken_unicode: bool = False,
    force_single_column: bool = False,
) -> PageIR:
    """Group callouts, icon-text card tables, separate marginalia, and plan layout bands."""
    grouped = _group_callout_blocks(page_no, blocks, plumber_page, excluded_callout_bboxes)
    grouped = _group_icon_text_table_blocks(page_no, grouped)
    bands, headers, footers, footnotes = plan_page_bands(
        grouped,
        page_width=width_pt,
        margins=margins,
        force_single_column=force_single_column,
    )
    return PageIR(
        page_no=page_no,
        width_pt=round(width_pt, 2),
        height_pt=round(height_pt, 2),
        margins=margins,
        is_scanned=is_scanned,
        has_broken_unicode=has_broken_unicode,
        bands=bands,
        headers=headers,
        footers=footers,
        footnotes=footnotes,
    )
