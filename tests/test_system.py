import os, tempfile, secrets, unittest, re, io, uuid, json
from pathlib import Path
from unittest.mock import patch

sandbox = tempfile.TemporaryDirectory()
os.environ.update(UTA_DATA_DIR=sandbox.name, UTA_LOCAL_HTTP="1")
from uta import web as a, storage as st
import pypdfium2
from openpyxl import load_workbook

# Supply a synthetic mark in the disposable test database only.
from PIL import Image, ImageDraw
from uta import signatures
mark = Image.new("RGB", (280, 90), "white")
ImageDraw.Draw(mark).line([(8, 40), (90, 82), (260, 10)], fill="black", width=6)
sample = io.BytesIO()
mark.save(sample, "PNG")
sample.seek(0)
with st.closing(st.connect()) as test_db:
    signatures.replace(test_db, 1, sample)

pw = secrets.token_urlsafe(24)
m = "December_2026"


def row(day="05", subject="A", amount="10.10"):
    return dict(date="2026-12-" + day, subject=subject, in_payment=amount)


inv = dict(
    invoiceNo="001",
    clientName="A. Rahman",
    passportNo="NXXXX123",
    destination="Qatar",
    note="Please bring this receipt when collecting your documents.",
    date="2026-12-19",
    items=[
        dict(description="Document processing", quantity=1, price=20000),
        dict(description="Application service fee", quantity=1, price=5000),
    ],
)
sal = dict(
    fullName="A. Rahman",
    fullAddress="24, Main Road, Kalmunai",
    nicNo="1998 XXXX 1234",
    salaryMonth="2026-12",
    date="2026-12-31",
    items=[
        dict(description="Monthly basic salary for working days", amount=55000),
        dict(description="Transport allowance", amount=6000),
        dict(description="Overtime payment", amount=4000),
    ],
)


