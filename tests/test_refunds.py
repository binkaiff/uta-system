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
            title="Test",
            claim_date=self.day,
            expected="10000",
            rows="90000001 | DEMO A | N0000001 | 000000000001\n90000002 | DEMO B | N0000002",
        )["redirect"]
        self.form(self.url + "add/Statement", rows="90000001 | 10000 | N0000001")

    def test_flow(self):
        self.batch()
        self.t.send("/create_month", dict(creation_date=self.day, opening_balance=500))
        self.assertIn("Listed", self.c.get(self.url).text)
        self.form(
            self.url + "cheque",
            claim="1",
            number="DEMO",
            amount="9999",
            issued=self.day,
            file=pdf("bad"),
            status=400,
        )
        self.form(
            self.url + "cheque",
            claim="1",
            number="DEMO",
            amount="9750",
            deductions="200",
            stamp="50",
            issued=self.day,
            file=pdf("sample"),
        )
        self.form(self.url + "post/1", confirm="yes", status=400)
        self.form(self.url + "clear/1", cleared=self.day, confirm="yes")
        self.form(self.url + "post/1", confirm="yes")
        self.form(self.url + "post/1", confirm="yes", status=409)
        self.assertEqual(self.c.get("/get_stats").json["net_balance"], 10250)
        self.assertIn("Posted", self.c.get(self.url).text)
        self.form(self.url + "line/1", remove="yes", status=400)
        with storage.closing(storage.connect()) as db:
            self.assertEqual(
                db.execute(
                    "SELECT count(*) FROM audit WHERE event='refunds.post_income'"
                ).fetchone()[0],
                1,
            )

    def test_reports(self):
        self.batch()
        for page in ("", "reports", "pending"):
            self.assertEqual(self.c.get("/refunds/" + page).status_code, 200)
        wb = load_workbook(
            BytesIO(self.c.get("/refunds/reports?q=N0000001&export=xlsx").data)
        )
        self.assertEqual(wb.active.max_row, 2)
        self.assertEqual(wb.active["F2"].value, "Listed")
        for path in ("pending?export=letter", "reports?export=pdf"):
            self.assertTrue(self.c.get("/refunds/" + path).data.startswith(b"%PDF"))

    def test_import(self):
        line = "DEMO A N0000001 000000000001 01/01/1990 01/01/2020 90000001 DRIVER 11/12/2020"
        path = self.form(
            "/refunds/create", title="Import", claim_date=self.day, file=pdf(line)
        )["redirect"]
        self.assertIn("DEMO A", self.c.get(path).text)
        self.assertEqual(self.c.get(path + "document/1?page=0").mimetype, "image/png")
        self.form(
            path + "add/Statement",
            file=pdf("90000001 01/01/2020 DEMO 15,000.00 10,000.00 N0000001"),
        )
        self.assertIn("10,000.00", self.c.get(path).text)
        self.form(path + "add/Statement", rows="90000001 | 10000 | N0000001")
        self.assertIn("Duplicate statement slip", self.c.get(path).text)
        self.form(
            "/refunds/create",
            title="Duplicate",
            claim_date=self.day,
            rows="90000001 | ABC | N0000001",
            status=400,
        )
        with storage.closing(storage.connect()) as db:
            self.assertEqual(
                db.execute("SELECT count(*) FROM refund_batches").fetchone()[0], 1
            )

    def test_permissions(self):
        self.assertEqual(self.c.post("/refunds/create").status_code, 403)
        self.t.send("/logout?system=accounts")
        self.t.login("staff", "candidate")
        self.assertEqual(self.c.get("/refunds/").status_code, 302)
        self.form("/refunds/create", status=401)

    def test_snapshot(self):
        import manage

        self.batch()
        self.form(self.url + "add/Statement", file=pdf("Sample proof"))
        before = storage.snapshot("refund-test")
        self.form(
            self.url + "claim/2",
            slip="90000002",
            name="B",
            passport="N0000002",
            rejection="Not eligible",
        )
        self.assertIn("Not eligible", self.c.get(self.url).text)
        manage.restore(before)
        suite.a.app.secret_key = storage.init()
        self.t.refresh()
        self.t.login()
        self.assertNotIn("Not eligible", self.c.get(self.url).text)
        self.assertTrue(self.c.get(self.url + "document/1").data.startswith(b"%PDF"))

    def test_invalid_amount_and_wrong_passport(self):
        self.batch()
        self.form(
            self.url + "add/Statement", rows="90000002 | 10,0 | N0000002", status=400
        )
        self.form(self.url + "add/Statement", rows="90000002 | 10000 | X0000002")
        self.assertIn("Check passport", self.c.get(self.url).text)
        self.form(
            self.url + "cheque",
            claim="2",
            number="TEST",
            amount="10000",
            issued=self.day,
            file=pdf("blocked"),
            status=400,
        )
