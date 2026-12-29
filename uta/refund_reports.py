"""Export the on-screen claim selection. User-supplied strings stay literal."""

from io import BytesIO
from flask import send_file
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter


def sheet(claims):
    book = Workbook()
    ws = book.active
    ws.title = "Refund claims"
    ws.append(
        [
            "File",
            "Claim date",
            "Recruit",
            "Passport",
            "Bank slip",
            "Status",
            "Received date",
            "Pending days",
            "Remarks",
        ]
    )
    for cell in ws[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="18233D")
    for c in claims:
        ws.append(
            [
                c["title"],
                c["claim_date"],
                c["name"],
                c["passport"],
                c["slip"],
                c["status"],
                c["received"],
                c["days"] if c["status"] == "Pending" else None,
                c["remarks"],
            ]
        )
        for cell in ws[ws.max_row]:
            if isinstance(cell.value, str):
                cell.data_type = "s"
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = ws.dimensions
    for i, n in enumerate([30, 16, 34, 17, 16, 16, 18, 16, 50], 1):
        ws.column_dimensions[get_column_letter(i)].width = n
    buf = BytesIO()
    book.save(buf)
    buf.seek(0)
    return send_file(
        buf,
        as_attachment=True,
        download_name="Refund-claims.xlsx",
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
