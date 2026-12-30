"""SQLite is authoritative. Excel routines operate on a private disposable working set."""

import json, os, re, sqlite3, tempfile, secrets, time, threading, shutil
from pathlib import Path
from datetime import datetime, timezone, timedelta
from contextlib import closing
from dotenv import load_dotenv
from argon2 import PasswordHasher
from flask import g, request

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")
HOME = Path(os.getenv("UTA_DATA_DIR", ROOT / "private")).expanduser().resolve()
HOME.mkdir(parents=True, exist_ok=True, mode=0o700)
DB = HOME / "uta.sqlite3"
BACKUPS = HOME / "snapshots"
BACKUPS.mkdir(exist_ok=True, mode=0o700)
PH = PasswordHasher()
LOCK = threading.RLock()
ROLES = {
    "admin": {"accounts", "candidate"},
    "accounts": {"accounts"},
    "candidate": {"candidate"},
    "both": {"accounts", "candidate"},
}


def connect():
    db = sqlite3.connect(DB, timeout=25, isolation_level=None)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    return db


def init():
    with closing(connect()) as db:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS users(name TEXT PRIMARY KEY, role TEXT, password TEXT, epoch TEXT);
        CREATE TABLE IF NOT EXISTS candidate_auth(name TEXT PRIMARY KEY, epoch TEXT NOT NULL, password TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS files(path TEXT PRIMARY KEY, content BLOB);
        CREATE TABLE IF NOT EXISTS docs(kind TEXT,id INTEGER,number TEXT COLLATE NOCASE,data TEXT, PRIMARY KEY(kind,id), UNIQUE(kind,number));
        CREATE TABLE IF NOT EXISTS audit(id INTEGER PRIMARY KEY,at TEXT DEFAULT CURRENT_TIMESTAMP,actor TEXT,event TEXT,detail TEXT);
        CREATE TABLE IF NOT EXISTS attempts(ip TEXT,username TEXT,at INTEGER);
        CREATE TABLE IF NOT EXISTS requests(actor TEXT,token TEXT,digest TEXT,result TEXT,at INTEGER,PRIMARY KEY(actor,token));
        CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY,v TEXT);
        INSERT OR IGNORE INTO meta VALUES('revision','0');
        """)
        db.execute(
            "INSERT OR IGNORE INTO meta VALUES('secret',?)",
            (secrets.token_urlsafe(48),),
        )
        os.chmod(DB, 0o600)
        from .refund_storage import initialize
        initialize(db)
        from . import signatures
        signatures.seed(db)
        return db.execute("SELECT v FROM meta WHERE k='secret'").fetchone()[0]


def user(name, role, password):
    if (
        not re.fullmatch("[a-z0-9_.-]{1,40}", name)
        or role not in ROLES
        or len(password) < 12
    ):
        raise ValueError(
            "Use a lowercase username, a valid role and at least 12 password characters."
        )
    with closing(connect()) as db:
        db.execute(
            "INSERT OR REPLACE INTO users VALUES(?,?,?,?)",
            (name, role, PH.hash(password), secrets.token_hex(12)),
        )


def snapshot(reason="daily"):
    day = datetime.now(timezone(timedelta(hours=5, minutes=30))).strftime("%Y%m%d")
    name = (
        day + "-daily"
        if reason == "daily"
        else datetime.now().strftime("%Y%m%d-%H%M%S-%f") + "-" + reason
    )
    dest = BACKUPS / (name + ".sqlite3")
    if dest.exists():
        return dest
    tmp = BACKUPS / (secrets.token_hex(12) + ".tmp")
    try:
        with closing(connect()) as src, closing(sqlite3.connect(tmp)) as out:
            src.backup(out)
            if out.execute("pragma quick_check").fetchone()[0] != "ok":
                raise RuntimeError("Backup verification failed")
        os.chmod(tmp, 0o600)
        os.replace(tmp, dest)
        for pattern, count in [("*-daily.sqlite3", 30), ("*-critical.sqlite3", 15)]:
            for old in sorted(BACKUPS.glob(pattern))[:-count]:
                old.unlink(missing_ok=True)
        return dest
    finally:
        tmp.unlink(missing_ok=True)


def docs(kind):
    return [
        json.loads(r[0])
        for r in g.db.execute("SELECT data FROM docs WHERE kind=? ORDER BY id", (kind,))
    ]


def store_docs(db, kind, rows):
    key = "invoiceNo" if kind == "invoice" else "slipNo"
    if not isinstance(rows, list):
        raise ValueError("Invalid candidate list")
    original = {
        row[0]: row[1]
        for row in db.execute("SELECT id,data FROM docs WHERE kind=?", (kind,))
    }
    ids = set()
    for row in rows:
        number = str(row[key]).strip()
        if not number:
            raise ValueError("Missing document number")
        rid = int(row["id"])
        if rid in ids or not 0 < rid < 2**53:
            raise ValueError("Duplicate or invalid document ID")
        ids.add(rid)
        data = json.dumps(row, allow_nan=False)
        if original.get(rid) != data:
            db.execute(
                "INSERT INTO docs VALUES(?,?,?,?) ON CONFLICT(kind,id) DO UPDATE SET number=excluded.number,data=excluded.data",
                (kind, rid, number, data),
            )
    db.executemany(
        "DELETE FROM docs WHERE kind=? AND id=?",
        [(kind, i) for i in original.keys() - ids],
    )


def month_ok(key):
    try:
        return datetime.strptime(key, "%B_%Y").strftime("%B_%Y") == key
    except (TypeError, ValueError):
        return False


def bind(mod, root):
    for name, rel in dict(
        EXCEL_DIR="excel_sheets",
        CHEQUE_UPLOAD_DIR="cheque_slips",
        BACKUP_DIR="backups",
        DELETED_MONTHS_DIR="backups/deleted_months",
        MONTHS_FILE="months_data.json",
        CHEQUE_DEPOSITS_FILE="cheque_deposits.json",
        BACKUP_MONTHS_FILE="backups/backup_months.json",
    ).items():
        path = root / rel
        if not rel.endswith(".json"):
            path.mkdir(parents=True, exist_ok=True)
        setattr(mod, name, str(path))


def working_copy(mod, ep):
    read_month = ep in ("enter_records", "dashboard", "get_stats", "get_next_reference", "get_month_stats")
    g.tmp = tempfile.TemporaryDirectory(dir=None if read_month else HOME)
    root = Path(g.tmp.name).resolve()
    bind(mod, root)
    g.original = {}
    query = "SELECT path,content FROM files"
    params = ()
    if read_month:
        meta = g.db.execute("SELECT content FROM files WHERE path='months_data.json'").fetchone()
        months = json.loads(meta[0]) if meta else {}
        active = next((name for name, info in months.items() if info.get("status")=="active"), None)
        month = (request.view_args or {}).get("month_name", active)
        query += " WHERE path='months_data.json' OR path=?"
        params = (f"excel_sheets/{month}.xlsx",)
    elif ep not in (
        "delete_record_from_month",
        "update_record_in_month",
        "cheque_deposit_image",
        "cheque_deposit_pdf",
        "delete_cheque_deposit",
        "save_cheque_deposit",
    ):
        query += " WHERE path NOT LIKE 'cheque_slips/%'"
    for path, content in g.db.execute(query,params):
        p = root / path
        if not p.resolve().is_relative_to(root):
            raise ValueError("Invalid storage path")
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(content)
        g.original[path] = p.stat().st_mtime_ns


def persist(db, root, original):
    pending = set(original)
    for p in root.rglob("*"):
        if not p.is_file():
            continue
        rel = p.relative_to(root).as_posix()
        pending.discard(rel)
        if original.get(rel) != p.stat().st_mtime_ns:
            db.execute(
                "INSERT OR REPLACE INTO files VALUES(?,?)", (rel, p.read_bytes())
            )
    db.executemany("DELETE FROM files WHERE path=?", [(r,) for r in pending])
    db.execute("UPDATE meta SET v=CAST(v AS INTEGER)+1 WHERE k='revision'")


def migrate(mod, source):
    """Import into an empty business database only. The source is read-only."""
    source = Path(source).expanduser().resolve(strict=True)
    if not source.is_dir() or not any(
        (source / f).is_file()
        for f in (
            "months_data.json",
            "candidate_data/invoices.json",
            "candidate_data/salary_slips.json",
            "cheque_deposits.json",
        )
    ):
        raise ValueError("Select the previous project directory with data files")
    with closing(connect()) as db, tempfile.TemporaryDirectory(dir=HOME) as temp:
        db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT 1 FROM files UNION ALL SELECT 1 FROM docs").fetchone():
            raise ValueError("Migration requires an empty business database")
        snapshot("before-import")
        root = Path(temp)
        bind(mod, root)
        for pattern in [
            "months_data.json",
            "cheque_deposits.json",
            "excel_sheets/*.xlsx",
            "cheque_slips/*",
            "backups/backup_months.json",
            "backups/deleted_months/*.xlsx",
        ]:
            for p in source.glob(pattern):
                if not p.is_file() or p.name.startswith((".", "~$")):
                    continue
                if not p.resolve().is_relative_to(source):
                    raise ValueError("Invalid source file")
                shutil.copyfile(p, root / p.relative_to(source))
        months = mod.load_months_data()
        deleted = mod.load_backup_months()
        if not isinstance(months, dict) or not isinstance(deleted, dict):
            raise ValueError("Invalid month data")
        if any(f.stem not in months for f in (root / "excel_sheets").glob("*.xlsx")):
            raise ValueError(
                "Unlisted workbook. Check months_data.json before importing."
            )
        if sum(v["status"] == "active" for v in months.values()) > 1:
            raise ValueError("Multiple active months")
        for mapping, folder in [
            (months, "excel_sheets"),
            (deleted, "backups/deleted_months"),
        ]:
            for name, info in mapping.items():
                if not month_ok(name):
                    raise ValueError("Invalid month")
                file = root / folder / (name + ".xlsx")
                wb = mod.load_workbook(file)
                ws = wb.active
                mod.remove_cheque_section(ws)
                mod.recalculate_and_sort_sheet(ws)
                info["opening_balance"] = ws.cell(2, 7).value
                info["filename"] = "excel_sheets/" + name + ".xlsx"
                if mapping is deleted:
                    info["backup_filename"] = str(file.relative_to(root))
                wb.save(file)
                wb.close()
        mod.save_months_data(months)
        mod.save_backup_months(deleted)
        for item in mod.load_cheque_deposits().values():
            filename = item.get("image_filename", "")
            if filename and (
                Path(filename).name != filename or not mod.cheque_file_allowed(filename)
            ):
                raise ValueError("Invalid cheque image name")
            if item.get("month") and not month_ok(item["month"]):
                raise ValueError("Invalid cheque month")
        for name in months:
            mod.sync_cheque_deposits_to_excel(
                name, include_all=months[name]["status"] == "closed"
            )
        for kind, path in [("invoice", "invoices"), ("salary", "salary_slips")]:
            p = source / "candidate_data" / (path + ".json")
            if p.is_file():
                store_docs(db, kind, json.loads(p.read_text(encoding="utf-8-sig")))
        persist(db, root, {})
        db.execute("INSERT INTO audit(actor,event) VALUES('cli','migration')")
        db.commit()
        (HOME / "profiles").mkdir(exist_ok=True)
        for name in mod.USER_PROFILES:
            image = source / "static" / (name + ".png")
            if image.is_file() and image.resolve().is_relative_to(source):
                shutil.copyfile(image, HOME / "profiles" / image.name)
