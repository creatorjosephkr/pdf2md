"""Docling AI + pdfplumber typography + pypdfium2 cropper hybrid parser adapter."""

from __future__ import annotations

import logging
from pathlib import Path
from statistics import median
from typing import Any

import pdfplumber
from pdf_convert_engine.compat import apply_torch_python312_compat

apply_torch_python312_compat()

from docling.datamodel.accelerator_options import AcceleratorDevice, AcceleratorOptions
from docling.datamodel.base_models import InputFormat
from docling.datamodel.pipeline_options import PdfPipelineOptions, RapidOcrOptions
from docling.document_converter import DocumentConverter, PdfFormatOption
from docling_core.types.doc import (
    CodeItem,
    CoordOrigin,
    DocItemLabel,
    FormulaItem,
    ListItem,
    PictureItem,
    SectionHeaderItem,
    TableItem,
    TextItem,
    TitleItem,
)

from pdf_convert_engine.ir.schema import (
    Alignment,
    BBox,
    BlockType,
    DocumentBlock,
    DocumentIR,
    FigureBlock,
    FormulaBlock,
    PageIR,
    PreflightReport,
    TableBlock,
    TableCellIR,
    TextBlock,
    TextRun,
)
from pdf_convert_engine.parsers.base import ParseOptions, ParserAdapter
from pdf_convert_engine.parsers.cropper import PDFIUM_LOCK, PageCropper
from pdf_convert_engine.parsers.fallback_adapter import _cluster_words_into_blocks
from pdf_convert_engine.parsers.postprocess import finalize_page_ir
from pdf_convert_engine.parsers.typography import (
    _is_white_or_none,
    color_to_hex,
    detect_equation_number,
    extract_styled_runs,
)

logger = logging.getLogger(__name__)

_LABEL_TO_BLOCK_TYPE: dict[DocItemLabel, BlockType] = {
    DocItemLabel.TITLE: BlockType.TITLE,
    DocItemLabel.SECTION_HEADER: BlockType.HEADING,
    DocItemLabel.TEXT: BlockType.PARAGRAPH,
    DocItemLabel.PARAGRAPH: BlockType.PARAGRAPH,
    DocItemLabel.REFERENCE: BlockType.PARAGRAPH,
    DocItemLabel.CAPTION: BlockType.CAPTION,
    DocItemLabel.LIST_ITEM: BlockType.LIST_ITEM,
    DocItemLabel.CODE: BlockType.CODE_BLOCK,
    DocItemLabel.FOOTNOTE: BlockType.FOOTNOTE,
    DocItemLabel.PAGE_HEADER: BlockType.PAGE_HEADER,
    DocItemLabel.PAGE_FOOTER: BlockType.PAGE_FOOTER,
}


def _to_ir_bbox(bbox: Any, page_height: float) -> BBox:
    if bbox.coord_origin != CoordOrigin.TOPLEFT:
        bbox = bbox.to_top_left_origin(page_height)
    return BBox(x0=float(bbox.l), y0=float(bbox.t), x1=float(bbox.r), y1=float(bbox.b))


def _detect_table_style(p_page: Any, tbox: BBox) -> str:
    """Distinguish clean academic booktabs (horizontal-only rules) from full grids."""
    vertical_interior = 0
    for line in p_page.lines or []:
        x0, x1 = float(line["x0"]), float(line["x1"])
        y0, y1 = float(line["top"]), float(line["bottom"])
        if abs(x1 - x0) <= 2.5 and abs(y1 - y0) > 12.0:
            if tbox.x0 + 6.0 < x0 < tbox.x1 - 6.0 and tbox.y0 - 4.0 <= y0 and y1 <= tbox.y1 + 4.0:
                vertical_interior += 1
    return "grid" if vertical_interior >= 1 else "booktabs"


def _compute_col_widths(
    table_cells: list[Any],
    num_cols: int,
    table_bbox: BBox,
    page_height: float,
) -> list[float]:
    col_samples: dict[int, list[float]] = {i: [] for i in range(num_cols)}
    for cell in table_cells:
        if cell.col_span == 1 and cell.bbox is not None:
            cbox = _to_ir_bbox(cell.bbox, page_height)
            if cbox.width > 4.0 and 0 <= cell.start_col_offset_idx < num_cols:
                col_samples[cell.start_col_offset_idx].append(cbox.width)

    total_w = max(40.0, table_bbox.width)
    raw_widths: list[float | None] = [
        (sum(col_samples[c]) / len(col_samples[c])) if col_samples[c] else None
        for c in range(num_cols)
    ]
    known = [w for w in raw_widths if w is not None]
    missing_count = sum(1 for w in raw_widths if w is None)

    if missing_count == 0 and sum(known) > 0:
        scale = total_w / sum(known)
        return [round(max(18.0, w * scale), 2) for w in raw_widths if w is not None]

    remaining = max(18.0 * missing_count, total_w - sum(known))
    fallback = remaining / max(1, missing_count) if missing_count else total_w / max(1, num_cols)
    widths = [w if w is not None else fallback for w in raw_widths]
    w_sum = sum(widths) or total_w
    scale = total_w / w_sum
    return [round(max(18.0, w * scale), 2) for w in widths]


