"""Render the screen preview and A4 PDF with print-only invoice margins."""

from reportlab.pdfgen.canvas import Canvas
from reportlab.lib.units import mm
from reportlab.lib.colors import HexColor
from reportlab.pdfbase import pdfmetrics as pm
from reportlab.pdfbase.ttfonts import TTFont
from num2words import num2words
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from io import BytesIO
import re, threading, pypdfium2
from .guard import money

ROOT = Path(__file__).resolve().parent
lock = threading.Lock()
for name, file in [
    ("R", "DMSans_400Regular"),
    ("B", "DMSans_700Bold"),
    ("S", "PlayfairDisplay_400Regular"),
    ("M", "DMMono_400Regular"),
]:
    pm.registerFont(TTFont(name, str(ROOT / "assets/fonts" / (file + ".ttf"))))


def amounts(n):
    units, cents = divmod(int(Decimal(str(n)) * 100), 100)
    a = num2words(units) + (" rupee" if units == 1 else " rupees")
    if cents:
        a += " and " + num2words(cents) + (" cent" if cents == 1 else " cents")
    return a.capitalize() + " only"


def clean(kind, data, strict=True):
    try:
        inv = kind == "invoice"

        def field(key):
            return " ".join(str(data.get(key) or "").split())

        parsed = {
            k: field(k)
            for k in (
                ["clientName", "passportNo", "destination", "note", "invoiceNo"]
                if inv
                else ["fullName", "fullAddress", "nicNo", "salaryMonth"]
            )
        }
        if strict and not parsed["clientName" if inv else "fullName"]:
            raise ValueError("Enter a name.")
        if (
            inv
            and strict
            and not re.fullmatch("[A-Za-z0-9-]{1,30}", parsed["invoiceNo"])
        ):
            raise ValueError(
                "Enter an invoice number using letters, numbers or hyphens (up to 30)."
            )
        parsed["date"] = datetime.strptime(field("date"), "%Y-%m-%d").date().isoformat()
        if not inv:
            datetime.strptime(parsed["salaryMonth"], "%Y-%m")
        rows = data.get("items")
        limit = 4 if inv else 6
        if not isinstance(rows, list) or not 1 <= len(rows) <= limit:
            raise ValueError(f"Use 1 to {limit} entries to fit the print size.")
        items = []
        total = Decimal(0)
        for row in rows:
            if not isinstance(row, dict):
                raise ValueError("Invalid item")
            desc = " ".join(str(row.get("description") or "").split())
            if strict and not desc:
                raise ValueError("Enter a description for every item.")
            amount = money(row.get("price" if inv else "amount"), None)
            if amount < 0:
                raise ValueError("Negative amounts are not allowed.")
            qty = money(row.get("quantity"), None) if inv else 1
            if qty <= 0 or int(qty) != qty or qty > 99999:
                raise ValueError(
                    "Quantity must be a positive whole number up to 99999."
                )
            value = Decimal(str(amount)) * int(qty)
            total += value
            items.append(
                dict(
                    description=desc,
                    quantity=int(qty),
                    price=amount,
                    total=float(value),
                )
                if inv
                else dict(description=desc, amount=amount)
            )
        if strict and total <= 0:
            raise ValueError("Enter a positive total.")
        if total >= 10**12:
            raise ValueError("Total exceeds the supported print range.")
        parsed["signatureVersion"] = data.get("signatureVersion")
        parsed["sealVersion"] = data.get("sealVersion") if inv else None
        parsed["items"] = items
        if inv:
            parsed.update(subtotal=float(total), grandTotal=float(total), vat=0)
        else:
            parsed.update(totalAmount=float(total))
        if strict:
            with lock:
                draw(kind, parsed, True)
        return parsed, None
    except (ValueError, TypeError) as e:
        return None, str(e)


def render(kind, data, printing):
    d, error = clean(kind, data, printing)
    if error:
        raise ValueError(error)
    d["slipNo"] = data.get("slipNo", "")
    with lock:
        stream = draw(kind, d, printing)
        if printing:
            return stream
        pdf = pypdfium2.PdfDocument(stream.getvalue())
        try:
            page = pdf[0]
            bitmap = page.render(scale=2.65)
            image = BytesIO()
            bitmap.to_pil().save(image, format="PNG")
            image.seek(0)
            bitmap.close()
            page.close()
            return image
        finally:
            pdf.close()


