"""Refund data lives in the same private, snapshot-backed SQLite database."""

from datetime import datetime, timezone, timedelta, date
from collections import defaultdict, Counter
from flask import g

STATES = ("Pending", "Listed", "Cheque received", "Received", "Review", "Rejected")


def today():
    return datetime.now(timezone(timedelta(hours=5, minutes=30))).date()


def initialize(db):
    db.executescript("""
    CREATE TABLE IF NOT EXISTS refund_batches(
        id TEXT PRIMARY KEY, title TEXT NOT NULL, claim_date TEXT NOT NULL, actor TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS refund_documents(
        id INTEGER PRIMARY KEY, batch TEXT REFERENCES refund_batches, kind TEXT, name TEXT,
        digest TEXT NOT NULL UNIQUE, content BLOB NOT NULL);
    CREATE TABLE IF NOT EXISTS refund_claims(
        id INTEGER PRIMARY KEY, batch TEXT REFERENCES refund_batches, slip TEXT UNIQUE NOT NULL,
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
    """)


def rows(sql, *params):
    return [dict(r) for r in g.db.execute(sql, params)]


def overview(batch=None):
    def get(table, fields="*"):
        sql = "SELECT " + fields + " FROM refund_" + table
        if batch:
            return rows(
                sql + " WHERE " + ("id" if table == "batches" else "batch") + "=?",
                batch,
            )
        return rows(sql)

    batches = {b["id"]: b for b in get("batches")}
    claims = get("claims")
    lines = get("lines")
    cheques = get("cheques")
    groups = defaultdict(list)
    for r in lines:
        groups[r["batch"], r["slip"]].append(r)
    allocations = {a["claim"]: a for a in rows("SELECT * FROM refund_allocations")}
    linked = {a["cheque"]: a for a in rows("SELECT * FROM refund_account_links")}
    by_id = {ch["id"]: ch for ch in cheques}
    owners = {
        r["slip"]: r["batch"] for r in rows("SELECT slip,batch FROM refund_claims")
    }
    for ch in cheques:
        ch["link"] = linked.get(ch["id"])
    for line in lines:
        line["owner"] = owners.get(line["slip"])
        line["unmatched"] = line["owner"] != line["batch"]
    for c in claims:
        b = batches[c["batch"]]
        hits = groups[c["batch"], c["slip"]]
        c.update(
            title=b["title"],
            claim_date=b["claim_date"],
            days=(today() - date.fromisoformat(b["claim_date"])).days,
            reason="",
            gross=None,
            cheque=None,
        )
        if c["rejection"]:
            state = "Rejected"
            c["reason"] = c["rejection"]
        elif not hits:
            state = "Pending"
        elif len(hits) > 1:
            state = "Review"
            c["reason"] = "Duplicate statement slip"
        elif not c["passport"] or c["passport"] != hits[0]["passport"]:
            state = "Review"
            c["reason"] = "Check passport"
        elif not hits[0]["amount"] or (
            c["expected"] is not None and c["expected"] != hits[0]["amount"]
        ):
            state = "Review"
            c["reason"] = "Verify amount"
        else:
            c["gross"] = hits[0]["amount"]
            state = "Listed"
        if c["id"] in allocations:
            ch = by_id[allocations[c["id"]]["cheque"]]
            c["cheque"] = ch["number"]
            state = "Received" if ch["cleared"] else "Cheque received"
        c["status"] = state
    locked = {(c["batch"], c["slip"]) for c in claims if c["cheque"]}
    for line in lines:
        line["locked"] = (line["batch"], line["slip"]) in locked
    return dict(batches=batches, claims=claims, lines=lines, cheques=cheques)


def totals(claims, cheques):
    counts = Counter(c["status"] for c in claims)
    active = [c for c in claims if c["status"] != "Rejected"]
    outstanding = [c for c in active if c["status"] != "Received"]
    return dict(
        counts=counts,
        total=len(claims),
        rate=round(100 * counts["Received"] / len(claims), 1) if claims else 0,
        expected=sum(c["expected"] or 0 for c in active),
        unknown=sum(c["expected"] is None for c in active),
        outstanding=sum(c["expected"] or 0 for c in outstanding),
        cleared=sum(ch["amount"] for ch in cheques if ch["cleared"]),
        recorded=sum(ch["amount"] for ch in cheques),
        charges=sum(ch["deductions"] + ch["stamp"] for ch in cheques),
        stamp=sum(ch["stamp"] for ch in cheques),
        deductions=sum(ch["deductions"] for ch in cheques),
    )
