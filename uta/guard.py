import hashlib, hmac, json, re, secrets, time, zipfile, io
from datetime import timedelta, datetime
from pathlib import Path
from decimal import Decimal
from flask import request, g, session, jsonify, redirect, url_for
from argon2.exceptions import VerifyMismatchError
from PIL import Image, ImageOps
from . import storage as st
from werkzeug.exceptions import HTTPException


def money(value, default=0):
    if value is None or value == "":
        value = default
    s = str(value).strip()
    if s.startswith(".") or s.startswith("-."):
        s = s.replace(".", "0.", 1)
    if not re.fullmatch(
        r"-?(?:[0-9]{1,12}|[0-9]{1,3}(?:,[0-9]{3}){1,3})(?:\.[0-9]{1,2})?", s
    ):
        raise ValueError("Enter a valid amount with up to two decimal places.")
    return float(Decimal(s.replace(",", "")))


def pair(row):
    a, b = [money(row.get(k)) for k in ["in_payment", "out_payment"]]
    if a < 0 or b < 0 or (a == 0 and b == 0):
        raise ValueError("Use non-negative IN and OUT amounts with at least one positive amount.")
    if str(row.get("subject", "")).lstrip().startswith("="):
        raise ValueError("Use a text subject.")


def excel_ok(raw):
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        if (
            len(z.infolist()) > 1500
            or sum(x.file_size for x in z.infolist()) > 40000000
            or "xl/workbook.xml" not in z.namelist()
        ):
            raise ValueError("Invalid or oversized workbook.")


def decode_slip(file):
    # Derive the saved extension from decoded bytes, never from the client name.
    with Image.open(file.stream, formats=["PNG", "JPEG", "WEBP"]) as im:
        if im.width * im.height > 16000000:
            raise ValueError("Oversized image")
        fmt = im.format
        buf = io.BytesIO()
        ImageOps.exif_transpose(im).convert("RGB").save(buf, format=fmt, quality=94)
        return {"PNG": "png", "JPEG": "jpg", "WEBP": "webp"}[fmt], buf.getvalue()


def fail(message, status=400):
    return jsonify(success=False, message=message), status


def current(system):
    name = session.get(system + "_user")
    if not name:
        return None
    row = g.db.execute("SELECT role,epoch FROM users WHERE name=?", (name,)).fetchone()
    if (
        row
        and row["epoch"] == session.get(system + "_epoch")
        and system in st.ROLES[row["role"]]
    ):
        return name
    return None


def role(name):
    r = g.db.execute("SELECT role FROM users WHERE name=?", (name,)).fetchone()
    return r[0] if r else ""


def candidate_key(row):
    """A legacy workspace-specific password belongs to one account version."""
    return g.db.execute(
        "SELECT password FROM candidate_auth WHERE name=? AND epoch=?",
        (row["name"], row["epoch"]),
    ).fetchone()


def login():
    data = request.get_json(silent=True) or {}
    system = data.get("system", "accounts")
    name = str(data.get("username", "")).strip().lower()[:64]
    password = str(data.get("password", ""))
    ip = request.remote_addr or "unknown"
    now = int(time.time())
    db = g.db
    db.execute("BEGIN IMMEDIATE")
    db.execute("DELETE FROM attempts WHERE at<?", (now - 600,))
    if (
        db.execute(
            "SELECT count(*) FROM attempts WHERE ip=? AND username=?", (ip, name)
        ).fetchone()[0]
        >= 6
        or db.execute("SELECT count(*) FROM attempts WHERE ip=?", (ip,)).fetchone()[0]
        >= 40
    ):
        db.rollback()
        return fail("Too many attempts. Try again in 10 minutes.", 429)
    row = db.execute("SELECT * FROM users WHERE name=?", (name,)).fetchone()
    scoped = candidate_key(row) if row and system == "candidate" else None
    try:
        valid = (
            row
            and system in st.ROLES[row["role"]]
            and st.PH.verify((scoped or row)["password"], password)
        )
    except VerifyMismatchError:
        valid = False
    if not valid:
        db.execute("INSERT INTO attempts VALUES(?,?,?)", (ip, name, now))
        db.commit()
        return fail("Invalid credentials or workspace.", 401)
    db.execute("DELETE FROM attempts WHERE ip=? AND username=?", (ip, name))
    db.execute("INSERT INTO audit(actor,event) VALUES(?,?)", (name, "login " + system))
    db.commit()
    session[system + "_user"] = name
    session[system + "_epoch"] = row["epoch"]
    session["last_system"] = system
    return jsonify(
        success=True,
        redirect=url_for(
            "dashboard" if system == "accounts" else "candidate_dashboard"
        ),
    )