def _column_container_bbox(
    item_bbox: BBox,
    page_width: float,
    margins_left: float,
    margins_right: float,
    detected_columns: int,
) -> BBox:
    content_x0 = margins_left
    content_x1 = page_width - margins_right
    mid_x = (content_x0 + content_x1) / 2.0
    if detected_columns == 2 and item_bbox.width < (content_x1 - content_x0) * 0.56:
        if item_bbox.center_x < mid_x:
            return BBox(x0=content_x0, y0=item_bbox.y0, x1=mid_x - 6.0, y1=item_bbox.y1)
        return BBox(x0=mid_x + 6.0, y0=item_bbox.y0, x1=content_x1, y1=item_bbox.y1)
    return BBox(x0=content_x0, y0=item_bbox.y0, x1=content_x1, y1=item_bbox.y1)


def _cluster_grid_edges(coords: list[float], tol: float = 2.0) -> list[float]:
    if not coords:
        return []
    sorted_c = sorted(coords)
    clusters: list[list[float]] = [[sorted_c[0]]]
    for val in sorted_c[1:]:
        if val - clusters[-1][-1] <= tol:
            clusters[-1].append(val)
        else:
            clusters.append([val])
    return [sum(cl) / len(cl) for cl in clusters]


def _nearest_edge_idx(edges: list[float], val: float) -> int:
    return min(range(len(edges)), key=lambda idx: abs(edges[idx] - val))


def _is_layout_wrapper_table(
    num_rows: int,
    num_cols: int,
    table_bbox: BBox,
    page_width: float,
    page_height: float,
    cell_metrics: list[tuple[BBox, int]] | None = None,
) -> bool:
    """Detect outer page frames, header+body containers, or card stacks misread as tables."""
    if num_cols < 2:
        return True
    page_area = max(1.0, page_width * page_height)
    if num_rows <= 2 and table_bbox.area > page_area * 0.70 and cell_metrics:
        if any(cbox.height > page_height * 0.45 and text_len > 300 for cbox, text_len in cell_metrics):
            return True
    return False


def _is_text_heavy_misclassified_picture(
    p_page: Any,
    bbox: BBox,
    label: Any,
) -> bool:
    """Detect large native-text card/layout regions misclassified as a PictureItem."""
    if label == DocItemLabel.CHART:
        return False
    pw = max(1.0, float(p_page.width))
    ph = max(1.0, float(p_page.height))
    if bbox.area <= pw * ph * 0.30 or bbox.width <= pw * 0.65 or bbox.height <= ph * 0.45:
        return False

    words = [
        w for w in (p_page.extract_words(keep_blank_chars=False, use_text_flow=False) or [])
        if bbox.x0 - 2.0 <= (float(w["x0"]) + float(w["x1"])) / 2.0 <= bbox.x1 + 2.0
        and bbox.y0 - 2.0 <= (float(w["top"]) + float(w["bottom"])) / 2.0 <= bbox.y1 + 2.0
    ]
    non_ws_chars = sum(len(str(w.get("text", "")).strip()) for w in words)
    if non_ws_chars < 120:
        return False

    heights = [max(4.0, float(w["bottom"]) - float(w["top"])) for w in words]
    y_tol = max(3.0, (median(heights) if heights else 10.0) * 0.55)
    cy_vals = sorted((float(w["top"]) + float(w["bottom"])) / 2.0 for w in words)
    line_count = 1
    anchor = cy_vals[0]
    for cy in cy_vals[1:]:
        if cy - anchor > y_tol:
            line_count += 1
            anchor = cy
    return line_count >= 6


def _extract_region_text_blocks(
    p_page: Any,
    page_no: int,
    region_bbox: BBox,
    pw: float,
    ph: float,
    margins: Any,
    detected_columns: int,
    masked_bboxes: list[BBox],
    start_txt_idx: int,
) -> list[TextBlock]:
    """Recover clean TextBlocks from a misclassified picture/wrapper region."""
    all_words = p_page.extract_words(keep_blank_chars=False, use_text_flow=False) or []
    region_words = []
    for w in all_words:
        wbox = BBox(
            x0=float(w["x0"]),
            y0=float(w["top"]),
            x1=float(w["x1"]),
            y1=float(w["bottom"]),
        )
        if not (
            region_bbox.x0 - 2.0 <= wbox.center_x <= region_bbox.x1 + 2.0
            and region_bbox.y0 - 2.0 <= wbox.center_y <= region_bbox.y1 + 2.0
        ):
            continue
        if any(wbox.intersection_ratio(mb) > 0.45 for mb in masked_bboxes):
            continue
        region_words.append(w)

    if not region_words:
        return []

    text_boxes = _cluster_words_into_blocks(region_words, pw, ph)
    body_sizes = [float(c.get("size", 10.0) or 10.0) for c in (p_page.chars or [])]
    med_font = median(body_sizes) if body_sizes else 10.0

    out: list[TextBlock] = []
    idx = start_txt_idx
    for tbox in text_boxes:
        col_box = _column_container_bbox(tbox, pw, margins.left, margins.right, detected_columns)
        runs, align = extract_styled_runs(p_page, tbox, container_bbox=col_box)
        plain = "".join(r.text for r in runs).strip()
        if not plain:
            continue
        avg_size = median([r.font_size_pt for r in runs]) if runs else med_font
        all_bold = all(r.bold for r in runs if r.text.strip())

        btype = BlockType.PARAGRAPH
        h_level = None
        if page_no == 1 and tbox.y0 < ph * 0.12 and avg_size >= med_font * 1.35:
            btype = BlockType.TITLE
        elif (avg_size >= med_font * 1.12 or all_bold) and len(plain) < 120:
            btype = BlockType.HEADING
            h_level = 1 if avg_size >= med_font * 1.25 else 2

        out.append(
            TextBlock(
                id=f"p{page_no}_txt_{idx}",
                page_no=page_no,
                bbox=tbox,
                block_type=btype,
                runs=runs,
                plain_text=plain,
                alignment=align,
                heading_level=h_level,
                keep_with_next=(btype in (BlockType.TITLE, BlockType.HEADING)),
                source="hybrid",
            )
        )
        idx += 1
    return out


