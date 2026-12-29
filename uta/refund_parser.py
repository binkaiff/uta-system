"""SLBFE text extraction and verified manual input."""

from decimal import Decimal, InvalidOperation
from io import BytesIO
import csv, re
from werkzeug.utils import secure_filename

ALLOWED = {"pdf", "png", "jpg", "jpeg"}
DATE = r"\d{1,2}[/-]\d{1,2}[/-]\d{2,4}"
CLAIM_ROW = re.compile(
    rf"^\s*(?:\d{{1,3}}[.):]?\s+)?(?P<name>.+?)\s+(?P<passport>[A-Z]\d{{7,8}})\s+"
    rf"(?P<nic>(?:\d{{9}}[VvXx]|\d{{12}}))\s+(?P<dob>{DATE})\s+"
    rf"(?P<departure>{DATE})\s+(?P<slip>\d{{7,10}})\s+"
    rf"(?P<job>.*?)\s+(?P<approval>{DATE})\s*$",
    re.IGNORECASE,
)
MONEY = re.compile(r"(?<![A-Za-z0-9])(?:\d{1,3}(?:,\d{3})+|\d{3,7})\.\d{2}(?!\d)")
SLIP = re.compile(r"(?<!\d)\d{7,10}(?!\d)")
PASSPORT = re.compile(r"\b[A-Z]\d{7,8}\b", re.IGNORECASE)
STATEMENT_DATE = re.compile(rf"\b{DATE}\b")


def amount_cents(value, required=False):
    raw = str(value or "").replace("LKR", "").replace("Rs.", "").strip()
    if "," in raw:
        if not re.fullmatch(r"[0-9]{1,3}(?:,[0-9]{3})+(?:[.][0-9]{1,2})?", raw):
            raise ValueError("Check the grouping of thousands.")
        raw = raw.replace(",", "")
    if not raw:
        if required:
            raise ValueError("An amount is required.")
        return None
    if not re.fullmatch(r"[0-9]{1,11}(?:[.][0-9]{1,2})?", raw):
        raise ValueError("Enter LKR with up to two decimals.")
    try:
        parsed = Decimal(raw)
        if not parsed.is_finite() or parsed < 0 or parsed.as_tuple().exponent < -2:
            raise ValueError(
                "Use a nonnegative LKR amount with up to two decimal places."
            )
        return int(parsed * 100)
    except (InvalidOperation, ValueError) as exc:
        raise ValueError("Invalid LKR amount: " + raw) from exc


def money(cents):
    return "" if cents is None else f"{Decimal(cents) / 100:,.2f}"


def normalize_slip(s):
    s = str(s or "").strip()
    if not re.fullmatch(r"\d{7,10}", s):
        raise ValueError("Bank Slip Number must contain 7–10 digits.")
    return s


def pdf_text(data):
    try:
        import pdfplumber
    except ImportError:
        return ""
    try:
        with pdfplumber.open(BytesIO(data)) as pdf:
            if len(pdf.pages) > 150:
                raise ValueError("PDF has more than 150 pages; please split it first.")
            return "\n".join(
                (p.extract_text(x_tolerance=2, y_tolerance=3) or "") for p in pdf.pages
            )
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError("Could not read this PDF. Please upload a valid PDF.") from exc


def text_from_upload(data, suffix, provided_ocr=""):
    if suffix == "pdf":
        return pdf_text(data) + "\n" + str(provided_ocr or "")[:200000]
    return str(provided_ocr or "")[:200000]


def claim_rows_from_text(text):
    rows = []
    for line in (text or "").splitlines():
        line = re.sub(r"\s+", " ", line).strip()
        match = CLAIM_ROW.match(line)
        if not match:
            continue
        m = match.groupdict()
        slip = m["slip"]
        rows.append(
            dict(
                bank_slip=slip,
                recruit_name=m["name"].strip().upper(),
                passport=m["passport"].upper(),
                nic=m["nic"].upper(),
                dob=m["dob"],
                departure=m["departure"],
                job=m["job"].strip(),
                approval=m["approval"],
            )
        )
    return rows


