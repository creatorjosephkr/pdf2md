"""Tests for recovering vector-bordered tables missed by Docling Layout."""

from __future__ import annotations

from pathlib import Path

import pdfplumber
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.platypus import SimpleDocTemplate, Table, TableStyle
from reportlab.pdfgen import canvas

from pdf_convert_engine.compiler import MarkdownCompiler, MarkdownOptions
from pdf_convert_engine.ir.schema import BBox
from pdf_convert_engine.parsers import DoclingAdapter, FallbackHeuristicAdapter, ParseOptions
from pdf_convert_engine.parsers.docling_adapter import _recover_missed_vector_tables
from pdf_convert_engine.preflight import analyze_pdf


def _build_merged_form_table_pdf(dest: Path) -> None:
    doc = SimpleDocTemplate(str(dest), pagesize=A4)
    data = [
        ["Course Name", "Generative AI Video Editing", "", ""],
        ["Duration", "30 days", "Months", "2 months"],
        ["Fee", "561,600 KRW", "Rate", "6,240 KRW"],
    ]
    tbl = Table(data, colWidths=[110, 120, 110, 120])
    tbl.setStyle(
        TableStyle(
            [
                ("GRID", (0, 0), (-1, -1), 0.8, colors.black),
                ("BACKGROUND", (0, 0), (0, -1), colors.HexColor("#dbeafe")),
                ("BACKGROUND", (2, 1), (2, -1), colors.HexColor("#dbeafe")),
                ("SPAN", (1, 0), (3, 0)),
            ]
        )
    )
    doc.build([tbl])


def test_recover_missed_vector_table_with_col_span(tmp_path: Path) -> None:
    pdf_path = tmp_path / "form_table.pdf"
    _build_merged_form_table_pdf(pdf_path)

    with pdfplumber.open(pdf_path) as pdf:
        p_page = pdf.pages[0]
        recovered = _recover_missed_vector_tables(
            p_page=p_page,
            page_no=1,
            existing_table_bboxes=[],
            existing_non_table_masked=[],
            start_tbl_idx=0,
        )

    assert len(recovered) == 1
    tbl = recovered[0]
    assert tbl.num_rows == 3
    assert tbl.num_cols == 4
    span_cells = [c for c in tbl.cells if c.row == 0 and c.col == 1]
    assert len(span_cells) == 1
    assert span_cells[0].col_span == 3
    assert "Generative AI Video Editing" in span_cells[0].text


def test_recover_skips_already_detected_docling_table(tmp_path: Path) -> None:
    pdf_path = tmp_path / "form_table_existing.pdf"
    _build_merged_form_table_pdf(pdf_path)

    with pdfplumber.open(pdf_path) as pdf:
        p_page = pdf.pages[0]
        found = p_page.find_tables()
        assert len(found) == 1
        x0, y0, x1, y1 = found[0].bbox
        existing = [BBox(x0=float(x0), y0=float(y0), x1=float(x1), y1=float(y1))]

        recovered = _recover_missed_vector_tables(
            p_page=p_page,
            page_no=1,
            existing_table_bboxes=existing,
            existing_non_table_masked=[],
            start_tbl_idx=1,
        )

    assert recovered == []


def _build_card_list_pdf(
    dest: Path,
    with_outer_border: bool = True,
    with_header_divider: bool = True,
    with_rect_cards: bool = False,
) -> None:
    w, h = 595.0, 1120.0
    c = canvas.Canvas(str(dest), pagesize=(w, h))

    if with_outer_border:
        c.setStrokeColor(colors.HexColor("#e2e8f0"))
        c.setFillColor(colors.white)
        c.rect(10, 10, w - 20, h - 20, stroke=1, fill=1)

    top_y = h - 55
    c.setFillColor(colors.HexColor("#f3efff"))
    c.setStrokeColor(colors.HexColor("#e2dcf5"))
    c.roundRect(24, top_y - 4, 34, 34, 8, stroke=1, fill=1)
    c.setStrokeColor(colors.HexColor("#7c5ce6"))
    c.line(32, top_y + 4, 50, top_y + 22)
    c.line(32, top_y + 22, 50, top_y + 4)

    c.setFillColor(colors.HexColor("#1e293b"))
    c.setFont("Helvetica-Bold", 16)
    c.drawString(68, top_y + 14, "Tools Guide")
    c.setFillColor(colors.HexColor("#64748b"))
    c.setFont("Helvetica", 9.5)
    c.drawString(68, top_y, "Names and usage of all tools provided by the Dami editor.")

    if with_header_divider:
        c.setStrokeColor(colors.HexColor("#e2e8f0"))
        c.line(10, top_y - 14, w - 10, top_y - 14)

    items = [
        ("Select", "Basic", "Select objects such as shapes, text, stamps, and images on the canvas to move."),
        ("Pan", "Basic", "Grab and drag the zoomed canvas as if moving it with your hand in any mode."),
        ("Crop", "Canvas", "Keep only the needed region of the background or selected image layer cleanly."),
        ("Expand", "Canvas", "Add margins around top, bottom, left, and right of the original image frame."),
        ("Rectangle", "Shape", "Draw a rectangle highlighting a specific area on screen with border controls."),
        ("Circle", "Shape", "Draw circles and ellipses to mark targets. Hold Shift while dragging to lock."),
        ("Line", "Shape", "Draw straight lines connecting two points with solid or dashed stroke style."),
        ("Polyline", "Shape", "Connect multiple vertices to draw bent paths and release to complete shape."),
        ("Arrow", "Shape", "Draw straight arrows pointing at specific UI elements or sequence steps."),
        ("Curved Arrow", "Shape", "Draw smoothly curved arrows with anchor points and bezier control handles."),
        ("Text", "Annotation", "Add explanatory captions and labels with fonts, sizes, weights, and shadows."),
        ("Stamp", "Annotation", "Place numbered circle or square badges and guide stamps with one click."),
        ("Icon", "Annotation", "Place custom SVG or PNG icons on the canvas with resize and tint support."),
        ("Mosaic", "Privacy", "Hide sensitive regions with pixel mosaic or blur effects and strength tuning."),
    ]

    cur_y = top_y - 32
    card_h = 62
    gap = 10
    for name, cat, desc in items:
        y0 = cur_y - card_h
        c.setFillColor(colors.white)
        c.setStrokeColor(colors.HexColor("#e5e7eb"))
        c.setLineWidth(0.8)
        if with_rect_cards:
            c.rect(24, y0, w - 48, card_h, stroke=1, fill=1)
        else:
            c.roundRect(24, y0, w - 48, card_h, 8, stroke=1, fill=1)

        c.setFillColor(colors.HexColor("#f1eefb"))
        c.setStrokeColor(colors.HexColor("#e2dcf5"))
        c.roundRect(36, y0 + 13, 36, 36, 8, stroke=1, fill=1)
        c.setFillColor(colors.HexColor("#7c5ce6"))
        c.circle(54, y0 + 31, 7, stroke=0, fill=1)

        c.setFillColor(colors.HexColor("#111827"))
        c.setFont("Helvetica-Bold", 11)
        c.drawString(84, y0 + 38, name)
        tw = c.stringWidth(name, "Helvetica-Bold", 11)
        bx = 84 + tw + 8
        bw = c.stringWidth(cat, "Helvetica-Bold", 7.5) + 12
        c.setFillColor(colors.HexColor("#e5e7eb"))
        c.roundRect(bx, y0 + 35, bw, 14, 3, stroke=0, fill=1)
        c.setFillColor(colors.HexColor("#4b5563"))
        c.setFont("Helvetica-Bold", 7.5)
        c.drawString(bx + 6, y0 + 39, cat)

        c.setFillColor(colors.HexColor("#6b7280"))
        c.setFont("Helvetica", 9.0)
        c.drawString(84, y0 + 20, desc)
        cur_y -= card_h + gap

    c.save()


