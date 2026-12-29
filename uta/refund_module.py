"""Accounts-only refund routes. Writes commit via guard.finish on successful JSON."""

import hashlib, secrets, sqlite3, re
from datetime import date
from io import BytesIO
from flask import (
    Blueprint,
    request,
    g,
    jsonify,
    render_template,
    abort,
    send_file,
    url_for,
)
from . import refund_parser as parse, refund_reports, guard
from .refund_storage import overview, totals, rows, today, STATES

bp = Blueprint("refunds", __name__, url_prefix="/refunds")
bp.add_app_template_filter(parse.money, "lkr")


@bp.errorhandler(ValueError)
def invalid(e):
    return guard.fail(str(e))


@bp.errorhandler(sqlite3.IntegrityError)
def duplicate(e):
    return guard.fail(
        "Duplicate bank slip, cheque or document. Check existing batches before retrying.",
        409,
    )


def field(key, required=False, size=120):
    v = request.form.get(key, "").strip()
    if len(v) > size or (required and not v):
        raise ValueError("Check " + key.replace("_", " ") + ".")
    return v


def day(key):
    try:
        d = date.fromisoformat(field(key, True))
    except ValueError:
        raise ValueError("Enter a valid date.")
    if d > today():
        raise ValueError("Future dates are not accepted.")
    return d.isoformat()


def check(b):
    if not g.db.execute("SELECT 1 FROM refund_batches WHERE id=?", (b,)).fetchone():
        abort(404)


def ok(b, message):
    return jsonify(
        success=True, message=message, redirect=url_for("refunds.detail", b=b)
    )


def upload(b, kind, required=False):
    f = request.files.get("file")
    if not f and not required:
        return None, ""
    name, suffix, raw = parse.file_data(f)
    if suffix != "pdf":
        from PIL import Image

        try:
            with Image.open(BytesIO(raw)) as im:
                if im.width * im.height > 16000000:
                    raise ValueError()
                im.verify()
        except Exception:
            raise ValueError("Use a readable image under 16 megapixels.")
    doc = g.db.execute(
        "INSERT INTO refund_documents(batch,kind,name,digest,content) VALUES(?,?,?,?,?)",
        (b, kind, name, hashlib.sha256(raw).hexdigest(), raw),
    ).lastrowid
    rawtext = (
        parse.pdf_text(raw)
        if suffix == "pdf" and kind != "Cheque" and not field("rows", size=200000)
        else ""
    )
    return doc, rawtext


def add_rows(b, kind, doc, text):
    manual = field("rows", size=200000)
    claim = kind == "Claim"
    if manual:
        entries = (
            parse.rows_from_manual_claim if claim else parse.rows_from_manual_refund
        )(manual)
    else:
        entries = (
            parse.claim_rows_from_text if claim else parse.refund_rows_from_text
        )(text)
    if not entries and not doc:
        raise ValueError("Choose a document or enter rows.")
    if len(entries) > 1000:
        raise ValueError("Split into groups of at most 1,000 rows.")
    expected = parse.amount_cents(field("expected"))
    if expected == 0:
        raise ValueError("Enter a positive expected amount or leave blank.")
    for r in entries:
        slip = r["bank_slip"]
        if claim:
            old = g.db.execute(
                "SELECT batch FROM refund_claims WHERE slip=?", (slip,)
            ).fetchone()
            if old:
                raise ValueError(
                    f"Slip {slip} already exists in {old[0]}. Nothing added."
                )
            if not r["recruit_name"] or not r["passport"]:
                raise ValueError("Name and passport are required.")
            g.db.execute(
                """INSERT INTO refund_claims(batch,slip,name,passport,nic,dob,departure,job,approval,expected)
                          VALUES(?,?,?,?,?,?,?,?,?,?)""",
                (
                    b,
                    slip,
                    r["recruit_name"],
                    r["passport"],
                    r["nic"],
                    r["dob"],
                    r["departure"],
                    r["job"],
                    r["approval"],
                    expected,
                ),
            )
        else:
            unlocked(b, slip)
            g.db.execute(
                "INSERT INTO refund_lines(batch,doc,slip,passport,amount,name,deposit) VALUES(?,?,?,?,?,?,?)",
                (
                    b,
                    doc,
                    slip,
                    r["passport"],
                    r["refund_cents"],
                    r["recruit_name"],
                    r["deposit_cents"],
                ),
            )
    return f"{len(entries)} rows saved. Compare with the original and add any missing rows."


def unlocked(b, slip):
    if g.db.execute(
        """SELECT 1 FROM refund_allocations a JOIN refund_claims c ON c.id=a.claim
                     WHERE c.batch=? AND c.slip=?""",
        (b, slip),
    ).fetchone():
        raise ValueError("This slip is already allocated to a recorded cheque.")


@bp.post("/create")
def create():
    b = "REF-" + today().strftime("%Y%m%d") + "-" + secrets.token_hex(3).upper()
    g.db.execute(
        "INSERT INTO refund_batches VALUES(?,?,?,?)",
        (b, field("title", True), day("claim_date"), g.actor),
    )
    doc, text = upload(b, "Claim")
    return ok(b, add_rows(b, "Claim", doc, text))