def refund_rows_from_text(text):
    rows = []
    for line in (text or "").splitlines():
        line = re.sub(r"\s+", " ", line).strip()
        # Statement must have slip, deposit date and at least two money values.
        date_match = STATEMENT_DATE.search(line)
        money_matches = list(MONEY.finditer(line))
        if not date_match or len(money_matches) < 2:
            continue
        head = line[: date_match.start()]
        slips = SLIP.findall(head)
        if not slips:
            continue
        slip = slips[-1]
        after_date = line[date_match.end() :]
        before_amount = after_date[
            : max(0, money_matches[0].start() - date_match.end())
        ]
        passport_matches = PASSPORT.findall(line[money_matches[-1].end() :])
        try:
            deposit = amount_cents(money_matches[0].group())
            refund = amount_cents(money_matches[min(2, len(money_matches) - 1)].group())
        except ValueError:
            continue
        rows.append(
            dict(
                bank_slip=slip,
                recruit_name=before_amount.strip(" -").upper(),
                passport=(passport_matches[-1].upper() if passport_matches else ""),
                deposit_cents=deposit,
                refund_cents=refund,
            )
        )
    return rows


def rows_from_manual_claim(text):
    """One row per line: slip | name | passport | NIC (optional) | DOB | departure | job | approval."""
    rows = []
    for line_no, line in enumerate((text or "").splitlines(), 1):
        if not line.strip():
            continue
        pieces = [
            s.strip()
            for s in (line.split("|") if "|" in line else next(csv.reader([line])))
        ]
        if len(pieces) < 3:
            raise ValueError(
                f"Claim row {line_no}: enter Slip | Recruit name | Passport."
            )
        slip = normalize_slip(pieces[0])
        rows.append(
            dict(
                bank_slip=slip,
                recruit_name=pieces[1].upper(),
                passport=pieces[2].upper(),
                nic=pieces[3] if len(pieces) > 3 else "",
                dob=pieces[4] if len(pieces) > 4 else "",
                departure=pieces[5] if len(pieces) > 5 else "",
                job=pieces[6] if len(pieces) > 6 else "",
                approval=pieces[7] if len(pieces) > 7 else "",
            )
        )
    return rows


def rows_from_manual_refund(text):
    """One row per line: slip | amount paid | passport | name | deposit amount (optional)."""
    rows = []
    for line_no, line in enumerate((text or "").splitlines(), 1):
        if not line.strip():
            continue
        pieces = [
            s.strip()
            for s in (line.split("|") if "|" in line else next(csv.reader([line])))
        ]
        if len(pieces) < 2:
            raise ValueError(f"Refund row {line_no}: enter Slip | Refund amount.")
        slip = normalize_slip(pieces[0])
        rows.append(
            dict(
                bank_slip=slip,
                refund_cents=amount_cents(pieces[1], True),
                passport=(pieces[2].upper() if len(pieces) > 2 else ""),
                recruit_name=pieces[3] if len(pieces) > 3 else "",
                deposit_cents=amount_cents(pieces[4]) if len(pieces) > 4 else None,
            )
        )
    return rows


def file_data(upload):
    if not upload or not upload.filename:
        raise ValueError("Please select a document.")
    original = secure_filename(upload.filename)[:150]
    suffix = original.lower().rsplit(".", 1)[-1] if "." in original else ""
    if suffix not in ALLOWED:
        raise ValueError("Supported files: PDF, PNG, JPG, JPEG.")
    data = upload.read(9 * 1024 * 1024 + 1)
    if not data or len(data) > 9 * 1024 * 1024:
        raise ValueError("File is empty or larger than 9 MB.")
    valid = (
        (suffix == "pdf" and data[:5] == b"%PDF-")
        or (suffix == "png" and data[:8] == b"\x89PNG\r\n\x1a\n")
        or (suffix in {"jpg", "jpeg"} and data[:3] == b"\xff\xd8\xff")
    )
    if not valid:
        raise ValueError("The file contents do not match the selected file format.")
    return original, suffix, data