def draw(kind, d, printing):
    inv = kind == "invoice"
    h = 99 if inv else 148.5
    out = BytesIO()
    c = Canvas(out, pagesize=(210 * mm, (297 if printing else h) * mm))
    if printing:
        c.translate(0, (297 - h) * mm)
    c.setTitle("UTA Invoice" if inv else "UTA Salary Slip")
    N, G, L = (
        ("#102547", "#4E6078", "#D4DFE9") if inv else ("#161616", "#414141", "#B2B2B2")
    )
    blue = "#354CDE"

    def color(col, stroke=False):
        if inv:
            (c.setStrokeColor if stroke else c.setFillColor)(HexColor(col))
        else:
            (c.setStrokeGray if stroke else c.setFillGray)(int(col[1:3], 16) / 255)

    def box(x, y, w, a, col):
        color(col)
        c.rect(x * mm, (h - y - a) * mm, w * mm, a * mm, fill=1, stroke=0)

    def t(x, y, s, size=8, f="R", col=N, right=False, width=None):
        s = str(s or "—")
        if width:
            size = min(size, width * mm * size / max(1, pm.stringWidth(s, f, size)))
            if size < 6.2:
                raise ValueError(
                    "Text is too long for the print area. Shorten the name, description, amount or note."
                )
        if any(ord(ch) not in pm.getFont(f).face.charToGlyph for ch in s):
            raise ValueError(
                "Unsupported print character. Use English text for this template."
            )
        color(col)
        c.setFont(f, size)
        (c.drawRightString if right else c.drawString)(x * mm, (h - y) * mm, s)

    def tag(x, y, s, col=G):
        t(x, y, s, 7, "M", col)

    def logo(x, y, w):
        c.drawImage(
            str(ROOT / ("static/invoice_logo.png" if inv else "assets/fonts/mono-000.jpg")),
            x * mm,
            (h - y - w) * mm,
            w * mm,
            w * mm,
        )

    def signature(x, bottom, height, width=38):
        if d.get("signatureVersion"):
            from . import signatures
            from reportlab.lib.utils import ImageReader
            image = ImageReader(signatures.ink(d["signatureVersion"]))
            c.drawImage(image, (x-width/2)*mm, (h-bottom)*mm, width*mm, height*mm,
                        preserveAspectRatio=True, anchor="s", mask="auto")

    date = datetime.fromisoformat(d["date"]).strftime("%d %b %Y")
    items = d["items"]
    total = d["grandTotal" if inv else "totalAmount"]
    words = amounts(total)
    if inv:

        def plane(x, y, color):
            c.saveState()
            c.translate(x * mm, (99 - y) * mm)
            c.scale(0.8, 0.8)
            c.setFillColor(HexColor(color))
            p = c.beginPath()
            p.moveTo(11, 0)
            for a, b in [
                (8, 1.7),
                (2, 1.7),
                (-4, 10),
                (-6, 10),
                (-3, 1.7),
                (-9, 1),
                (-11, 4),
                (-12, 4),
                (-11, 0),
                (-12, -4),
                (-11, -4),
                (-9, -1),
                (-3, -1.7),
                (-6, -10),
                (-4, -10),
                (2, -1.7),
                (8, -1.7),
            ]:
                p.lineTo(a, b)
            p.close()
            c.drawPath(p, fill=1, stroke=0)
            c.restoreState()

        blue = "#354CDE"
        box(145, 0, 65, 99, "#EDF0FF")
        for i in range(39):
            box(145, i * 2.55, 0.27, 1.4, "#9DACE3")
        c.saveState()
        if printing:
            # Keep the first table column at 4 mm on A4 and the divider at 145 mm.
            c.translate(-4.36 * mm, -3.4 * mm)
            c.scale(1.047, 1.075)
            logo(7, 4.4, 20)
            header_x = 28
        else:
            c.translate(-6 * mm, -3.4 * mm)
            c.scale(1.06, 1.075)
            logo(4, 3.5, 22)
            header_x = 26
        t(header_x, 11.5, "U.T.A. Manpower Service", 14, "B")
        t(
            header_x,
            16.1,
            "557, Main Street Kalmunaikudy-14    •    SLBFE Licence No. 2179",
            7.5,
            "R",
            G,
        )
        t(
            header_x,
            20.6,
            "utams1988@gmail.com    /    077 773 3682    /    077 861 3271",
            7.5,
            "R",
            G,
        )
        box(8, 25, 129, 0.28, N)

        for x, k, v, w in [
            (8, "BILLED TO", d["clientName"], 44),
            (55, "PASSPORT NO.", d["passportNo"], 41),
            (99, "DESTINATION", d["destination"], 38),
        ]:
            tag(x, 31, k)
            t(x, 37, v, 11, "B", width=w)
        t(8, 43.3, "Payment type  /  Service & processing", 8, "R", G)
        tag(8, 49, "DESCRIPTION", blue)
        for x, s in [(81, "QTY"), (111, "RATE"), (137, "AMOUNT")]:
            t(x, 49, s, 7, "M", blue, True)
        box(8, 51.6, 129, 0.26, N)
        step = min(8.7, 20.5 / len(items))
        for i, item in enumerate(items):
            y = 51.6 + (i + 0.69) * step
            t(8, y, item["description"], min(9, step * 1.45), "R", width=60)
            for x, v, w in [
                (81, str(item["quantity"]), 11),
                (111, format(item["price"], ",.2f"), 28),
                (137, format(item["total"], ",.2f"), 25),
            ]:
                t(x, y, v, min(8.8, step * 1.45), "B" if x == 137 else "R", N, True, w)
            box(8, 51.6 + (i + 1) * step, 129, 0.18, L)
        tag(8, 77, "AMOUNT IN WORDS")
        sealed = bool(d.get("sealVersion"))
        count = 0
        if sealed:
            # Reserve x=68..92 mm for the stamp. Keep text left of x=66.
            def wrap(text, font, size, width):
                lines = []
                for word in text.split():
                    if lines and pm.stringWidth(lines[-1] + " " + word, font, size) <= width * mm:
                        lines[-1] += " " + word
                    else:
                        lines.append(word)
                return lines

            for body_size in (7.8, 7.2, 6.7, 6.2):
                amount_lines = wrap(words, "B", body_size, 58)
                note_lines = wrap(d["note"], "R", body_size, 50)
                count = len(amount_lines) + len(note_lines)
                if count <= 5:
                    break
            else:
                raise ValueError("Shorten the note to fit beside the invoice seal.")
            y = 82 if count <= 2 else 80.2
            for line in amount_lines:
                t(8, y, line, 9 if len(amount_lines) == 1 else body_size, "B", width=58)
                y += 2.85
            if note_lines:
                y = max(y, 87.5) if len(note_lines) == 1 else y
                t(8, y, "Note", body_size, "B", blue, width=7)
                for line in note_lines:
                    t(16, y, line, body_size, "R", width=50)
                    y += 2.85
        else:
            marked = d.get("signatureVersion")
            if marked and pm.stringWidth(words, "B", 7.5) > 85*mm:
                breaks = [i for i, ch in enumerate(words) if ch == " "]
                cut = min(breaks, key=lambda i: abs(i-len(words)/2))
                t(8, 80.6, words[:cut], 7.7, "B", width=85)
                t(8, 84, words[cut+1:], 7.7, "B", width=85)
            else:
                t(8, 82, words, 9, "B", width=85 if marked else 127)
            if d["note"]:
                t(8, 87.5, "Note", 8, "B", blue)
                t(16, 87.5, d["note"], 7.8, "R", width=76)
        t(8, 93.6 if sealed and count == 5 else 93, "Thank you for your payment.", 6.5, "R", "#596A80")
        center_x = 116
        line_width = 42
        box(center_x - line_width / 2, 87, line_width, 0.23, G)
        label = "Authorized signature"
        size = 7.9
        t(center_x - pm.stringWidth(label, "R", size) / (2 * mm), 92.6, label, size, "R", G)
        signature(center_x, 87, 13.7, line_width - 1)
        if sealed:
            from . import signatures
            from reportlab.lib.utils import ImageReader
            stamp = ImageReader(signatures.ink(d["sealVersion"]))
            c.drawImage(stamp, 68*mm, (h-91.8)*mm, 24*mm, 19*mm,
                        preserveAspectRatio=True, anchor="c", mask="auto")
        c.restoreState()
        c.saveState()
        if printing:
            c.translate(3.5 * mm, 0)
        t(151, 17, "Invoice", 22, "B", blue)
        t(151, 24, d["invoiceNo"], 12, "M", width=49)
        tag(151, 34, "ISSUE DATE")
        t(151, 39.6, date, 10, "B")
        for i in range(19):
            box(152 + i * 2.45, 49, 0.9, 0.22, "#929FE0")
        box(170, 47, 10, 4, "#EDF0FF")
        plane(175, 49, blue)
        tag(151, 59, "TOTAL AMOUNT", blue)
        t(151, 66, "LKR", 10, "B", blue)
        t(151, 76, format(total, ",.2f"), 26, "B", N, width=49)
        c.restoreState()
        c.saveState()
        clip = c.beginPath()
        clip.rect(145.4 * mm, 0, 64.6 * mm, 20 * mm)
        c.clipPath(clip, stroke=0)
        c.setLineWidth(0.42)
        c.setStrokeColor(HexColor("#8797EB"))
        for i in range(21):
            c.bezier(
                140 * mm,
                (4 + i * 0.8) * mm,
                166 * mm,
                (23 - i * 0.64) * mm,
                181 * mm,
                (1 + i * 0.18) * mm,
                210 * mm,
                (21 - i * 0.65) * mm,
            )
        c.restoreState()
    else:
        gold = "#393939"
        N = "#161616"
        G = "#414141"
        logo(6, 4, 26)
        t(32, 12.5, "U.T.A. Manpower Service", 14, "B")
        t(32, 17.5, "557, Main Street Kalmunaikudy-14, Kalmunai", 8, "R", G)
        t(32, 22, "Tel / Fax  067 2220210     •     utamservice@yahoo.com", 8, "R", G)
        t(32, 26.5, "SLBFE Licence No. 2179", 8, "B", gold)

        t(200, 20.5, "Salary Slip", 25, "S", N, True)
        t(200, 26.5, d.get("slipNo", "—"), 9, "M", G, True)
        box(10, 31, 190, 0.27, G)

        month = datetime.strptime(d["salaryMonth"], "%Y-%m").strftime("%B %Y")
        for x, k, v, w in [
            (10, "EMPLOYEE NAME", d["fullName"], 50),
            (63, "NIC NUMBER", d["nicNo"], 48),
            (114, "SALARY MONTH", month, 52),
            (169, "ISSUE DATE", date, 31),
        ]:
            t(x, 38, k, 7, "B", G)
            t(x, 44.5, v, 10.5, "B", N, width=w)
        t(10, 52, "ADDRESS", 7, "B", G)
        t(29, 52, d["fullAddress"], 9, "R", N, width=170)
        box(10, 57, 190, 0.2, L)
        box(10, 66, 190, 0.24, G)
        for x, s in [(14, "NO."), (29, "SALARY BREAKDOWN"), (196, "AMOUNT (LKR)")]:
            t(x, 62.9, s, 7.7, "B", N, x == 196)
        step = min(9.5, 30 / len(items))
        for i, item in enumerate(items):
            y = 66 + (i + 0.68) * step
            t(14, y, f"{i+1:02d}", 8, "M", gold)
            t(29, y, item["description"], min(step * 1.5, 9.3), "R", N, width=120)
            t(
                196,
                y,
                format(item["amount"], ",.2f"),
                min(step * 1.5, 9.5),
                "B",
                N,
                True,
                44,
            )
            if i < len(items) - 1:
                box(10, 66 + (i + 1) * step, 190, 0.18, L)
        box(10, 96, 190, 0.28, G)
        box(10, 111, 190, 0.2, L)
        t(14, 105, "Total salary", 11.5, "B", N)
        box(45, 100, 0.2, 7, L)
        t(50, 105, words, 9, "R", G, width=90)
        t(196, 106.3, "LKR  " + format(total, ",.2f"), 17, "B", N, True, 53)

        def center(x, y, s, sz, f, col):
            t(x - pm.stringWidth(s, f, sz) / mm / 2, y, s, sz, f, col)

        signature(38, 131.7, 19)
        for x, k in [(38, "Authorized signature"), (172, "Staff signature")]:
            box(x - 25, 132, 50, 0.22, G)
            center(x, 137, k, 8.5, "B", N)
        center(38, 141, "Director", 7.6, "R", G)
        c.setDash(2, 2)
        c.setStrokeGray(0.53)
        c.setLineWidth(0.6)
        c.circle(105 * mm, 20 * mm, 12 * mm, stroke=1, fill=0)
        center(105, 129.5, "Official stamp", 7.2, "R", G)

    c.save()
    out.seek(0)
    return out
