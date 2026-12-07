"""Build a small invented four-page set for manual document workbench review."""

import sys
from pathlib import Path

from reportlab.lib import colors
from reportlab.lib.pagesizes import A5
from reportlab.pdfgen import canvas
from reportlab.platypus import Table, TableStyle


def page(pdf, title, subtitle, rows=None, note=""):
    _, height = A5
    pdf.setFont("Helvetica-Bold", 16)
    pdf.drawString(35, height - 46, title)
    pdf.setFont("Helvetica", 11)
    pdf.drawString(35, height - 67, subtitle)
    if rows is not None:
        table = Table([["Account", "Period", "Amount"], *rows], colWidths=[115, 90, 75], rowHeights=24)
        table.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#e6eeec")),
            ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#869d95")),
            ("ALIGN", (-1, 1), (-1, -1), "RIGHT"),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ]))
        _, size = table.wrapOn(pdf, 320, 300)
        table.drawOn(pdf, 35, height - 92 - size)
    if note:
        pdf.drawString(35, 85, note)
    pdf.showPage()


def make_sample(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("xb") as stream:
        pdf = canvas.Canvas(stream, pagesize=A5, invariant=1)
        pdf.setTitle("Synthetic invoice reconciliation")
        page(pdf, "Invoice A-102", "Purchase order P-110  |  1 of 2",
             [["Materials", "2026-11", "10"], ["Services", "2026-11", "20"], ["Total", "2026-11", "30"]])
        page(pdf, "Invoice A-102", "Purchase order P-110  |  2 of 2", [], "No additional accounts on this page.")
        pdf.showPage()
        page(pdf, "Invoice B-204", "Purchase order P-220  |  1 of 1",
             [["Materials", "2026-11", "30"], ["Total", "2026-11", "30"]])
        pdf.save()


if __name__ == "__main__":
    make_sample(Path(sys.argv[1]))