def _is_small_icon_bbox(bbox: BBox) -> bool:
    if max(bbox.width, bbox.height) > 64.0 or min(bbox.width, bbox.height) < 12.0:
        return False
    ratio = bbox.width / max(1.0, bbox.height)
    return 0.60 <= ratio <= 1.65


def _bbox_non_ws_chars(chars: list[dict], bbox: BBox, tol: float = 1.0) -> list[dict]:
    return [
        ch for ch in chars
        if str(ch.get("text", "")).strip()
        and bbox.x0 - tol <= (float(ch["x0"]) + float(ch["x1"])) / 2.0 <= bbox.x1 + tol
        and bbox.y0 - tol <= (float(ch["top"]) + float(ch["bottom"])) / 2.0 <= bbox.y1 + tol
    ]


def _cluster_bboxes_by_proximity(boxes: list[BBox], gap_pt: float = 2.5) -> list[BBox]:
    """Merge nearby/overlapping small vector primitive bboxes via union-find."""
    if not boxes:
        return []
    n = len(boxes)
    parent = list(range(n))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    for i in range(n):
        bi = boxes[i]
        for j in range(i + 1, n):
            if bi.intersects(boxes[j], tol=gap_pt):
                union(i, j)

    groups: dict[int, list[BBox]] = {}
    for i, b in enumerate(boxes):
        groups.setdefault(find(i), []).append(b)

    merged: list[BBox] = []
    for grp in groups.values():
        merged.append(
            BBox(
                x0=min(b.x0 for b in grp),
                y0=min(b.y0 for b in grp),
                x1=max(b.x1 for b in grp),
                y1=max(b.y1 for b in grp),
            )
        )
    return merged


