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
from .refund_storage import rows, today, register, log, stats

bp = Blueprint("refunds", __name__, url_prefix="/refunds")
bp.add_app_template_filter(parse.money, "lkr")


@bp.errorhandler(ValueError)
def invalid(e):
    return guard.fail(str(e))


@bp.errorhandler(sqlite3.IntegrityError)
def duplicate(e):
    return guard.fail(
        "This change conflicts with a linked record. Refresh and try again.",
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


def upload(b, kind, required=False):
    f = request.files.get("file")
    if not f and not required:
        return None, ""
    name, suffix, raw = parse.file_data(f)
    name = name.rsplit(".", 1)[0][:120] + "." + suffix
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
        if suffix == "pdf" and not field("rows", size=200000)
        else ""
    )
    return doc, rawtext


@bp.get("/batch/<b>/document/<int:i>")
def document(b, i):
    d = g.db.execute(
        "SELECT name,content FROM refund_documents WHERE batch=? AND id=? AND kind='Claim'",
        (b, i),
    ).fetchone()
    if not d:
        abort(404)
    if "page" not in request.args:
        return send_file(
            BytesIO(d["content"]),
            download_name=d["name"],
            mimetype="application/pdf" if d["content"].startswith(b"%PDF-") else None,
            as_attachment="view" not in request.args,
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
    else:
        abort(404)
    return jsonify(rows="\n".join(result))


def success(message, b=None):
    return jsonify(
        success=True,
        message=message,
        redirect=url_for("refunds.detail", b=b) if b else url_for("refunds.index"),
    )


def active(b, deleted=False):
    batch = rows(
        "SELECT b.*,f.deleted FROM refund_batches b LEFT JOIN refund_file_state f ON b.id=f.batch WHERE b.id=?",
        b,
    )
    if not batch or bool(batch[0]["deleted"]) != deleted:
        raise ValueError("File unavailable. Refresh the page.")
    return batch[0]


def add_claims(b, doc=None, text=""):
    manual = field("rows", size=200000)
    entries = (
        parse.rows_from_manual_claim(manual)
        if manual
        else parse.claim_rows_from_text(text)
    )
    if not entries and not doc:
        raise ValueError("Choose a claim PDF or enter claim rows.")
    if len(entries) > 1000:
        raise ValueError("Use 1,000 rows or fewer.")
    for r in entries:
        slip = parse.normalize_slip(r["bank_slip"])
        if not r["recruit_name"] or not r["passport"]:
            raise ValueError("Name and passport required.")
        g.db.execute(
            """INSERT INTO refund_claims(batch,slip,name,passport,nic,dob,departure,job,approval)
            VALUES(?,?,?,?,?,?,?,?,?)""",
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
            ),
        )
    log(b, f"Added {len(entries)} claims")
    return success(
        (
            f"{len(entries)} claims added. Verify against the PDF."
            if entries
            else "PDF saved. Use Read scan or add rows manually."
        ),
        b,
    )


@bp.post("/create")
def create():
    b = "REF-" + secrets.token_hex(6).upper()
    g.db.execute(
        "INSERT INTO refund_batches VALUES(?,?,?,?)",
        (b, field("title", True), day("claim_date"), g.actor),
    )
    g.db.execute(
        "INSERT INTO refund_file_state(batch,notes) VALUES(?,?)",
        (b, field("notes", size=800)),
    )
    log(b, "Created file")
    doc, text = upload(b, "Claim")
    return add_claims(b, doc, text)


@bp.post("/batch/<b>/add/Claim")
def add(b):
    active(b)
    return add_claims(b, *upload(b, "Claim"))


