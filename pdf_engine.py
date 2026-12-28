"""Shared PDF utilities for GEOVISOR PERÚ reports.

All report endpoints use the same response validation, safe filenames,
cache policy and branded page furniture.
"""
from __future__ import annotations

import io
import re
from fastapi.responses import StreamingResponse
from reportlab.lib.pagesizes import A4
from reportlab.lib import colors


def make_page_chrome(section: str, footer: str = "GEOVISOR PERÚ · Laboratorio de análisis espacial"):
    """Return a consistent A4 header/footer callback with page numbering."""
    section = str(section or "INFORME TÉCNICO")[:100]
    footer = str(footer or "GEOVISOR PERÚ")[:120]

    def draw(canvas, document):
        canvas.saveState()
        width, height = A4
        canvas.setFillColor(colors.HexColor("#123B35"))
        canvas.rect(0, height - 34, width, 34, fill=1, stroke=0)
        canvas.setFillColor(colors.white)
        canvas.setFont("Helvetica-Bold", 9)
        canvas.drawString(38, height - 15, "GEOVISOR PERÚ")
        canvas.setFont("Helvetica", 7)
        canvas.drawRightString(width - 38, height - 15, section)
        canvas.setStrokeColor(colors.HexColor("#D5E0DD"))
        canvas.setLineWidth(0.6)
        canvas.line(38, 34, width - 38, 34)
        canvas.setFillColor(colors.HexColor("#64748B"))
        canvas.setFont("Helvetica", 7)
        canvas.drawString(38, 22, footer)
        canvas.drawRightString(width - 38, 22, f"Página {document.page}")
        canvas.restoreState()

    return draw


def pdf_response(buffer: io.BytesIO, filename: str):
    """Validate generated PDF bytes and return a safe, no-cache attachment."""
    if not isinstance(buffer, io.BytesIO):
        raise TypeError("El generador PDF no devolvió un búfer válido.")
    payload = buffer.getvalue()
    if len(payload) < 512 or not payload.startswith(b"%PDF-"):
        raise RuntimeError("El documento generado no contiene una estructura PDF válida.")
    safe_name = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(filename or "informe.pdf")).strip("._")
    if not safe_name.lower().endswith(".pdf"):
        safe_name += ".pdf"
    return StreamingResponse(
        io.BytesIO(payload),
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="{safe_name}"',
            "Content-Length": str(len(payload)),
            "Cache-Control": "no-store, max-age=0",
            "Pragma": "no-cache",
            "X-Content-Type-Options": "nosniff",
            "X-PDF-Generator": "GEOVISOR-PERU",
        },
    )