def _recover_missed_icons_and_images(
    p_page: Any,
    cropper: PageCropper,
    page_no: int,
    assets_dir: Path,
    existing_masked: list[BBox],
    crop_dpi: int,
    start_fig_idx: int,
) -> list[FigureBlock]:
    """Recover embedded raster images and vector icon tiles missed by Docling Layout."""
    pw = float(p_page.width)
    ph = float(p_page.height)
    page_area = max(1.0, pw * ph)
    chars = list(p_page.chars or [])

    taken_bboxes: list[BBox] = list(existing_masked)
    candidates: list[tuple[BBox, str]] = []  # (bbox, alt_text)

    def _overlaps_taken(box: BBox) -> bool:
        return any(
            box.intersection_ratio(tb) > 0.35 or tb.intersection_ratio(box) > 0.35
            for tb in taken_bboxes
        )

    # 1. Embedded raster images missed by Docling (e.g., PNG/JPG icons inside cards)
    for im in p_page.images or []:
        ibox = BBox(
            x0=float(im["x0"]),
            y0=float(im["top"]),
            x1=float(im["x1"]),
            y1=float(im["bottom"]),
        )
        if ibox.width < 12.0 or ibox.height < 12.0 or ibox.area > page_area * 0.85:
            continue
        if _overlaps_taken(ibox):
            continue
        alt = "Icon" if _is_small_icon_bbox(ibox) else "Figure"
        candidates.append((ibox, alt))
        taken_bboxes.append(ibox)

    # 2. Vector icon tiles (rounded-square / square icon backgrounds + inner paths/glyphs)
    primitives: list[tuple[BBox, bool, bool, str | None, str]] = []
    for obj in (p_page.curves or []):
        bb = BBox(x0=float(obj["x0"]), y0=float(obj["top"]), x1=float(obj["x1"]), y1=float(obj["bottom"]))
        fill_hex = color_to_hex(obj.get("non_stroking_color")) if obj.get("fill") else None
        has_fill = not _is_white_or_none(fill_hex)
        has_stroke = bool(obj.get("stroke")) and float(obj.get("linewidth", 0) or 0) > 0
        primitives.append((bb, has_fill, has_stroke, fill_hex, "curve"))
    for obj in (p_page.rects or []):
        bb = BBox(x0=float(obj["x0"]), y0=float(obj["top"]), x1=float(obj["x1"]), y1=float(obj["bottom"]))
        fill_hex = color_to_hex(obj.get("non_stroking_color")) if obj.get("fill") else None
        has_fill = not _is_white_or_none(fill_hex)
        has_stroke = bool(obj.get("stroke")) and float(obj.get("linewidth", 0) or 0) > 0
        primitives.append((bb, has_fill, has_stroke, fill_hex, "rect"))
    for obj in (p_page.lines or []):
        bb = BBox(x0=float(obj["x0"]), y0=float(obj["top"]), x1=float(obj["x1"]), y1=float(obj["bottom"]))
        stroke_hex = color_to_hex(obj.get("stroking_color"))
        has_stroke = stroke_hex is not None and float(obj.get("linewidth", 0) or 0) > 0
        primitives.append((bb, False, has_stroke, stroke_hex, "line"))

    tile_candidates: list[tuple[BBox, str | None, int, bool]] = []
    small_non_text_boxes: list[tuple[BBox, str]] = []

    for bb, has_fill, has_stroke, fill_hex, kind in primitives:
        if bb.area <= 0.5 and kind != "line":
            continue
        if bb.width > 96.0 or bb.height > 96.0:
            continue
        if _overlaps_taken(bb):
            continue

        inside_chars = _bbox_non_ws_chars(chars, bb)
        ratio = bb.width / max(1.0, bb.height)

        # Pattern A: square/rounded-square icon tile (e.g., 20..88pt)
        if kind in ("curve", "rect") and (has_fill or has_stroke):
            if 18.0 <= bb.width <= 88.0 and 18.0 <= bb.height <= 88.0 and 0.55 <= ratio <= 1.85:
                has_inner_prim = any(
                    obb is not bb
                    and obb.area < bb.area * 0.85
                    and (bb.contains(obb, tol=1.5) or obb.intersection_ratio(bb) > 0.65)
                    for obb, *_ in primitives
                )
                if len(inside_chars) == 0 and has_inner_prim:
                    tile_candidates.append((bb, fill_hex, 0, True))
                elif (
                    has_fill
                    and 1 <= len(inside_chars) <= 3
                    and 22.0 <= bb.width <= 64.0
                    and 22.0 <= bb.height <= 64.0
                    and 0.80 <= ratio <= 1.25
                ):
                    tile_candidates.append((bb, fill_hex, len(inside_chars), False))

        # Collect small bare primitives without overlapping text for Pattern B
        if len(inside_chars) == 0 and bb.width <= 64.0 and bb.height <= 64.0 and (has_fill or has_stroke):
            # Ignore isolated hairline edges/rules unless accompanied by other shapes
            small_non_text_boxes.append((bb, kind))

    # Count pure-vector icon tile fills/sizes so short-glyph tiles (e.g. "가가") must match siblings
    pure_tiles = [(b, f) for b, f, clen, _ in tile_candidates if clen == 0]
    for bb, fill_hex, char_len, is_pure in tile_candidates:
        if _overlaps_taken(bb):
            continue
        if is_pure:
            candidates.append((bb, "Icon"))
            taken_bboxes.append(bb)
        elif pure_tiles:
            matches_sibling = any(
                abs(bb.width - pb.width) <= 8.0
                and abs(bb.height - pb.height) <= 8.0
                and (fill_hex is not None and fill_hex == pf)
                for pb, pf in pure_tiles
            )
            if matches_sibling:
                candidates.append((bb, "Icon"))
                taken_bboxes.append(bb)

    # Pattern B: tight clusters of >= 2 bare vector primitives (SVG icons without background tile)
    unclaimed = [
        (b, k) for b, k in small_non_text_boxes
        if not _overlaps_taken(b)
    ]
    if unclaimed:
        clusters = _cluster_bboxes_by_proximity([b for b, _ in unclaimed], gap_pt=2.5)
        for cbox in clusters:
            if not (14.0 <= cbox.width <= 80.0 and 14.0 <= cbox.height <= 80.0):
                continue
            ratio = cbox.width / max(1.0, cbox.height)
            if not (0.45 <= ratio <= 2.2):
                continue
            if _overlaps_taken(cbox):
                continue
            if _bbox_non_ws_chars(chars, cbox):
                continue
            members = [k for b, k in unclaimed if b.intersection_ratio(cbox) > 0.65]
            if len(members) < 2:
                continue
            # Avoid hollow 4-line boxes with no curves/fills
            if all(m == "line" for m in members) and len(members) <= 4:
                continue
            candidates.append((cbox, "Icon"))
            taken_bboxes.append(cbox)

    if not candidates:
        return []

    candidates.sort(key=lambda pair: (pair[0].y0, pair[0].x0))
    recovered: list[FigureBlock] = []
    fig_idx = start_fig_idx
    for box, alt in candidates:
        eff_dpi = min(crop_dpi, 144) if alt == "Icon" else crop_dpi
        img_out = assets_dir / f"p{page_no}_fig_{fig_idx}.png"
        w_pt, h_pt = cropper.crop_bbox(
            page_no, box, img_out, dpi=eff_dpi, pad_pt=1.0
        )
        recovered.append(
            FigureBlock(
                id=f"p{page_no}_fig_{fig_idx}",
                page_no=page_no,
                bbox=box,
                image_path=str(img_out),
                image_width_pt=w_pt,
                image_height_pt=h_pt,
                alt_text=alt,
                source="hybrid",
            )
        )
        fig_idx += 1
    return recovered


