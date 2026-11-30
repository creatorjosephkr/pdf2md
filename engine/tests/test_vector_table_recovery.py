"""Tests for recovering vector-bordered tables missed by Docling Layout."""

from __future__ import annotations

from pathlib import Path

import pdfplumber
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.platypus import SimpleDocTemplate, Table, TableStyle

from pdf_convert_engine.ir.schema import BBox
from pdf_convert_engine.parsers.docling_adapter import _recover_missed_vector_tables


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