def revision():
    return g.db.execute("SELECT v FROM meta WHERE k='revision'").fetchone()[0]


def install(app, mod):
    app.config.update(
        SECRET_KEY=st.init(),
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=st.os.getenv("UTA_LOCAL_HTTP") != "1",
        PERMANENT_SESSION_LIFETIME=timedelta(hours=8),
        MAX_CONTENT_LENGTH=10 * 1024 * 1024,
    )

    @app.before_request
    def begin():
        ep = request.endpoint
        if ep in ("static", None):
            return
        g.db = st.connect()
        write = request.method not in ["GET", "HEAD", "OPTIONS"]
        if write:
            if not session.get("csrf") or not hmac.compare_digest(
                session["csrf"], request.headers.get("X-CSRF-Token", "")
            ):
                return fail("Refresh the page and try again.", 403)
            if request.is_json and not isinstance(request.get_json(silent=True), dict):
                return fail("Invalid form data")
        if "csrf" not in session:
            session["csrf"] = secrets.token_hex(32)
        if ep in ("index", "login_page", "login", "logout", "profile_photo"):
            return
        system = (
            "accounts"
            if ep == "open_candidate_from_accounts"
            else mod.get_request_system()
        )
        g.actor = current(system)
        if not g.actor:
            if write or request.path.startswith(("/api/", "/get_")):
                return fail("Please log in again.", 401)
            return redirect(url_for("login_page"))
        payload = request.get_json(silent=True) or {}
        for val in [
            (request.view_args or {}).get("month_name"),
            payload.get("month_name"),
            payload.get("target_month"),
        ]:
            if val and not st.month_ok(val):
                return fail("Invalid month.")
        if ep in (
            "delete_backup_month",
            "delete_month",
            "restore_backup_month",
            "backup_page",
            "activity","delete_activity","refunds.purge",
        ) or (ep == "save_records" and payload.get("import_mode") == "replace"):
            if role(g.actor) != "admin":
                return fail("Administrator access required.", 403)
        if ep in ("open_candidate_from_accounts", "render_document", "activity", "refunds.parse_scan"):
            return
        mutate = write and ep != "preview_excel_records"
        if system == "accounts":
            st.LOCK.acquire()
            g.outer = True
        db = g.db
        db.execute("BEGIN IMMEDIATE" if mutate else "BEGIN")
        if mutate:
            token = request.headers.get("Idempotency-Key", "")
            if not re.fullmatch("[a-zA-Z0-9_-]{12,100}", token):
                return fail("Missing submission ID. Refresh and retry.")
            raw = json.dumps(
                payload if request.is_json else request.form.to_dict(flat=not ep.startswith("refunds.")), sort_keys=True
            )
            digest = hashlib.sha256((request.method + request.path + raw).encode())
            for f in request.files.values():
                digest.update(f.read())
                f.seek(0)
            digest = digest.hexdigest()
            seen = db.execute(
                "SELECT digest,result FROM requests WHERE actor=? AND token=?",
                (g.actor, token),
            ).fetchone()
            if seen:
                if seen[0] != digest:
                    return fail("Submission changed. Refresh first.", 409)
                return jsonify(json.loads(seen[1]))
            if request.headers.get("X-UTA-Version") != revision():
                return fail(
                    "Records changed in another tab. Refresh before saving.", 409
                )
            st.snapshot()
            if (
                ep.startswith(("delete", "restore", "update", "end_month"))
                or request.method in ("PUT", "DELETE")
                or payload.get("import_mode") == "replace"
                or request.form.get("deposit_id")
                or ep in ("add_cheque_deposit_to_excel", "refunds.purge")
            ):
                st.snapshot("critical")
            g.pending = (token, digest)
        # Refunds use the same session, revision, audit and transaction as Accounts.
        if ep.startswith("refunds.") or ep == "delete_activity":
            return
        if system == "accounts":
            st.working_copy(mod, ep)
            if ep in ("delete_record_from_month", "update_record_in_month") and db.execute(
                "SELECT 1 FROM refund_account_links WHERE uid=?", (payload.get("record_id"),)
            ).fetchone():
                return fail("This entry is linked to a cleared refund.", 409)
            if ep == "delete_backup_month" and db.execute(
                "SELECT 1 FROM refund_account_links WHERE month=?", (payload.get("month_name"),)
            ).fetchone():
                return fail("This archived month contains refund income.", 409)
            if ep == "save_records":
                records = payload.get("records")
                if payload.get("import_mode") == "replace" and (
                    payload.get("source") != "excel_import"
                    or payload.get("import_opening_balance") is None
                ):
                    return fail(
                        "Replace requires a full workbook including its opening balance."
                    )
                if not isinstance(records, list) or not 1 <= len(records) <= 1000:
                    return fail("Choose 1–1000 records.")
                for index, row in enumerate(records, 1):
                    if not isinstance(row, dict):
                        return fail("Invalid record")
                    try:
                        pair(row)
                    except ValueError as exc:
                        return fail(f"Row {index}: {exc}")
                if payload.get("source") != "excel_import" and any(
                    mod._month_key_from_date(r.get("date")) != mod.get_active_month()
                    for r in records
                ):
                    return fail("All dates must match the active month.")
                if payload.get("import_opening_date") and mod._month_key_from_date(
                    payload["import_opening_date"]
                ) != mod._month_key_from_date(records[0].get("date")):
                    return fail("Opening date does not match the import month.")
                if payload.get("import_opening_balance") is not None:
                    money(payload["import_opening_balance"])
            elif ep == "update_record_in_month":
                try:
                    pair(payload)
                except ValueError as exc:
                    return fail(str(exc))
                if mod._month_key_from_date(payload.get("date")) != payload.get(
                    "month_name"
                ):
                    return fail("Date does not match this month.")
            elif ep == "create_month":
                money(payload.get("opening_balance"))
            elif ep == "save_cheque_deposit":
                if (
                    money(request.form.get("amount")) <= 0
                    or mod._month_key_from_date(request.form.get("date"))
                    != mod.get_active_month()
                ):
                    return fail("Enter a positive amount and an active-month date.")
                key = request.form.get("deposit_id")
                if (
                    key
                    and mod.load_cheque_deposits().get(key, {}).get("month")
                    != mod.get_active_month()
                ):
                    return fail("Refresh the deposit list.", 409)

    @app.after_request
    def finish(res):
        res.headers.update(
            {
                "X-Content-Type-Options": "nosniff",
                "X-Frame-Options": "SAMEORIGIN",
                "Referrer-Policy": "same-origin",
                "Content-Security-Policy": "base-uri 'self'; object-src 'none'; frame-ancestors 'self'; form-action 'self'",
            }
        )
        if request.endpoint == "static":
            return res
        res.headers["Cache-Control"] = "no-store"
        if res.status_code >= 500:
            res.set_data(
                json.dumps(
                    {
                        "success": False,
                        "message": "Operation failed. Refresh and check the activity history before retrying.",
                    }
                )
            )
            res.mimetype = "application/json"
            return res
        if (
            g.get("pending")
            and res.is_json
            and res.status_code < 300
            and res.get_json().get("success")
        ):
            db = g.db
            if g.get("tmp"):
                st.persist(db, Path(g.tmp.name), g.original)
            else:
                db.execute("UPDATE meta SET v=CAST(v AS INTEGER)+1 WHERE k='revision'")
            token, digest = g.pending
            db.execute(
                "DELETE FROM requests WHERE at<?", (int(time.time()) - 86400 * 7,)
            )
            db.execute(
                "INSERT INTO requests VALUES(?,?,?,?,?)",
                (g.actor, token, digest, res.get_data(as_text=True), int(time.time())),
            )
            if request.endpoint != "delete_activity":
                db.execute("INSERT INTO audit(actor,event,detail) VALUES(?,?,?)",
                           (g.actor, request.endpoint, request.path))
            res.headers["X-UTA-Version"] = revision()
            db.commit()
        return res

    @app.teardown_request
    def close(exc):
        try:
            if g.get("db"):
                g.db.close()
            if g.get("tmp"):
                g.tmp.cleanup()
        finally:

            if g.pop("outer", False):
                st.LOCK.release()

    @app.errorhandler(413)
    def too_large(err):
        return fail("Upload must be under 10 MB.", 413)

    @app.errorhandler(ValueError)
    def invalid(err):
        return fail(
            "Invalid input. Check the date, amount (up to two decimals) and required fields."
        )

    app.jinja_env.globals["uta_version"] = revision