def _recover_missed_vector_tables(
    p_page: Any,
    page_no: int,
    existing_table_bboxes: list[BBox],
    existing_non_table_masked: list[BBox],
    start_tbl_idx: int,
) -> list[TableBlock]:
    """Recover explicit vector-bordered tables missed by Docling Layout (e.g. behind watermarks)."""
    try:
        found_tables = (
            p_page.find_tables(
                table_settings={
                    "vertical_strategy": "lines",
                    "horizontal_strategy": "lines",
                    "snap_tolerance": 4.0,
                    "join_tolerance": 4.0,
                    "edge_min_length": 6.0,
                }
            )
            or p_page.find_tables()
            or []
        )
    except Exception:
        return []

    recovered: list[TableBlock] = []
    tbl_idx = start_tbl_idx

    for vt in found_tables:
        tx0, ty0, tx1, ty1 = vt.bbox
        tbox = BBox(x0=float(tx0), y0=float(ty0), x1=float(tx1), y1=float(ty1))
        if tbox.width < 40.0 or tbox.height < 20.0:
            continue

        # Skip if Docling already detected this table or if it's mostly inside a figure/formula
        if any(
            tbox.intersection_ratio(tb) > 0.35 or tb.intersection_ratio(tbox) > 0.35
            for tb in existing_table_bboxes
        ):
            continue
        if any(tbox.intersection_ratio(mb) > 0.65 for mb in existing_non_table_masked):
            continue

        rows = getattr(vt, "rows", None) or []
        if not rows:
            continue

        try:
            extracted = vt.extract() or []
        except Exception:
            continue

        # Collect unique cell bboxes and their extracted text
        unique_cells: dict[tuple[float, float, float, float], str] = {}
        x_coords: list[float] = []
        y_coords: list[float] = []
        for r_i, row_obj in enumerate(rows):
            for c_i, c_bbox in enumerate(row_obj.cells):
                if c_bbox is None:
                    continue
                key = (
                    round(float(c_bbox[0]), 2),
                    round(float(c_bbox[1]), 2),
                    round(float(c_bbox[2]), 2),
                    round(float(c_bbox[3]), 2),
                )
                if key not in unique_cells:
                    raw_val = ""
                    if r_i < len(extracted) and c_i < len(extracted[r_i]) and extracted[r_i][c_i]:
                        raw_val = str(extracted[r_i][c_i])
                    unique_cells[key] = " ".join(ln.strip() for ln in raw_val.splitlines() if ln.strip())
                    x_coords.extend((key[0], key[2]))
                    y_coords.extend((key[1], key[3]))

        col_edges = _cluster_grid_edges(x_coords, tol=2.0)
        row_edges = _cluster_grid_edges(y_coords, tol=2.0)
        num_cols = max(0, len(col_edges) - 1)
        num_rows = max(0, len(row_edges) - 1)
        if num_rows < 1 or num_cols < 2:
            continue

        cell_metrics = [
            (BBox(x0=k[0], y0=k[1], x1=k[2], y1=k[3]), len(txt))
            for k, txt in unique_cells.items()
        ]
        if _is_layout_wrapper_table(
            num_rows=num_rows,
            num_cols=num_cols,
            table_bbox=tbox,
            page_width=float(p_page.width),
            page_height=float(p_page.height),
            cell_metrics=cell_metrics,
        ):
            continue

        non_empty_count = sum(1 for txt in unique_cells.values() if txt)
        if non_empty_count < 2:
            continue

        col_samples: dict[int, list[float]] = {c: [] for c in range(num_cols)}
        cells: list[TableCellIR] = []
        for key, c_text in unique_cells.items():
            c_start = _nearest_edge_idx(col_edges, key[0])
            c_end = _nearest_edge_idx(col_edges, key[2])
            r_start = _nearest_edge_idx(row_edges, key[1])
            r_end = _nearest_edge_idx(row_edges, key[3])
            c_span = max(1, c_end - c_start)
            r_span = max(1, r_end - r_start)
            if c_start >= num_cols or r_start >= num_rows:
                continue

            cbox = BBox(x0=key[0], y0=key[1], x1=key[2], y1=key[3])
            if c_span == 1 and cbox.width > 4.0:
                col_samples[c_start].append(cbox.width)

            runs, align = extract_styled_runs(p_page, cbox, fallback_text=c_text)
            if not runs and c_text:
                runs = [TextRun(text=c_text, font_size_pt=9.0, bold=(r_start == 0))]
            cells.append(
                TableCellIR(
                    row=r_start,
                    col=c_start,
                    row_span=r_span,
                    col_span=c_span,
                    text=c_text,
                    runs=runs,
                    is_header=(r_start == 0),
                    alignment=align,
                )
            )

        if not cells:
            continue
        cells.sort(key=lambda c: (c.row, c.col))

        # Compute column widths cleanly from 1-col samples
        known_cols = {c: (sum(w) / len(w)) for c, w in col_samples.items() if w}
        total_w = max(40.0, tbox.width)
        missing_cols = num_cols - len(known_cols)
        if missing_cols == 0 and sum(known_cols.values()) > 0:
            scale = total_w / sum(known_cols.values())
            col_widths = [round(max(18.0, known_cols[c] * scale), 2) for c in range(num_cols)]
        else:
            rem = max(18.0 * missing_cols, total_w - sum(known_cols.values()))
            fb = rem / max(1, missing_cols) if missing_cols else total_w / max(1, num_cols)
            raw_w = [known_cols.get(c, fb) for c in range(num_cols)]
            scale = total_w / (sum(raw_w) or total_w)
            col_widths = [round(max(18.0, w * scale), 2) for w in raw_w]

        recovered.append(
            TableBlock(
                id=f"p{page_no}_tbl_{tbl_idx}",
                page_no=page_no,
                bbox=tbox,
                num_rows=num_rows,
                num_cols=num_cols,
                col_widths_pt=col_widths,
                cells=cells,
                style_hint=_detect_table_style(p_page, tbox),
                source="hybrid",
            )
        )
        existing_table_bboxes.append(tbox)
        tbl_idx += 1

    return recovered