@bp.post("/batch/<b>/file/<any(edit,delete,restore):action>")
def file_action(b, action):
    active(b, action == "restore")
    g.db.execute("INSERT OR IGNORE INTO refund_file_state(batch) VALUES(?)", (b,))
    if action == "edit":
        when = day("claim_date")
        if rows(
            """SELECT c.id FROM refund_claims c LEFT JOIN refund_tracking t ON t.claim=c.id
            LEFT JOIN refund_allocations a ON a.claim=c.id LEFT JOIN refund_cheques h ON h.id=a.cheque
            WHERE c.batch=? AND coalesce(t.received,h.cleared)<?""",
            b,
            when,
        ):
            raise ValueError("Claim date cannot follow a receipt.")
        g.db.execute(
            "UPDATE refund_batches SET title=?,claim_date=? WHERE id=?",
            (field("title", True), when, b),
        )
        g.db.execute(
            "UPDATE refund_file_state SET notes=? WHERE batch=?",
            (field("notes", size=800), b),
        )
    else:
        if action == "delete" and rows(
            "SELECT id FROM refund_cheques WHERE batch=?", b
        ):
            raise ValueError("A file linked to legacy payments cannot be deleted.")
        g.db.execute(
            "UPDATE refund_file_state SET deleted=? WHERE batch=?",
            (today().isoformat() if action == "delete" else None, b),
        )
    msg = {
        "edit": "Updated file",
        "delete": "Moved file to recycle bin",
        "restore": "Restored file",
    }[action]
    log(b, msg)
    return success(msg, None if action == "delete" else b)


def claim(i):
    result = rows(
        """SELECT c.*,t.deleted,t.received,a.cheque FROM refund_claims c
    LEFT JOIN refund_tracking t ON t.claim=c.id LEFT JOIN refund_allocations a ON a.claim=c.id WHERE c.id=?""",
        i,
    )
    if not result:
        raise ValueError("Claim not found.")
    c = result[0]
    active(c["batch"])
    if c["cheque"] or c["rejection"]:
        raise ValueError("Historical allocation or rejection is read-only.")
    g.db.execute("INSERT OR IGNORE INTO refund_tracking(claim) VALUES(?)", (i,))
    return c


@bp.post("/mark")
def mark():
    ids = request.form.getlist("claim")
    value = field("received", True)
    if len(ids) != 1 or value not in ("0", "1"):
        raise ValueError("Choose one claim.")
    count = 0
    stamp = today().isoformat() if value == "1" else None
    for i in dict.fromkeys(ids):
        c = claim(i)
        if c["deleted"]:
            raise ValueError("Restore this claim first.")
        if bool(c["received"]) == bool(stamp):
            continue
        g.db.execute("UPDATE refund_tracking SET received=? WHERE claim=?", (stamp, i))
        log(c["batch"], "Marked received" if stamp else "Returned to pending", i)
        count += 1
    return success("Marked received" if stamp else "Returned to pending")


@bp.post("/row/<int:i>/<any(edit,delete,restore):action>")
def change(i, action):
    c = claim(i)
    if bool(c["deleted"]) != (action == "restore"):
        raise ValueError("Refresh this page.")
    if action == "edit":
        slip = parse.normalize_slip(field("slip", True))
        name = field("name", True)
        passport = field("passport", True, 30).upper()
        if c["received"] and (slip, name, passport) != (
            c["slip"],
            c["name"],
            c["passport"],
        ):
            raise ValueError("Untick Received before changing identity details.")
        g.db.execute(
            "UPDATE refund_claims SET slip=?,name=?,passport=? WHERE id=?",
            (slip, name, passport, i),
        )
        g.db.execute(
            "UPDATE refund_tracking SET remarks=? WHERE claim=?",
            (field("remarks", size=800), i),
        )
    else:
        g.db.execute(
            "UPDATE refund_tracking SET deleted=? WHERE claim=?",
            (today().isoformat() if action == "delete" else None, i),
        )
    msg = {
        "edit": "Updated claim",
        "delete": "Moved claim to recycle bin",
        "restore": "Restored claim",
    }[action]
    log(c["batch"], msg, i)
    return success(msg)