def test_recover_skips_single_col_outer_frame_with_header_divider(tmp_path: Path) -> None:
    pdf_path = tmp_path / "cards_framed.pdf"
    _build_card_list_pdf(pdf_path, with_outer_border=True, with_header_divider=True)

    with pdfplumber.open(pdf_path) as pdf:
        p_page = pdf.pages[0]
        recovered = _recover_missed_vector_tables(
            p_page=p_page,
            page_no=1,
            existing_table_bboxes=[],
            existing_non_table_masked=[],
            start_tbl_idx=0,
        )

    assert recovered == []


def test_fallback_adapter_preserves_framed_card_list(tmp_path: Path) -> None:
    pdf_path = tmp_path / "cards_framed_fb.pdf"
    _build_card_list_pdf(pdf_path, with_outer_border=True, with_header_divider=True)

    preflight = analyze_pdf(pdf_path)
    ir = FallbackHeuristicAdapter().parse(
        pdf_path, preflight, ParseOptions(assets_dir=tmp_path / "assets_fb")
    )
    res = MarkdownCompiler().compile(ir, options=MarkdownOptions(include_frontmatter=False))
    assert res.tables == 0
    assert "Tools Guide" in res.markdown_text
    assert "Select" in res.markdown_text
    assert "Mosaic" in res.markdown_text


def test_docling_adapter_preserves_framed_and_unframed_card_lists(tmp_path: Path) -> None:
    from pdf_convert_engine.compiler import MarkdownToRtfCompiler

    adapter = DoclingAdapter()
    compiler = MarkdownCompiler()
    rtf_compiler = MarkdownToRtfCompiler()

    for label, outer, div in [("framed", True, True), ("plain", False, False)]:
        pdf_path = tmp_path / f"cards_{label}.pdf"
        assets_dir = tmp_path / f"assets_{label}"
        _build_card_list_pdf(pdf_path, with_outer_border=outer, with_header_divider=div)
        preflight = analyze_pdf(pdf_path)
        ir = adapter.parse(pdf_path, preflight, ParseOptions(assets_dir=assets_dir))
        res = compiler.compile(ir, options=MarkdownOptions(include_frontmatter=False))

        assert res.tables == 1, f"{label}: expected 1 icon-description table, got {res.tables}\n{res.markdown_text[:600]}"
        assert res.markdown_text.count("![Icon](") == (15 if outer else 14), (
            f"{label}: expected icon cells\n{res.markdown_text[:800]}"
        )
        assert "| --- | --- |" in res.markdown_text
        assert "Select" in res.markdown_text, f"{label}: missing card text"
        assert "Mosaic" in res.markdown_text, f"{label}: missing last card text"
        if outer:
            # Title header row must remain separated above the item table
            assert res.figures == 1, f"{label}: expected header icon separated above table, got {res.figures}"
            assert "Tools Guide" in res.markdown_text
            table_start = res.markdown_text.index("| ![Icon](")
            assert res.markdown_text.index("Tools Guide") < table_start
            assert "Names and usage of all tools" in res.markdown_text[:table_start]
            assert "<br/>" in res.markdown_text[table_start:], f"{label}: expected title/desc line break inside cell"
        assert "<table>" not in res.markdown_text

        rtf_res = rtf_compiler.compile(
            res.markdown_text,
            asset_resolver=lambda name, d=assets_dir: d / name if (d / name).exists() else None,
        )
        assert rtf_res.tables == 1
        assert rtf_res.embedded_images == 15