class DoclingAdapter(ParserAdapter):
    """Primary AI layout/table/formula parser using IBM Docling (MIT)."""

    name = "docling"

    def _build_converter(self, use_ocr: bool, enable_formula_enrichment: bool) -> DocumentConverter:
        pipeline_options = PdfPipelineOptions(
            do_ocr=use_ocr,
            do_table_structure=True,
            do_formula_enrichment=enable_formula_enrichment,
            generate_page_images=False,
            generate_picture_images=False,
            accelerator_options=AcceleratorOptions(device=AcceleratorDevice.AUTO),
        )
        if use_ocr:
            pipeline_options.ocr_options = RapidOcrOptions()

        return DocumentConverter(
            format_options={
                InputFormat.PDF: PdfFormatOption(pipeline_options=pipeline_options),
            }
        )

    def parse(
        self,
        pdf_path: Path,
        preflight: PreflightReport,
        options: ParseOptions,
    ) -> DocumentIR:
        assets_dir = options.assets_dir or (pdf_path.parent / f".{pdf_path.stem}_assets")
        assets_dir.mkdir(parents=True, exist_ok=True)

        use_ocr = bool(options.force_ocr or preflight.recommended_ocr)
        converter = self._build_converter(
            use_ocr=use_ocr,
            enable_formula_enrichment=options.enable_formula_enrichment,
        )

        convert_kwargs: dict[str, Any] = {}
        if options.page_range is not None:
            convert_kwargs["page_range"] = options.page_range

        with PDFIUM_LOCK:
            result = converter.convert(pdf_path, **convert_kwargs)
        dl_doc = result.document

        # Group Docling items by page number with canonical TOPLEFT bboxes
        items_by_page: dict[int, list[tuple[Any, BBox]]] = {}
        for item, _level in dl_doc.iterate_items():
            provs = getattr(item, "prov", None)
            if not provs:
                continue
            prov = provs[0]
            page_no = int(prov.page_no)
            page_meta = dl_doc.pages.get(page_no)
            page_height = float(page_meta.size.height) if page_meta is not None else (
                preflight.page_sizes_pt[page_no - 1][1]
                if 1 <= page_no <= len(preflight.page_sizes_pt)
                else 792.0
            )
            ir_bbox = _to_ir_bbox(prov.bbox, page_height)
            items_by_page.setdefault(page_no, []).append((item, ir_bbox))

        pages: list[PageIR] = []
        margins = preflight.estimated_margins_pt

        with pdfplumber.open(pdf_path) as pdf, PageCropper(pdf_path) as cropper:
            total = len(pdf.pages)
            start_page = options.page_range[0] if options.page_range else 1
            end_page = min(total, options.page_range[1]) if options.page_range else total

            for page_no in range(start_page, end_page + 1):
                p_page = pdf.pages[page_no - 1]
                pw = float(p_page.width)
                ph = float(p_page.height)
                page_items = items_by_page.get(page_no, [])

                # Mask-First pass: identify Figures, Tables, and Formulas so inner text never leaks
                masked_bboxes: list[BBox] = []
                excluded_callout_bboxes: list[BBox] = []
                docling_table_bboxes: list[BBox] = []
                non_table_masked_bboxes: list[BBox] = []
                unwrapped_item_ids: set[int] = set()
                unwrapped_regions: list[BBox] = []
                docling_table_count = 0
                docling_fig_count = 0
                for item, bbox in page_items:
                    label = getattr(item, "label", None)
                    if isinstance(item, PictureItem) or label in (DocItemLabel.PICTURE, DocItemLabel.CHART):
                        if (
                            not use_ocr
                            and page_no not in preflight.broken_cmap_pages
                            and _is_text_heavy_misclassified_picture(p_page, bbox, label)
                        ):
                            unwrapped_item_ids.add(id(item))
                            unwrapped_regions.append(bbox)
                            continue
                        masked_bboxes.append(bbox)
                        excluded_callout_bboxes.append(bbox)
                        non_table_masked_bboxes.append(bbox)
                        docling_fig_count += 1
                    elif isinstance(item, TableItem) or label == DocItemLabel.TABLE:
                        tdata = getattr(item, "data", None)
                        if tdata is not None and not use_ocr:
                            t_rows = max(1, int(tdata.num_rows))
                            t_cols = max(1, int(tdata.num_cols))
                            c_metrics = [
                                (_to_ir_bbox(c.bbox, ph), len((c.text or "").strip()))
                                for c in tdata.table_cells
                                if c.bbox is not None
                            ]
                            if _is_layout_wrapper_table(t_rows, t_cols, bbox, pw, ph, c_metrics):
                                unwrapped_item_ids.add(id(item))
                                unwrapped_regions.append(bbox)
                                continue
                        masked_bboxes.append(bbox)
                        excluded_callout_bboxes.append(bbox)
                        docling_table_bboxes.append(bbox)
                        docling_table_count += 1
                    elif isinstance(item, FormulaItem) or label == DocItemLabel.FORMULA:
                        masked_bboxes.append(bbox)
                        non_table_masked_bboxes.append(bbox)

                blocks: list[DocumentBlock] = []
                # Recover explicit vector-bordered tables missed by Docling Layout (e.g. behind watermarks)
                if not use_ocr and len(p_page.chars or []) >= 10:
                    recovered_tables = _recover_missed_vector_tables(
                        p_page=p_page,
                        page_no=page_no,
                        existing_table_bboxes=docling_table_bboxes,
                        existing_non_table_masked=non_table_masked_bboxes,
                        start_tbl_idx=docling_table_count,
                    )
                    for rt in recovered_tables:
                        blocks.append(rt)
                        masked_bboxes.append(rt.bbox)
                        excluded_callout_bboxes.append(rt.bbox)

                # Recover embedded raster images and vector icon tiles missed by Docling Layout
                if not use_ocr:
                    recovered_figs = _recover_missed_icons_and_images(
                        p_page=p_page,
                        cropper=cropper,
                        page_no=page_no,
                        assets_dir=assets_dir,
                        existing_masked=masked_bboxes,
                        crop_dpi=options.crop_dpi,
                        start_fig_idx=docling_fig_count,
                    )
                    for rf in recovered_figs:
                        blocks.append(rf)
                        masked_bboxes.append(rf.bbox)
                        excluded_callout_bboxes.append(rf.bbox)

                fig_idx = 0
                tbl_idx = 0
                eq_idx = 0
                txt_idx = 0

                for item, ir_bbox in page_items:
                    if id(item) in unwrapped_item_ids:
                        continue
                    label = getattr(item, "label", None)

                    if isinstance(item, PictureItem) or label in (DocItemLabel.PICTURE, DocItemLabel.CHART):
                        is_icon = _is_small_icon_bbox(ir_bbox)
                        eff_dpi = min(options.crop_dpi, 144) if is_icon else options.crop_dpi
                        pad_pt = 1.0 if is_icon else 2.0
                        img_out = assets_dir / f"p{page_no}_fig_{fig_idx}.png"
                        w_pt, h_pt = cropper.crop_bbox(
                            page_no, ir_bbox, img_out, dpi=eff_dpi, pad_pt=pad_pt
                        )
                        blocks.append(
                            FigureBlock(
                                id=f"p{page_no}_fig_{fig_idx}",
                                page_no=page_no,
                                bbox=ir_bbox,
                                image_path=str(img_out),
                                image_width_pt=w_pt,
                                image_height_pt=h_pt,
                                alt_text="Icon" if is_icon else None,
                                source="hybrid",
                            )
                        )
                        fig_idx += 1
                        continue

                    if isinstance(item, TableItem) or label == DocItemLabel.TABLE:
                        tdata = item.data
                        num_rows = max(1, int(tdata.num_rows))
                        num_cols = max(1, int(tdata.num_cols))
                        col_widths = _compute_col_widths(
                            list(tdata.table_cells), num_cols, ir_bbox, ph
                        )
                        has_explicit_headers = any(bool(c.column_header) for c in tdata.table_cells)
                        cells: list[TableCellIR] = []
                        for c in tdata.table_cells:
                            c_text = (c.text or "").strip()
                            runs: list[TextRun] = []
                            align = Alignment.LEFT
                            if c.bbox is not None and not use_ocr:
                                cbox = _to_ir_bbox(c.bbox, ph)
                                runs, align = extract_styled_runs(
                                    p_page, cbox, fallback_text=c_text
                                )
                            if not runs and c_text:
                                runs = [TextRun(text=c_text, font_size_pt=9.0, bold=bool(c.column_header))]
                            is_hdr = bool(c.column_header) or (not has_explicit_headers and c.start_row_offset_idx == 0)
                            cells.append(
                                TableCellIR(
                                    row=int(c.start_row_offset_idx),
                                    col=int(c.start_col_offset_idx),
                                    row_span=max(1, int(c.row_span)),
                                    col_span=max(1, int(c.col_span)),
                                    text=c_text,
                                    runs=runs,
                                    is_header=is_hdr,
                                    alignment=align,
                                )
                            )
                        blocks.append(
                            TableBlock(
                                id=f"p{page_no}_tbl_{tbl_idx}",
                                page_no=page_no,
                                bbox=ir_bbox,
                                num_rows=num_rows,
                                num_cols=num_cols,
                                col_widths_pt=col_widths,
                                cells=cells,
                                style_hint=_detect_table_style(p_page, ir_bbox),
                                source="ocr" if use_ocr else "hybrid",
                            )
                        )
                        tbl_idx += 1
                        continue

                    if isinstance(item, FormulaItem) or label == DocItemLabel.FORMULA:
                        col_box = _column_container_bbox(
                            ir_bbox, pw, margins.left, margins.right, preflight.detected_columns
                        )
                        eq_num, crop_box = detect_equation_number(p_page, ir_bbox, col_box.x1)
                        img_out = assets_dir / f"p{page_no}_eq_{eq_idx}.png"
                        w_pt, h_pt = cropper.crop_bbox(
                            page_no,
                            crop_box,
                            img_out,
                            dpi=options.formula_crop_dpi,
                            pad_pt=1.5,
                            trim_whitespace=True,
                        )
                        raw_txt = str(getattr(item, "orig", None) or getattr(item, "text", "") or "").strip()
                        latex_txt = str(getattr(item, "text", "") or "").strip() or None
                        blocks.append(
                            FormulaBlock(
                                id=f"p{page_no}_eq_{eq_idx}",
                                page_no=page_no,
                                bbox=ir_bbox,
                                latex=latex_txt,
                                raw_text=raw_txt,
                                equation_number=eq_num,
                                is_display=True,
                                image_path=str(img_out),
                                image_width_pt=w_pt,
                                image_height_pt=h_pt,
                                source="hybrid",
                            )
                        )
                        eq_idx += 1
                        continue

                    # Skip text items that overlap masked figure/table/formula boxes (vector figure label guard)
                    if any(ir_bbox.intersection_ratio(mb) > 0.55 for mb in masked_bboxes):
                        continue

                    if isinstance(item, (TextItem, TitleItem, SectionHeaderItem, ListItem, CodeItem)) or hasattr(item, "text"):
                        raw_text = str(getattr(item, "text", "") or "").strip()
                        if not raw_text:
                            continue

                        if isinstance(item, TitleItem) or label == DocItemLabel.TITLE:
                            btype = BlockType.TITLE
                        elif isinstance(item, SectionHeaderItem) or label == DocItemLabel.SECTION_HEADER:
                            btype = BlockType.HEADING
                        elif isinstance(item, ListItem) or label == DocItemLabel.LIST_ITEM:
                            btype = BlockType.LIST_ITEM
                        elif isinstance(item, CodeItem) or label == DocItemLabel.CODE:
                            btype = BlockType.CODE_BLOCK
                        else:
                            btype = _LABEL_TO_BLOCK_TYPE.get(label, BlockType.PARAGRAPH) if label else BlockType.PARAGRAPH

                        col_box = _column_container_bbox(
                            ir_bbox, pw, margins.left, margins.right, preflight.detected_columns
                        )
                        preserve_lb = btype == BlockType.CODE_BLOCK
                        if use_ocr or page_no in preflight.broken_cmap_pages:
                            runs = [TextRun(text=raw_text, font_size_pt=10.0, is_code=(btype == BlockType.CODE_BLOCK))]
                            align = Alignment.CENTER if btype == BlockType.TITLE else Alignment.LEFT
                        else:
                            runs, align = extract_styled_runs(
                                p_page,
                                ir_bbox,
                                fallback_text=raw_text,
                                container_bbox=col_box,
                                preserve_line_breaks=preserve_lb,
                            )
                        if not runs:
                            runs = [TextRun(text=raw_text, font_size_pt=10.0)]

                        plain = "".join(r.text for r in runs).strip() or raw_text
                        h_level = None
                        if btype == BlockType.HEADING:
                            h_level = int(getattr(item, "level", 1) or 1)
                        marker = str(getattr(item, "marker", "") or "").strip() or None if btype == BlockType.LIST_ITEM else None

                        blocks.append(
                            TextBlock(
                                id=f"p{page_no}_txt_{txt_idx}",
                                page_no=page_no,
                                bbox=ir_bbox,
                                block_type=btype,
                                runs=runs,
                                plain_text=plain,
                                alignment=align,
                                heading_level=h_level,
                                list_marker=marker,
                                keep_with_next=(btype in (BlockType.TITLE, BlockType.HEADING)),
                                source="ocr" if use_ocr else "hybrid",
                            )
                        )
                        txt_idx += 1

                # Recover native text blocks inside any unwrapped misclassified Picture/wrapper Table regions
                if unwrapped_regions and not use_ocr:
                    emitted_text_blocks = [b for b in blocks if isinstance(b, TextBlock)]
                    for region in unwrapped_regions:
                        covered_chars = sum(
                            len(tb.plain_text.replace(" ", ""))
                            for tb in emitted_text_blocks
                            if tb.bbox.intersection_ratio(region) > 0.50
                        )
                        native_chars = sum(
                            1
                            for ch in (p_page.chars or [])
                            if str(ch.get("text", "")).strip()
                            and region.x0 - 2.0 <= (float(ch["x0"]) + float(ch["x1"])) / 2.0 <= region.x1 + 2.0
                            and region.y0 - 2.0 <= (float(ch["top"]) + float(ch["bottom"])) / 2.0 <= region.y1 + 2.0
                        )
                        if native_chars > 0 and covered_chars < native_chars * 0.30:
                            recovered_txt = _extract_region_text_blocks(
                                p_page=p_page,
                                page_no=page_no,
                                region_bbox=region,
                                pw=pw,
                                ph=ph,
                                margins=margins,
                                detected_columns=preflight.detected_columns,
                                masked_bboxes=masked_bboxes,
                                start_txt_idx=txt_idx,
                            )
                            blocks.extend(recovered_txt)
                            emitted_text_blocks.extend(recovered_txt)
                            txt_idx += len(recovered_txt)

                pages.append(
                    finalize_page_ir(
                        page_no=page_no,
                        width_pt=pw,
                        height_pt=ph,
                        margins=margins,
                        blocks=blocks,
                        plumber_page=p_page,
                        excluded_callout_bboxes=excluded_callout_bboxes,
                        is_scanned=(preflight.scanned_pages > 0 and len(p_page.chars or []) < 25),
                        has_broken_unicode=(page_no in preflight.broken_cmap_pages),
                    )
                )

        return DocumentIR(
            source_path=str(pdf_path.resolve()),
            parser_name=self.name,
            preflight=preflight,
            pages=pages,
            assets_dir=str(assets_dir),
        )
