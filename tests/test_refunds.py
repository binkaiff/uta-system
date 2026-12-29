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
            db.execute("DELETE FROM sqlite_sequence WHERE name='refund_lines'")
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
        self.form("/refunds/mark", claim=["1", "2"], received="1")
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
            status=400,
        )
        self.count(1)
        self.assertNotIn("Duplicate", self.c.get("/refunds/").text)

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
            status=409,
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
