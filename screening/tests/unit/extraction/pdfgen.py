"""Build small PDFs in memory for tests, without PyMuPDF (AGPL).

Text pages use the standard Helvetica fonts. Coordinates are top-down like a screen: (x, y) is
the start of the text baseline measured from the top-left corner."""

from __future__ import annotations

import io

import pypdfium2 as pdfium
from PIL import Image
from pypdf import PdfWriter


def _esc(text: str) -> str:
    return text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def text_pdf(
    items: list[tuple[float, float, str, float, bool]],
    *,
    pages: int = 1,
    width: float = 612,
    height: float = 792,
) -> bytes:
    """items: (x, y, text, font size, bold). The same items are drawn on every page."""
    content = "\n".join(
        f"BT /{'F2' if bold else 'F1'} {size} Tf {x} {height - y} Td ({_esc(text)}) Tj ET"
        for x, y, text, size, bold in items
    ).encode("latin-1")
    objs: list[bytes] = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"",  # pages, filled below
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold /Encoding /WinAnsiEncoding >>",
        b"<< /Length %d >>\nstream\n" % len(content) + content + b"\nendstream",
    ]
    kids = []
    for _ in range(pages):
        objs.append(
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 %d %d] "
            b"/Resources << /Font << /F1 3 0 R /F2 4 0 R >> >> /Contents 5 0 R >>"
            % (int(width), int(height))
        )
        kids.append(f"{len(objs)} 0 R")
    objs[1] = f"<< /Type /Pages /Kids [{' '.join(kids)}] /Count {pages} >>".encode()
    out = io.BytesIO()
    out.write(b"%PDF-1.4\n")
    offsets = []
    for i, body in enumerate(objs, start=1):
        offsets.append(out.tell())
        out.write(b"%d 0 obj\n" % i + body + b"\nendobj\n")
    xref = out.tell()
    out.write(b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1))
    for off in offsets:
        out.write(b"%010d 00000 n \n" % off)
    out.write(
        b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, xref)
    )
    return out.getvalue()


def image_pdf(width: int = 200, height: int = 120, box=(72, 72, 272, 192)) -> bytes:
    """One page with one grey image and no text layer (like a scan)."""
    pdf = pdfium.PdfDocument.new()
    page = pdf.new_page(612, 792)
    img = pdfium.PdfImage.new(pdf)
    img.set_bitmap(pdfium.PdfBitmap.from_pil(Image.new("RGB", (width, height), (180, 180, 180))))
    x0, y0, x1, y1 = box
    img.set_matrix(pdfium.PdfMatrix().scale(x1 - x0, y1 - y0).translate(x0, 792 - y1))
    page.insert_obj(img)
    page.gen_content()
    buf = io.BytesIO()
    pdf.save(buf)
    pdf.close()
    return buf.getvalue()


def encrypt(data: bytes, user_password: str = "user-secret") -> bytes:
    writer = PdfWriter(clone_from=io.BytesIO(data))
    writer.encrypt(user_password=user_password, owner_password="owner-secret", algorithm="AES-256")
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()