@bp.post("/batch/<b>/add/<kind>")
def add(b, kind):
    check(b)
    if kind not in ("Claim", "Statement"):
        abort(404)
    doc, text = upload(b, kind)
    return ok(b, add_rows(b, kind, doc, text))


@bp.get("/batch/<b>/document/<int:i>")
def document(b, i):
    d = g.db.execute(
        "SELECT name,content FROM refund_documents WHERE batch=? AND id=?", (b, i)
    ).fetchone()
    if not d:
        abort(404)
    if "page" not in request.args:
        return send_file(
            BytesIO(d["content"]), download_name=d["name"], as_attachment=True
        )
    import pypdfium2 as pdf
    from .paperwork import lock

    page = request.args.get("page", 0, type=int)
    if not d["content"].startswith(b"%PDF-") or not 0 <= page < 20:
        abort(400)
    with lock:
        with pdf.PdfDocument(d["content"]) as f:
            if len(f) > 20 or page >= len(f):
                raise ValueError("Split scans into up to 20 pages.")
            pg = f[page]
            bmp = pg.render(scale=min(2.5, 2200 / max(pg.get_size())))
            out = BytesIO()
            bmp.to_pil().save(out, "PNG")
            bmp.close()
            pg.close()
            out.seek(0)
            res = send_file(out, mimetype="image/png")
            res.headers["X-Pages"] = str(len(f))
            return res


@bp.post("/batch/<b>/claim/<int:i>")
def edit_claim(b, i):
    old = g.db.execute(
        "SELECT slip FROM refund_claims WHERE batch=? AND id=?", (b, i)
    ).fetchone()
    if not old:
        abort(404)
    unlocked(b, old[0])
    amount = parse.amount_cents(field("expected"))
    if amount == 0:
        raise ValueError("Enter a positive amount or leave blank.")
    g.db.execute(
        """UPDATE refund_claims SET slip=?,name=?,passport=?,nic=?,expected=?,rejection=?
                    WHERE batch=? AND id=?""",
        (
            parse.normalize_slip(field("slip")),
            field("name", True),
            field("passport", True, 25).upper(),
            field("nic"),
            amount,
            field("rejection"),
            b,
            i,
        ),
    )
    return ok(b, "Claim updated.")


@bp.post("/batch/<b>/line/<int:i>")
def edit_line(b, i):
    old = g.db.execute(
        "SELECT slip FROM refund_lines WHERE batch=? AND id=?", (b, i)
    ).fetchone()
    if not old:
        abort(404)
    unlocked(b, old[0])
    if field("remove") == "yes":
        g.db.execute("DELETE FROM refund_lines WHERE id=?", (i,))
    else:
        slip = parse.normalize_slip(field("slip"))
        unlocked(b, slip)
        g.db.execute(
            "UPDATE refund_lines SET slip=?,passport=?,amount=? WHERE id=?",
            (
                slip,
                field("passport", True).upper(),
                parse.amount_cents(field("amount"), True),
                i,
            ),
        )
    return ok(b, "Statement updated.")


@bp.post("/batch/<b>/cheque")
def cheque(b):
    check(b)
    number = field("number", True, 50).upper()
    amount = parse.amount_cents(field("amount"), True)
    deductions = parse.amount_cents(field("deductions")) or 0
    stamp = parse.amount_cents(field("stamp")) or 0
    selected = set(request.form.getlist("claim"))
    ready = [
        c
        for c in overview(b)["claims"]
        if str(c["id"]) in selected and c["status"] == "Listed"
    ]
    if not selected or len(ready) != len(selected):
        raise ValueError("Select verified, unallocated claims.")
    if amount <= 0 or sum(c["gross"] for c in ready) != amount + deductions + stamp:
        raise ValueError(
            "Selected gross refunds must equal cheque amount + deductions + stamp duty."
        )
    doc, _ = upload(b, "Cheque", True)
    ch = g.db.execute(
        """INSERT INTO refund_cheques(batch,doc,number,voucher,issued,amount,deductions,stamp)
                     VALUES(?,?,?,?,?,?,?,?)""",
        (b, doc, number, field("voucher"), day("issued"), amount, deductions, stamp),
    ).lastrowid
    g.db.executemany(
        "INSERT INTO refund_allocations VALUES(?,?,?)",
        [(c["id"], ch, c["gross"]) for c in ready],
    )
    return ok(b, "Cheque recorded. Wait for bank confirmation before clearing.")


@bp.post("/batch/<b>/clear/<int:i>")
def clear(b, i):
    cleared = day("cleared")
    if (
        field("confirm") != "yes"
        or not g.db.execute(
            """UPDATE refund_cheques SET cleared=?
        WHERE batch=? AND id=? AND cleared IS NULL AND issued<=?""",
            (cleared, b, i, cleared),
        ).rowcount
    ):
        raise ValueError("Confirm bank clearance and check the date and cheque status.")
    return ok(b, "Bank clearance recorded. No Accounts entry yet.")


