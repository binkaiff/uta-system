from io import BytesIO
from flask import send_file, abort
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill
from reportlab.pdfgen.canvas import Canvas
from reportlab.lib.pagesizes import A4, landscape
from reportlab.pdfbase.pdfmetrics import stringWidth
from .refund_storage import today
from .refund_parser import money


def export(fmt, claims, cheques, period, status):
    if fmt not in ("pdf", "xlsx", "letter"):
        abort(404)
    buf = BytesIO()
    header = [
        "Claim date",
        "Batch",
        "Candidate",
        "Passport",
        "Bank slip",
        "Status",
        "Expected",
        "Matched gross",
        "Days",
        "Cheque",
        "Note",
    ]
    records = [
        [
            r["claim_date"],
            r["batch"],
            r["name"],
            r["passport"],
            r["slip"],
            r["status"],
            None if r["expected"] is None else r["expected"] / 100,
            None if r["gross"] is None else r["gross"] / 100,
            r["days"] if r["status"] == "Pending" else None,
            r["cheque"],
            r["reason"],
        ]
        for r in claims
    ]
    if fmt == "xlsx":
        book = Workbook()
        sheet = book.active
        sheet.title = "Claims"

        def fill(ws, titles, data):
            ws.append(titles)
            for row in data:
                ws.append(row)
                for cell in ws[ws.max_row]:
                    if isinstance(cell.value, str):
                        cell.data_type = "s"
                    if isinstance(cell.value, float):
                        cell.number_format = "#,##0.00"
            for cell in ws[1]:
                cell.fill = PatternFill("solid", fgColor="17233C")
                cell.font = Font(bold=True, color="FFFFFF")
                ws.column_dimensions[cell.column_letter].width = (
                    32 if cell.column in (2, 3, 11) else 20
                )
            ws.freeze_panes = "A2"
            ws.auto_filter.ref = ws.dimensions

        fill(sheet, header, records)
        if cheques:
            fill(
                book.create_sheet("Cheques"),
                [
                    "Batch",
                    "Cheque",
                    "Voucher",
                    "Issue date",
                    "Net LKR",
                    "Deductions",
                    "Stamp",
                    "Cleared",
                    "Accounts month",
                ],
                [
                    [
                        c["batch"],
                        c["number"],
                        c["voucher"],
                        c["issued"],
                        c["amount"] / 100,
                        c["deductions"] / 100,
                        c["stamp"] / 100,
                        c["cleared"],
                        (c["link"] or {}).get("month"),
                    ]
                    for c in cheques
                ],
            )
        book.save(buf)
        name = "UTA-Refunds.xlsx"
    else:
        letter = fmt == "letter"
        if letter and (not claims or any(c["status"] != "Pending" for c in claims)):
            raise ValueError("Select pending claims for the letter.")
        size = A4 if letter else landscape(A4)
        w, h = size
        pdf = Canvas(buf, pagesize=size)

        def text(x, y, value, sz=10, bold=False):
            pdf.setFont("Helvetica-Bold" if bold else "Helvetica", sz)
            pdf.drawString(x, y, str(value))

        def table(y, values):
            xs = (
                [36, 120, 326, 431, w - 32]
                if letter
                else [30, 102, 270, 361, 452, 560, 683, w - 24]
            )
            for i, v in enumerate(values):
                v = str(v or "-")
                if stringWidth(v, "Helvetica", 9) > xs[i + 1] - xs[i] - 5:
                    raise ValueError(
                        "A field is too long for this PDF. Review it or use Excel."
                    )
                text(xs[i], y, v, 9)

        for page, start in enumerate(range(0, max(1, len(claims)), 20), 1):
            pdf.setFillColorRGB(0.08, 0.14, 0.24)
            text(34, h - 42, "U.T.A. MANPOWER SERVICE", 15, True)
            text(w - 109, h - 42, today().isoformat())
            pdf.setStrokeColorRGB(0.75, 0.06, 0.17)
            pdf.line(34, h - 54, w - 34, h - 54)
            if letter:
                for i, line in enumerate(
                    [
                        "The Manager, Refunds",
                        "Sri Lanka Bureau of Foreign Employment",
                        "Dear Sir / Madam,",
                        "Request for an update on pending refunds",
                        "Please review the claims below and advise us of their current status and any further",
                        "documents required to process the outstanding payments.",
                    ]
                ):
                    text(36, h - 85 - i * 20, line, 11, i == 3)
                headings = ["Claim date", "Candidate", "Passport", "Bank slip"]
                y = h - 230
            else:
                text(
                    30,
                    h - 78,
                    f"Claim period  {period or 'All'}    /    {status or 'All statuses'}    /    {len(claims)} claims    /    LKR",
                    12,
                    True,
                )
                headings = [
                    "Claim date",
                    "Candidate",
                    "Passport",
                    "Bank slip",
                    "Status",
                    "Expected",
                    "Matched gross",
                ]
                y = h - 103
            table(y, headings)
            for c in claims[start : start + 20]:
                y -= 19
                fields = [c["claim_date"], c["name"], c["passport"], c["slip"]]
                table(
                    y,
                    (
                        fields
                        if letter
                        else fields
                        + [c["status"], money(c["expected"]), money(c["gross"])]
                    ),
                )
            if letter and start + 20 >= len(claims):
                text(36, y - 36, "Thank you for your assistance.")
                text(36, y - 60, "Yours faithfully,")
                text(36, y - 109, "Authorized signatory, U.T.A. Manpower Service")
            text(36, 25, f"Page {page}", 9)
            pdf.showPage()
        pdf.save()
        name = "UTA-Follow-Up.pdf" if letter else "UTA-Refunds.pdf"
    buf.seek(0)
    return send_file(buf, as_attachment=True, download_name=name)