@bp.get("/batch/<b>/")
def detail(b):
    active(b)
    return index("home", b)


@bp.get("/")
@bp.get("/<any(pending,received,completed,bin,history,overdue,reports):view>")
def index(view="home", b=None):
    files = register()
    live = [f for f in files if not f["deleted"]]
    all_rows = [c for f in live for c in f["claims"] if not c["deleted"]]
    q = request.args.get("q", "").strip().casefold()
    period = request.args.get("period", "")
    if period and not re.fullmatch(r"\d{4}(-\d{2})?", period):
        raise ValueError("Invalid period.")
    visible = [
        f
        for f in live
        if f["claim_date"].startswith(period) and (view != "completed" or f["complete"])
    ]
    selected = next(
        (f for f in visible if f["id"] == b), visible[0] if visible else None
    )
    scope = view in ("home", "completed") and selected and not q
    status = request.args.get("status", "") if view in ("home", "completed") else ""
    if status not in ("Received", "Pending", ""):
        raise ValueError("Invalid status.")
    if view in ("received", "pending"):
        status = view.title()
    claims = [
        c
        for f in ([selected] if scope else visible)
        for c in f["claims"]
        if not c["deleted"]
        and (not status or status == c["status"])
        and (view != "overdue" or c["late"])
        and q in " ".join([c["name"], c["passport"], c["slip"], f["title"]]).casefold()
    ]
    if request.args.get("export") == "xlsx":
        return refund_reports.sheet(claims)
    docs = (
        rows(
            "SELECT id,name FROM refund_documents WHERE batch=? AND kind='Claim'",
            selected["id"],
        )
        if scope
        else []
    )
    history = (
        rows(
            """SELECT h.*,b.title,c.slip FROM refund_history h JOIN refund_batches b ON b.id=h.batch
      LEFT JOIN refund_claims c ON c.id=h.claim ORDER BY h.id DESC"""
        )
        if view == "history"
        else []
    )
    return render_template(
        "refunds/index.html",
        files=visible,
        selected=selected,
        claims=claims,
        scope=scope,
        removed=[f for f in files if f["deleted"]],
        deleted=[c for f in live for c in f["claims"] if c["deleted"]],
        view=view,
        status=status,
        summary=stats(all_rows),
        docs=docs,
        history=history,
        today=today().isoformat(),
        periods=sorted(
            {f["claim_date"][:n] for f in live for n in (4, 7)}, reverse=True
        ),
        period=period,
        q=request.args.get("q", ""),
    )


@bp.post("/purge/<any(file,row):kind>/<key>")
def purge(kind, key):
    if guard.role(g.actor) != "admin":
        return guard.fail("Administrator access required.", 403)
    if field("confirm") != "permanent":
        raise ValueError("Confirm permanent deletion first.")
    db = g.db
    if kind == "file":
        active(key, True)
        if rows("SELECT 1 FROM refund_cheques WHERE batch=?", key):
            raise ValueError("Files linked to historical payments cannot be erased.")
        db.execute(
            "DELETE FROM refund_tracking WHERE claim IN (SELECT id FROM refund_claims WHERE batch=?)",
            (key,),
        )
        for table in ("history", "lines", "documents", "claims", "file_state"):
            db.execute("DELETE FROM refund_" + table + " WHERE batch=?", (key,))
        db.execute("DELETE FROM refund_batches WHERE id=?", (key,))
    else:
        if not key.isdecimal():
            raise ValueError("Invalid claim number.")
        c = claim(int(key))
        if not c["deleted"]:
            raise ValueError("Move this claim to the recycle bin first.")
        db.execute("DELETE FROM refund_history WHERE claim=?", (key,))
        db.execute("DELETE FROM refund_tracking WHERE claim=?", (key,))
        db.execute("DELETE FROM refund_claims WHERE id=?", (key,))
        log(c["batch"], "Permanently removed one claim")
    return success("Permanently deleted")