@bp.post("/batch/<b>/post/<int:i>")
def post_income(b, i):
    from . import web

    ch = g.db.execute(
        "SELECT * FROM refund_cheques WHERE batch=? AND id=?", (b, i)
    ).fetchone()
    if not ch or not ch["cleared"] or field("confirm") != "yes":
        raise ValueError("Confirm a cleared cheque first.")
    if g.db.execute(
        "SELECT 1 FROM refund_account_links WHERE cheque=?", (i,)
    ).fetchone():
        return guard.fail("Already recorded in Accounts.", 409)
    month = web.get_active_month()
    if not month or web._month_key_from_date(ch["cleared"]) != month:
        raise ValueError("The clearance date must fall in the active Accounts month.")
    subject = f"SLBFE refund {b} / payment {i}"
    row = dict(
        date=ch["cleared"],
        subject=subject,
        in_payment=f"{ch['amount']//100}.{ch['amount']%100:02}",
    )
    response = web._save_account_rows(dict(records=[row]))
    if not hasattr(response, "get_json") or not response.get_json().get("success"):
        return guard.fail("Accounts save failed. No changes made.", 409)
    with web.RECORD_IO_LOCK:
        wb = web.load_workbook(web.os.path.join(web.EXCEL_DIR, month + ".xlsx"))
        ids = [
            r[1].comment.text
            for r in wb.active.iter_rows(min_row=3)
            if r[3].value == subject and r[1].comment
        ]
        wb.close()
    if len(ids) != 1:
        raise ValueError("Could not verify a unique payment in Accounts.")
    g.db.execute(
        "INSERT INTO refund_account_links VALUES(?,?,?,?,?)",
        (i, month, ids[0], g.actor, today().isoformat()),
    )
    return ok(b, "Posted once to Accounts as IN payment.")


@bp.get("/batch/<b>/")
def detail(b):
    check(b)
    data = overview(b)
    docs = rows(
        "SELECT id,name,kind FROM refund_documents WHERE batch=? ORDER BY id DESC", b
    )
    return render_template(
        "refunds/detail.html",
        batch=data["batches"][b],
        docs=docs,
        stats=totals(data["claims"], data["cheques"]),
        today=today(),
        **data,
    )


@bp.get("/")
@bp.get("/<any(pending,reports):view>")
def index(view="home"):
    data = overview()
    args = request.args
    period = args.get("period", "").strip()
    status = args.get("status", "Pending" if view == "pending" else "")
    q = args.get("q", "").strip().casefold()
    batch = args.get("batch", "")
    if period and not re.fullmatch(r"\d{4}(-(?:0[1-9]|1[0-2]))?", period):
        raise ValueError("Use YYYY or YYYY-MM.")
    if status and status not in STATES:
        abort(400)
    batches = sorted(
        (
            b
            for b in data["batches"].values()
            if b["claim_date"].startswith(period) and (not batch or b["id"] == batch)
        ),
        key=lambda b: b["claim_date"],
        reverse=True,
    )
    from collections import defaultdict

    people, payments = defaultdict(list), defaultdict(list)
    for person in data["claims"]:
        people[person["batch"]].append(person)
    for payment in data["cheques"]:
        payments[payment["batch"]].append(payment)
    for b in batches:
        b["stats"] = totals(people[b["id"]], payments[b["id"]])
    ids = {b["id"] for b in batches}
    group = [c for c in data["claims"] if c["batch"] in ids]
    claims = [
        c
        for c in group
        if (not status or c["status"] == status)
        and any(
            q in c[k].casefold()
            for k in ("name", "passport", "nic", "slip", "batch", "title")
        )
    ]
    claims.sort(key=lambda c: c["claim_date"])
    cheques = [ch for ch in data["cheques"] if ch["batch"] in ids]
    stats = totals(group, cheques)
    if args.get("export"):
        return refund_reports.export(
            args["export"], claims, [] if status or q else cheques, period, status
        )
    return render_template(
        "refunds/"
        + dict(home="index", pending="pending", reports="reports")[view]
        + ".html",
        stats=stats,
        claims=claims,
        batches=batches,
        states=STATES,
        status=status,
        period=period,
        view=view,
        today=today(),
        unmatched=sum(l["unmatched"] and l["batch"] in ids for l in data["lines"]),
    )


@bp.post("/parse/<kind>")
def parse_scan(kind):
    text = str((request.get_json(silent=True) or {}).get("text", ""))[:200000]
    if kind == "Claim":
        result = [
            " | ".join(
                str(r[k])
                for k in (
                    "bank_slip",
                    "recruit_name",
                    "passport",
                    "nic",
                    "dob",
                    "departure",
                    "job",
                    "approval",
                )
            )
            for r in parse.claim_rows_from_text(text)
        ]
    elif kind == "Statement":
        result = [
            " | ".join(
                (
                    r["bank_slip"],
                    parse.money(r["refund_cents"]),
                    r["passport"],
                    r["recruit_name"],
                    parse.money(r["deposit_cents"]),
                )
            )
            for r in parse.refund_rows_from_text(text)
        ]
    else:
        abort(404)
    return jsonify(rows="\n".join(result))
