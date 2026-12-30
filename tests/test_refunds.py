from tests import test_system as suite
from io import BytesIO
import unittest
from reportlab.pdfgen.canvas import Canvas
from openpyxl import load_workbook
from uta.refund_storage import today
from uta import storage


def pdf(text):
    buf = BytesIO()
    c = Canvas(buf)
    c.setFont("Helvetica", 8)
    c.drawString(10, 700, text)
    c.save()
    buf.seek(0)
    return buf, "sample.pdf"


class Refunds(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        suite.Test.setUpClass()

    def setUp(self):
        with storage.closing(storage.connect()) as db:
            for name in (
                "tracking",
                "file_state",
                "history",
                "account_links",
                "allocations",
                "cheques",
                "lines",
                "claims",
                "documents",
                "batches",
            ):
                db.execute("DELETE FROM refund_" + name)
            db.execute(
                "DELETE FROM sqlite_sequence WHERE name IN ('refund_lines','refund_claims','refund_documents')"
            )
        self.t = suite.Test()
        self.t.setUp()
        self.c = self.t.c
        self.day = today().isoformat()

    def form(self, path, status=200, **fields):
        return self.t.send(path, fields, status=status, form=True).json

    def batch(self):
        self.url = self.form(
            "/refunds/create",
            title="October",
            claim_date="2025-10-01",
            rows="90000001 | DEMO A | N0000001\n90000002 | DEMO B | N0000002",
        )["redirect"]

    def count(self, n):
        page = self.c.get("/dashboard")
        self.assertIn(f"Pending Refunds<strong>{n}</strong>", page.text)
        self.assertEqual(self.c.get("/refunds/pending").text.count('class="tick"'), n)

    def test_flow(self):
        self.batch()
        self.count(2)
        self.form("/refunds/mark", claim="1", received="1")
        self.form("/refunds/mark", claim="2", received="1")
        self.count(0)
        self.assertIn("October", self.c.get("/refunds/completed").text)
        self.assertIn(self.day, self.c.get("/refunds/received").text)
        self.form("/refunds/mark", claim="1", received="0")
        self.count(1)
        self.assertIn("Returned to pending", self.c.get("/refunds/history").text)
        self.assertIn("DEMO A", self.c.get("/refunds/overdue").text)

    def test_reports(self):
        self.batch()
        self.form(
            "/refunds/row/1/edit",
            name="=1+2",
            passport="N0000001",
            slip="90000001",
            remarks="checked",
        )
        book = load_workbook(
            BytesIO(
                self.c.get(
                    "/refunds/pending?period=2025-10&q=N0000001&export=xlsx"
                ).data
            )
        )
        self.assertEqual(book.active.max_row, 2)
        self.assertEqual(book.active["C2"].data_type, "s")
        self.assertEqual(book.active["I2"].value, "checked")
        self.assertNotIn("DEMO B", self.c.get("/refunds/?period=2024").text)

    def test_import(self):
        line = "DEMO A N0000001 000000000001 01/01/1990 01/01/2020 90000001 DRIVER 11/12/2020"
        path = self.form(
            "/refunds/create", title="Import", claim_date=self.day, file=pdf(line)
        )["redirect"]
        self.assertIn("DEMO A", self.c.get(path).text)
        self.assertEqual(self.c.get(path + "document/1?page=0").mimetype, "image/png")
        self.assertTrue(self.c.get(path + "document/1").data.startswith(b"%PDF"))
        self.form(
            "/refunds/create",
            title="Duplicate",
            claim_date=self.day,
            rows="90000003 | DEMO C | N0000003\n90000001 | ABC | N0000001",
        )
        self.count(3)
        self.assertIn("Duplicate", self.c.get("/refunds/").text)

    def test_permissions(self):
        self.assertEqual(self.c.post("/refunds/create").status_code, 403)
        self.t.send("/logout?system=accounts")
        self.t.login("staff", "candidate")
        self.assertEqual(self.c.get("/refunds/").status_code, 302)
        self.form("/refunds/create", status=401)

    def test_snapshot(self):
        import manage

        self.batch()
        before = storage.snapshot("refund-test")
        self.form("/refunds/mark", claim="1", received="1")
        self.count(1)
        manage.restore(before)
        suite.a.app.secret_key = storage.init()
        self.t.refresh()
        self.t.login()
        self.count(2)

    def test_bin(self):
        self.batch()
        self.form(
            self.url + "file/edit", title="New title", claim_date=self.day, notes="Note"
        )
        self.form("/refunds/row/2/delete")
        self.count(1)
        self.form(self.url + "file/delete")
        self.count(0)
        self.assertIn("New title", self.c.get("/refunds/bin").text)
        self.form(self.url + "file/restore")
        self.count(1)
        self.form("/refunds/row/2/restore")
        self.count(2)

    def test_atomic(self):
        self.batch()
        self.form("/refunds/mark", claim=["1", "99"], received="1", status=400)
        self.count(2)
        self.form(
            "/refunds/row/1/edit",
            slip="90000002",
            name="DEMO A",
            passport="N0000001",
        )
        self.count(2)

    def test_legacy(self):
        self.batch()
        with storage.closing(storage.connect()) as db:
            db.execute(
                "INSERT INTO refund_cheques(id,batch,number,amount,deductions,stamp,cleared) SELECT 1,id,'LEGACY',100,0,0,'2025-11-01' FROM refund_batches"
            )
            db.execute("INSERT INTO refund_allocations VALUES(1,1,100)")
        storage.init()
        self.count(1)
        self.form("/refunds/mark", claim="1", received="0", status=400)
        self.form(self.url + "file/delete", status=400)
        self.count(1)

    def test_repeat_and_purge(self):
        doc = pdf("demo")[0].getvalue()

        def create():
            return self.form(
                "/refunds/create",
                title="File",
                claim_date=self.day,
                file=(BytesIO(doc), "doc.pdf"),
                rows="90000001 | DEMO A | N0000001",
            )["redirect"]

        path = create()
        self.assertNotIn('class="pick"', self.c.get(path).text)
        purge = "/refunds/purge/file/" + path.split("/")[-2]
        self.form(purge, confirm="permanent", status=400)
        self.form(path + "file/delete")
        second = create()
        self.form(purge, status=400)
        self.form(purge, confirm="permanent")
        self.count(1)
        self.assertEqual(self.c.get(second + "document/2").data, doc)
        self.form("/refunds/row/2/delete")
        self.form("/refunds/purge/row/2", confirm="permanent")
        self.count(0)
        with storage.closing(storage.connect()) as db:
            self.assertEqual(
                db.execute("SELECT count(*) FROM refund_claims").fetchone()[0], 0
            )
            self.assertFalse(db.execute("PRAGMA foreign_key_check").fetchall())

    def test_activity_controls(self):
        self.batch()
        with storage.closing(storage.connect()) as db:
            db.executemany(
                "INSERT INTO audit(actor,event) VALUES('demo','test')", [()] * 305
            )
            n, last = db.execute("SELECT count(*),max(id) FROM audit").fetchone()
        url = "/activity/delete"
        self.t.send(url, {"ids": [last]}, status=400)
        self.t.send(url, {"ids": [last, last - 1], "confirm": "delete"})
        self.t.send(
            url,
            {"all": True, "total": n, "latest": last, "confirm": "delete"},
            status=409,
        )
        r = self.t.send(
            url, {"all": True, "total": n - 2, "latest": last - 2, "confirm": "delete"}
        )
        self.assertEqual(r.json["removed"], n - 2)
        self.assertIn("No activity yet", self.c.get("/activity").text)
        self.count(2)
        self.t.send("/logout?system=accounts")
        storage.user("clerk", "accounts", suite.pw)
        self.t.login("clerk")
        self.t.send(url, {"confirm": "delete", "ids": [1]}, status=403)
        self.form("/refunds/purge/row/1", confirm="permanent", status=403)

    def test_upgrade_repeat(self):
        import sqlite3
        from uta.refund_storage import initialize

        with storage.closing(sqlite3.connect(":memory:", isolation_level=None)) as db:
            db.executescript("""
                PRAGMA foreign_keys=ON;
                CREATE TABLE refund_batches(id TEXT PRIMARY KEY,title TEXT,claim_date TEXT,actor TEXT);
                CREATE TABLE refund_claims(id INTEGER PRIMARY KEY, batch TEXT REFERENCES refund_batches,slip TEXT UNIQUE NOT NULL);
                CREATE TABLE refund_documents(id INTEGER PRIMARY KEY, batch TEXT REFERENCES refund_batches,digest TEXT UNIQUE NOT NULL,content BLOB);
                CREATE TABLE refund_tracking(claim INTEGER PRIMARY KEY REFERENCES refund_claims,received TEXT,remarks TEXT,deleted TEXT);
                INSERT INTO refund_batches VALUES('a','demo','2026-01-01','admin');
                INSERT INTO refund_claims VALUES(9,'a','11');
                INSERT INTO refund_tracking VALUES(9,'2026-01-02','ok',NULL);
                INSERT INTO refund_documents VALUES(4,'a','xyz',X'AB');
            """)
            initialize(db)
            initialize(db)
            db.execute("INSERT INTO refund_claims(batch,slip) VALUES('a','11')")
            db.execute("INSERT INTO refund_documents(batch,digest) VALUES('a','xyz')")
            self.assertEqual(
                db.execute(
                    "SELECT received FROM refund_tracking JOIN refund_claims ON claim=id"
                ).fetchone()[0],
                "2026-01-02",
            )
            self.assertEqual(
                db.execute(
                    "SELECT hex(content) FROM refund_documents WHERE id=4"
                ).fetchone()[0],
                "AB",
            )
            self.assertFalse(db.execute("PRAGMA foreign_key_check").fetchall())
