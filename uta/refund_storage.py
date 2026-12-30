"""Refund data lives in the same private, snapshot-backed SQLite database."""

from datetime import datetime, timezone, timedelta, date
from collections import defaultdict, Counter
from flask import g


def today():
    return datetime.now(timezone(timedelta(hours=5, minutes=30))).date()


def allow_repeat_uploads(db):
    # SQLite cannot drop UNIQUE autoindexes. Preserve all child references and IDs.
    tables = ("refund_documents", "refund_claims")

    def legacy(name):
        return any(idx[3] == "u" for idx in db.execute(f"PRAGMA index_list({name})"))

    if not any(map(legacy, tables)):
        return
    if db.in_transaction:
        raise RuntimeError("Initialize outside an open transaction")
    db.execute("PRAGMA foreign_keys=OFF")
    try:
        db.execute("BEGIN IMMEDIATE")
        for name in tables:
            if not legacy(name):
                continue
            schema = db.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (name,)
            ).fetchone()[0]
            if schema.count("UNIQUE") != 1 or "id INTEGER PRIMARY KEY," not in schema:
                raise RuntimeError("Unexpected legacy schema for " + name)
            rebuild = (
                schema.replace(name, name + "_v6", 1)
                .replace(" UNIQUE", "")
                .replace(
                    "id INTEGER PRIMARY KEY,", "id INTEGER PRIMARY KEY AUTOINCREMENT,"
                )
            )
            db.execute(rebuild)
            db.execute(f"INSERT INTO {name}_v6 SELECT * FROM {name}")
            db.execute(f"DROP TABLE {name}")
            db.execute(f"ALTER TABLE {name}_v6 RENAME TO {name}")
        if db.execute("PRAGMA foreign_key_check").fetchone():
            raise RuntimeError("Refund migration failed reference checks")
        db.commit()
    finally:
        if db.in_transaction:
            db.rollback()
        db.execute("PRAGMA foreign_keys=ON")


def initialize(db):
    db.executescript("""
    CREATE TABLE IF NOT EXISTS refund_batches(
        id TEXT PRIMARY KEY, title TEXT NOT NULL, claim_date TEXT NOT NULL, actor TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS refund_documents(
        id INTEGER PRIMARY KEY AUTOINCREMENT, batch TEXT REFERENCES refund_batches, kind TEXT, name TEXT,
        digest TEXT NOT NULL, content BLOB NOT NULL);
    CREATE TABLE IF NOT EXISTS refund_claims(
        id INTEGER PRIMARY KEY AUTOINCREMENT, batch TEXT REFERENCES refund_batches, slip TEXT NOT NULL,
        name TEXT NOT NULL, passport TEXT NOT NULL, nic TEXT, dob TEXT, departure TEXT,
        job TEXT, approval TEXT, expected INTEGER, rejection TEXT DEFAULT '');
    CREATE TABLE IF NOT EXISTS refund_lines(
        id INTEGER PRIMARY KEY AUTOINCREMENT, batch TEXT REFERENCES refund_batches,
        doc INTEGER REFERENCES refund_documents, slip TEXT NOT NULL, passport TEXT, amount INTEGER,
        name TEXT, deposit INTEGER);
    CREATE INDEX IF NOT EXISTS refund_slips ON refund_lines(batch,slip);
    CREATE TABLE IF NOT EXISTS refund_cheques(
        id INTEGER PRIMARY KEY, batch TEXT REFERENCES refund_batches, doc INTEGER REFERENCES refund_documents,
        number TEXT UNIQUE NOT NULL, voucher TEXT, issued TEXT, amount INTEGER NOT NULL,
        deductions INTEGER NOT NULL, stamp INTEGER NOT NULL, cleared TEXT);
    CREATE TABLE IF NOT EXISTS refund_allocations(
        claim INTEGER PRIMARY KEY REFERENCES refund_claims, cheque INTEGER REFERENCES refund_cheques,
        gross INTEGER NOT NULL);
    CREATE TABLE IF NOT EXISTS refund_account_links(
        cheque INTEGER PRIMARY KEY REFERENCES refund_cheques, month TEXT, uid TEXT UNIQUE NOT NULL,
        actor TEXT NOT NULL, posted TEXT);
    CREATE TABLE IF NOT EXISTS refund_file_state(
        batch TEXT PRIMARY KEY REFERENCES refund_batches, deleted TEXT, notes TEXT DEFAULT '');
    CREATE TABLE IF NOT EXISTS refund_tracking(
        claim INTEGER PRIMARY KEY REFERENCES refund_claims, received TEXT, remarks TEXT DEFAULT '', deleted TEXT);
    CREATE TABLE IF NOT EXISTS refund_history(
        id INTEGER PRIMARY KEY, batch TEXT, claim INTEGER, actor TEXT, action TEXT,
        at TEXT DEFAULT(datetime('now','+330 minutes')));
    CREATE INDEX IF NOT EXISTS refund_events ON refund_history(batch,id);
    """)
    allow_repeat_uploads(db)
    db.execute("CREATE INDEX IF NOT EXISTS refund_claim_batch ON refund_claims(batch)")
    db.execute("CREATE INDEX IF NOT EXISTS refund_doc_batch ON refund_documents(batch)")


def rows(sql, *params):
    return [dict(r) for r in g.db.execute(sql, params)]


# Preserve earlier cleared allocations. A rejected claim is excluded from open counts.
SOURCE = """
FROM refund_claims c JOIN refund_batches b ON b.id=c.batch
LEFT JOIN refund_file_state f ON f.batch=b.id
LEFT JOIN refund_tracking t ON t.claim=c.id
LEFT JOIN refund_allocations a ON a.claim=c.id
LEFT JOIN refund_cheques h ON a.cheque=h.id
"""


def refund_pending_count():
    return g.db.execute("SELECT count(*) " + SOURCE + """
    WHERE f.deleted IS NULL AND t.deleted IS NULL AND coalesce(c.rejection,'')=''
    AND coalesce(t.received,h.cleared,'')=''""").fetchone()[0]


def log(b, action, claim=None):
    g.db.execute(
        "INSERT INTO refund_history(batch,actor,action,claim) VALUES(?,?,?,?)",
        (b, g.actor, action, claim),
    )


def register():
    files = rows(
        """SELECT b.*,f.deleted,f.notes FROM refund_batches b
      LEFT JOIN refund_file_state f ON f.batch=b.id ORDER BY b.claim_date DESC,b.rowid DESC"""
    )
    grouped = defaultdict(list)
    now = today()
    for c in rows(
        """SELECT c.id,c.batch,c.name,c.passport,c.slip,c.rejection,b.title,b.claim_date,
        t.remarks,t.deleted,coalesce(t.received,h.cleared) received,a.cheque locked """
        + SOURCE
        + " ORDER BY c.id"
    ):
        c["days"] = (now - date.fromisoformat(c["claim_date"])).days
        c["status"] = (
            "Rejected" if c["rejection"] else "Received" if c["received"] else "Pending"
        )
        c["late"] = c["status"] == "Pending" and c["days"] > 30
        grouped[c["batch"]].append(c)
    for f in files:
        f["claims"] = grouped[f["id"]]
        f.update(stats([c for c in f["claims"] if not c["deleted"]]))
    return files


def stats(claims):
    counts = Counter(c["status"] for c in claims)
    n = counts["Received"] + counts["Pending"]
    return dict(
        total=n,
        paid=counts["Received"],
        pending=counts["Pending"],
        overdue=sum(c["late"] for c in claims),
        rate=round(100 * counts["Received"] / n) if n else 0,
        complete=n > 0 and not counts["Pending"],
    )