class Test(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        a.app.testing = True
        st.user("manager", "admin", pw)
        st.user("staff", "candidate", pw)

    def setUp(self):
        with st.closing(st.connect()) as db:
            for table in ["files", "docs", "requests", "attempts"]:
                db.execute("DELETE FROM " + table)
        self.c = a.app.test_client()
        self.refresh()
        self.login()

    def refresh(self):
        resp = self.c.get("/login")
        self.csrf, self.rev = re.search(
            'name="uta-session" content="(.*?)" data-version="(.*?)"', resp.text
        ).groups()

    def login(self, name="manager", scope="accounts"):
        self.send("/login", dict(username=name, password=pw, system=scope))

    def send(self, path, data=None, status=200, method="POST", token=None, form=False):
        r = self.c.open(
            path,
            method=method,
            headers={
                "X-CSRF-Token": self.csrf,
                "X-UTA-Version": self.rev,
                "Idempotency-Key": token or uuid.uuid4().hex,
            },
            **({"data": data} if form else {"json": data or {}})
        )
        self.rev = r.headers.get("X-UTA-Version", self.rev)
        self.assertEqual(r.status_code, status, (path, r.get_json(silent=True)))
        if r.is_json and status == 200:
            self.assertTrue(r.json.get("success"), r.json)
        return r

    def create(self):
        self.send(
            "/create_month", dict(creation_date="2026-12-01", opening_balance=100)
        )

    def records(self):
        r = self.c.get("/get_month_records/" + m)
        self.assertEqual(r.status_code, 200, r.json)
        return r.json["records"]

    def test_pages(self):
        self.create()
        for url in [
            "/dashboard",
            "/view",
            "/view_month/" + m,
            "/enter",
            "/cheque-deposits",
            "/backup",
            "/activity",
            "/get_stats",
            "/get_month_stats/" + m,
            "/candidate/open",
            "/candidate/invoice",
            "/candidate/salary-slip",
            "/candidate/dashboard",
        ]:
            r = self.c.get(url, follow_redirects=True)
            self.assertEqual(r.status_code, 200, url)
            if "candidate" in url:
                self.assertNotIn("Enter Records", r.text)
        self.send("/logout?system=candidate", status=200)
        self.assertEqual(self.c.get("/candidate/dashboard").status_code, 302)
        self.assertEqual(self.c.get("/dashboard").status_code, 200)

    def test_dual_payment(self):
        self.create()
        self.send("/save_records", dict(records=[dict(row("20", amount="12,000"), out_payment="10,000")]))
        saved = self.records()[0]
        self.assertEqual(saved["balance"], 2100)
        self.assertIn("2026-12-20", saved["date"])
        self.send("/update_record_in_month", dict(saved, month_name=m, out_payment="9,999.75"))
        self.assertEqual(self.records()[0]["balance"], 2100.25)

    def test_money(self):
        self.create()
        for v in ["oops", "NaN", "-50", "1.123", "1,23", "0"]:
            self.send("/save_records", dict(records=[row(amount=v)]), 400)
        self.send("/save_records", dict(records=[dict(row(), date="2026-11-30")]), 400)
        self.send("/save_records", dict(records=[row(), row("06", "B")]))
        old = self.records()[1]
        before = self.rev
        self.send("/save_records", dict(records=[row("02", "C")]))
        now = self.rev
        self.rev = before
        self.send("/delete_record_from_month", dict(month_name=m, **old), 409)
        self.rev = now
        self.send("/delete_record_from_month", dict(month_name=m, **old), 409)
        new = self.records()[2]
        self.assertEqual(new["record_id"], old["record_id"])
        self.send(
            "/update_record_in_month",
            dict(new, month_name=m, date="2026-12-01", in_payment=20),
        )
        self.assertEqual(self.records()[0]["subject"], "B")
        self.send("/delete_record_from_month", dict(self.records()[0], month_name=m))
        self.assertEqual(self.records()[-1]["balance"], 120.20)

    def test_retry(self):
        self.create()
        payload = dict(records=[row()])
        token = uuid.uuid4().hex
        with patch.object(
            a, "sync_cheque_deposits_to_excel", side_effect=OSError("mock")
        ):
            self.send("/save_records", payload, 500, token=token)
        self.assertFalse(self.records())
        for _ in range(2):
            self.send("/save_records", payload, token=token)
        self.assertEqual(len(self.records()), 1)

    def test_replace(self):
        self.create()
        self.send(
            "/save_records",
            dict(
                source="excel_import",
                import_mode="replace",
                import_opening_balance=900,
                records=[row()],
            ),
        )
        self.assertEqual(self.records()[0]["balance"], 910.1)
        with st.closing(st.connect()) as db:
            self.assertEqual(
                json.loads(
                    db.execute(
                        "select content from files where path='months_data.json'"
                    ).fetchone()[0]
                )[m]["opening_balance"],
                900,
            )
        self.assertTrue(list(st.BACKUPS.glob("*critical*")))
        x = self.c.get("/download_excel/" + m).data
        self.assertEqual(load_workbook(io.BytesIO(x)).active["G3"].value, 910.1)
        r = self.send(
            "/preview_excel_records",
            dict(excel_file=(io.BytesIO(x), "test.xlsx")),
            form=True,
        )
        self.assertEqual(r.json["opening_balance"], 900)
        self.send("/end_month")
        self.send("/delete_month", dict(month_name=m))
        self.send("/restore_backup_month", dict(month_name=m))
        self.assertEqual(len(self.records()), 1)

    def test_signature_versions(self):
        from PIL import Image, ImageDraw
        self.login("manager", "candidate")
        route = "/api/candidate/signatures"
        self.assertEqual(self.c.get(route + "/1").mimetype, "image/png")
        self.send(route, dict(slot="2", file=(io.BytesIO(b"bad"), "bad.png")), 400, form=True)

        def upload(position):
            img = Image.new("RGB", (300, 100), "white")
            ImageDraw.Draw(img).line([(10, 30), (position, 90), (240, 20)], fill="black", width=5)
            buf = io.BytesIO()
            img.save(buf, "PNG")
            buf.seek(0)
            return self.send(route, dict(slot="2", file=(buf, "sample.png")), form=True).json["slots"][1]

        first = upload(120)
        path = "/api/candidate/invoices"
        doc = self.send(path, dict(inv, signatureSlot=2)).json["invoice"]
        self.assertEqual(doc["signatureVersion"], first)
        proof = "/api/candidate/document/invoice"
        signed = self.send(proof, doc).data
        second = upload(175)
        self.assertNotEqual(first, second)
        self.assertEqual(signed, self.send(proof, doc).data)
        unsigned = dict(doc, signatureSlot=None)
        self.assertNotEqual(signed, self.send(proof, unsigned).data)
        saved = self.send(path+"/"+str(doc["id"]), unsigned, method="PUT").json["invoice"]
        self.assertIsNone(saved["signatureSlot"])
        self.send(proof, doc, 400)
        self.send(proof, dict(inv,signatureSlot=3), 400)
        self.send("/logout?system=candidate")
        self.login("staff", "candidate")
        self.send(route, dict(slot="2", file=(io.BytesIO(b"x"), "s.png")), 403, form=True)
        self.assertEqual(self.c.get(route).json["slots"][1], second)

    def test_invoice_seal(self):
        self.login("manager", "candidate")
        with st.closing(st.connect()) as db:
            signatures.replace(db, "seal", io.BytesIO(sample.getvalue()))
        seal = self.c.get("/api/candidate/signatures").json["sealVersion"]
        self.assertTrue(seal)
        route = "/api/candidate/invoices"
        self.send(route, dict(inv, sealVersion="invalid"), 400)
        doc = self.send(route, dict(inv, signatureSlot=1, sealVersion=seal)).json["invoice"]
        self.assertEqual(doc["sealVersion"], seal)
        proof = "/api/candidate/document/invoice"
        preview = self.send(proof, doc).data
        self.assertNotEqual(preview, self.send(proof, dict(doc, sealVersion=None)).data)
        self.assertEqual(self.send(proof+"?format=pdf", doc).mimetype, "application/pdf")
        with st.closing(st.connect()) as db:
            db.execute("DELETE FROM meta WHERE k='slot:seal'")
        self.assertEqual(preview, self.send(proof, doc).data)
        changed = self.send(route+"/"+str(doc["id"]), dict(doc, sealVersion=None), method="PUT")
        self.assertIsNone(changed.json["invoice"]["sealVersion"])
        self.send(proof, doc, 400)

    def test_signed_print(self):
        self.login("staff", "candidate")
        for kind, body, bounds in [("salary",sal,(13,112,63,131)),("invoice",inv,(95,73,141,88))]:
            route = "/api/candidate/document/" + kind + "?format=pdf"
            def crop(payload):
                pdf = pypdfium2.PdfDocument(self.send(route, payload).data)
                page = pdf[0]
                bitmap = page.render(scale=2)
                img = bitmap.to_pil().convert("L")
                region = img.crop(tuple(int(v*144/25.4) for v in bounds))
                bitmap.close()
                page.close()
                pdf.close()
                return region.tobytes()
            self.assertNotEqual(crop(body), crop(dict(body, signatureSlot=1)))

    def test_documents(self):
        self.login("staff", "candidate")
        for kind, body, endpoint, key, height in [
            ("invoice", inv, "invoices", "invoice", 99),
            ("salary", sal, "salary-slips", "salarySlip", 148.5),
        ]:
            path = "/api/candidate/" + endpoint
            r = self.send(path, body).json[key]
            if kind == "invoice":
                self.assertEqual(r["invoiceNo"], "001")
                self.send(path, body, 409)
                for code in ["", "x:y"]:
                    self.send(path, dict(body, invoiceNo=code), 400)
                self.send(
                    path,
                    dict(
                        body, items=[dict(description="fee", quantity=1, price="oops")]
                    ),
                    400,
                )
            detail = path + "/" + str(r["id"])
            self.assertEqual(self.c.get(detail).json[key]["id"], r["id"])
            pdf = self.send("/api/candidate/document/" + kind + "?format=pdf", r)
            doc = pypdfium2.PdfDocument(pdf.data)
            self.assertEqual(len(doc), 1)
            self.assertAlmostEqual(doc[0].get_height() * 25.4 / 72, 297, places=2)
            self.assertAlmostEqual(doc[0].get_width() * 25.4 / 72, 210, places=2)
            page = doc[0]
            bitmap = page.render(scale=2)
            img = bitmap.to_pil().convert("L")
            cut = round(img.height * height / 297)
            self.assertEqual(img.crop((0, cut+1, img.width, img.height)).getextrema(), (255, 255))
            self.assertLess(img.crop((0, int(cut*.85), img.width, cut)).getextrema()[0], 200)
            bitmap.close()
            page.close()
            txt = doc[0].get_textpage().get_text_range()
            doc.close()
            self.assertNotIn("SAMPLE", txt)
            if kind == "invoice":
                self.assertIn(body["note"], txt)
            self.assertEqual(
                self.send("/api/candidate/document/" + kind, r).mimetype, "image/png"
            )
            self.send(
                detail, dict(body, note="Changed", invoiceNo="ABC-007"), method="PUT"
            )
            if kind == "invoice":
                self.assertEqual(self.c.get(detail).json[key]["note"], "Changed")
            self.send(detail, method="DELETE")
            self.assertEqual(self.c.get(detail).status_code, 404)

    def test_access(self):
        self.assertEqual(self.c.post("/create_month", json={}).status_code, 403)
        self.send("/logout?system=accounts", status=200)
        self.login("staff", "candidate")
        self.send("/create_month", {}, 401)
        self.assertEqual(self.c.get("/dashboard").status_code, 302)
        for i in range(6):
            self.send("/login", dict(username="sample", password="invalid"), 401)
        self.send("/login", dict(username="sample", password="invalid"), 429)

    def test_cheques(self):
        self.create()
        d = dict(date="2026-12-12", amount="55.12", bank="Sample")
        r = self.send("/save_cheque_deposit", d, form=True)
        key = dict(deposit_id=r.json["deposit_id"])
        for i in range(2):
            self.send("/add_cheque_deposit_to_excel", key)
        self.assertEqual(len(self.records()), 1)
        self.send("/save_cheque_deposit", dict(d, amount="63", **key), form=True)
        self.assertEqual(self.records()[0]["balance"], 163)
        wb = load_workbook(io.BytesIO(self.c.get("/download_excel/" + m).data))
        self.assertEqual(wb.sheetnames, ["Records"])
        ws = wb.active
        self.assertEqual(ws["A1"].font.name, "Times New Roman")
        self.assertEqual(ws["G3"].value, 163)
        self.assertTrue(ws["A2"].font.bold)
        self.assertEqual(ws["A6"].value, "CHEQUE DEPOSITS")
        self.assertIn("A6:F6", ws.merged_cells)
        self.assertEqual(ws["F7"].value, "Notes")
        self.assertEqual(ws["E8"].value, 63)
        self.assertEqual(ws["E8"].number_format, "#,##0.00")
        wb.close()
        self.assertEqual(
            self.c.get("/cheque_deposit_pdf/" + key["deposit_id"]).status_code, 200
        )
        self.send("/delete_cheque_deposit", key)
        self.assertEqual(len(self.records()), 0)

    def test_restore(self):
        import manage

        self.create()
        self.send("/save_records", dict(records=[row()]))
        path = st.snapshot("manual")
        self.send("/save_records", dict(records=[row("06")]))
        self.assertEqual(len(self.records()), 2)
        manage.restore(path)
        a.app.secret_key = st.init()
        self.refresh()
        self.login()
        self.assertEqual(len(self.records()), 1)

    def test_migration(self):
        self.create()
        self.send("/save_records", dict(records=[row()]))
        with tempfile.TemporaryDirectory() as d:
            source = Path(d)
            with st.closing(st.connect()) as db:
                for name, data in db.execute("SELECT * FROM files"):
                    p = source / name
                    p.parent.mkdir(exist_ok=True, parents=True)
                    p.write_bytes(data)
                db.execute("DELETE FROM files")
            (source / "candidate_data").mkdir()
            (source / "candidate_data/invoices.json").write_text(
                json.dumps([dict(inv, id=1234)])
            )
            st.migrate(a, source)
            self.refresh()
            self.assertEqual(self.records()[0]["balance"], 110.1)
            self.login("staff", "candidate")
            self.assertEqual(
                self.c.get("/api/candidate/invoices/1234").json["invoice"]["invoiceNo"],
                "001",
            )
            with self.assertRaises(ValueError):
                st.migrate(a, source)

    def test_concurrent(self):
        from concurrent.futures import ThreadPoolExecutor

        self.create()
        session = self.c.get_cookie("session").value

        def run(index):
            client = a.app.test_client()
            client.set_cookie("session", session)
            return client.post(
                "/save_records",
                headers={
                    "X-CSRF-Token": self.csrf,
                    "X-UTA-Version": self.rev,
                    "Idempotency-Key": uuid.uuid4().hex,
                },
                json=dict(records=[row(subject="Sample " + str(index))]),
            ).status_code

        with ThreadPoolExecutor(2) as pool:
            self.assertEqual(sorted(pool.map(run, [1, 2])), [200, 409])
        self.assertEqual(len(self.records()), 1)

    def test_details_only(self):
        self.create()
        path = "/save_cheque_deposit"
        form = dict(allow_details_only="1", date="2026-12-21", time="11:20:56", amount="12,000", bank="Manual")
        def bad():
            return (io.BytesIO(b"broken"),"receipt.png")
        for key, value in [("date","2026-11-21"), ("amount","-2"), ("amount","1.234.5")]:
            self.send(path, {**form, key:value}, 400, form=True)
        entry=self.send(path, dict(form, slip_image=bad()), form=True).json
        self.assertTrue(entry["image_skipped"])
        self.assertEqual(entry["deposit"]["amount"],12000)
        self.assertFalse(entry["deposit"]["image_filename"])
        key=dict(deposit_id=entry["deposit_id"])
        self.send("/add_cheque_deposit_to_excel",key)
        self.assertEqual(self.records()[0]["balance"],12100)
        png = Path("uta/static/invoice_logo.png").read_bytes()
        updated=self.send(path, dict(form, **key, slip_image=(io.BytesIO(png),"slip.png")), form=True).json
        self.assertFalse(updated["image_skipped"])
        prev=updated["deposit"]["image_filename"]
        self.assertTrue(prev)
        edited=self.send(path, dict(form, **key, slip_image=bad(), amount="13000"),form=True).json
        self.assertEqual(edited["deposit"]["image_filename"],prev)
        self.assertEqual(self.records()[0]["balance"],13100)
        self.assertEqual(len(self.records()),1)

    def test_optional_slip_failure(self):
        self.create()
        data = dict(date="2026-12-21", amount="20,000", allow_details_only="1")
        url = "/save_cheque_deposit"
        for exc in (KeyError("decoder"), RuntimeError("metadata")):
            with patch.object(a.guard, "decode_slip", side_effect=exc):
                saved = self.send(url, dict(data, slip_image=(io.BytesIO(b"x"),"slip.png")), form=True).json
                self.assertTrue(saved["image_skipped"])
                self.assertEqual(saved["deposit"]["amount"], 20000)
                self.assertIn(saved["deposit_id"], self.c.get("/cheque-deposits").text)
        self.assertEqual(self.records(), [])

    def test_attachments(self):
        from PIL import Image

        self.create()
        buf = io.BytesIO()
        Image.new("RGB", (120, 120), "white").save(buf, format="PNG")
        buf.seek(0)
        payload = dict(date="2026-12-12", amount="55.12", bank="Sample")
        r = self.send(
            "/save_cheque_deposit",
            dict(payload, slip_image=(buf, "test.png")),
            form=True,
        )
        self.assertEqual(
            self.c.get("/cheque_deposit_image/" + r.json["deposit_id"]).mimetype,
            "image/png",
        )
        self.send(
            "/save_cheque_deposit",
            dict(payload, slip_image=(io.BytesIO(b"bad"), "test.png")),
            400,
            form=True,
        )

    def test_limits(self):
        self.login("staff", "candidate")
        for kind, data, n in [("invoice", inv, 4), ("salary", sal, 6)]:
            body = dict(data, items=[data["items"][0]] * n)
            url = "/api/candidate/document/" + kind + "?format=pdf"
            self.send(url, body)
            self.send(url, dict(body, items=body["items"] * 2), 400)
        self.send("/api/candidate/invoices", dict(inv, invoiceNo="ABC-1", note=""))
        self.send("/api/candidate/invoices", dict(inv, invoiceNo="abc-1"), 409)

    def test_hidden_cheque(self):
        self.create()
        self.send(
            "/save_records",
            dict(records=[row(subject="Cheque"), row("08", "Cheque", 20)]),
        )
        with st.closing(st.connect()) as db:
            data = json.loads(
                db.execute(
                    "SELECT content FROM files WHERE path='cheque_deposits.json'"
                ).fetchone()[0]
            )
            key = next(iter(data))
            self.assertTrue(data[key]["source_uid"])
        self.send("/delete_cheque_deposit", dict(deposit_id=key))
        self.send("/save_records", dict(records=[row("02", "Food", 5)]))
        self.assertEqual(len(self.records()), 3)
        with st.closing(st.connect()) as db:
            data = json.loads(
                db.execute(
                    "SELECT content FROM files WHERE path='cheque_deposits.json'"
                ).fetchone()[0]
            )
            self.assertEqual(sum(not x.get("auto_hidden") for x in data.values()), 1)


if __name__ == "__main__":
    unittest.main()
