import io
import unittest

from reportlab.pdfgen import canvas

from pdf_engine import make_page_chrome, pdf_response


class PDFEngineTests(unittest.TestCase):
    def make_valid_pdf(self):
        buffer = io.BytesIO()
        pdf = canvas.Canvas(buffer)
        pdf.setTitle("GEOVISOR PERÚ · Prueba")
        pdf.drawString(72, 720, "Prueba de integridad del motor PDF")
        pdf.save()
        buffer.seek(0)
        return buffer

    def test_pdf_response_validates_and_sets_download_headers(self):
        response = pdf_response(self.make_valid_pdf(), "../informe prueba")
        self.assertEqual(response.media_type, "application/pdf")
        self.assertEqual(response.headers["content-disposition"], 'attachment; filename="informe_prueba.pdf"')
        self.assertEqual(response.headers["x-pdf-generator"], "GEOVISOR-PERU")
        self.assertEqual(response.headers["cache-control"], "no-store, max-age=0")

    def test_pdf_response_rejects_invalid_bytes(self):
        with self.assertRaises(RuntimeError):
            pdf_response(io.BytesIO(b"not a pdf"), "invalid.pdf")

    def test_page_chrome_returns_callback(self):
        callback = make_page_chrome("INFORME TÉCNICO", "GEOVISOR PERÚ")
        self.assertTrue(callable(callback))


if __name__ == "__main__":
    unittest.main()
