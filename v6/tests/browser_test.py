from .test_system import *
import threading, logging
from werkzeug.serving import make_server
from playwright.sync_api import sync_playwright

logging.getLogger("werkzeug").disabled = True
st.user("manager", "admin", pw)
server = make_server("127.0.0.1", 0, a.app, threaded=True)
threading.Thread(target=server.serve_forever, daemon=True).start()
host = "http://127.0.0.1:" + str(server.server_port)
with sync_playwright() as w:
    b = w.chromium.launch(args=["--disable-gpu", "--disable-dev-shm-usage", "--no-zygote", "--no-proxy-server", "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1"],executable_path=os.environ.get("CHROME_PATH"))
    p = b.new_page(viewport={"width": 1380, "height": 950})
    errors = []
    p.on("pageerror", lambda e: errors.append(str(e)))
    p.on("response", lambda r: print(r.status, r.url) if r.status >= 400 else None)
    p.route(
        "**/*",
        lambda r: (
            r.continue_() if r.request.url.startswith((host, "blob:")) else r.abort()
        ),
    )
    p.set_default_timeout(15000)
    try:
        p.goto(host + "/login")
        p.fill("#username", "manager")
        p.fill("#password", pw)
        p.click("button[type=submit]")
        p.wait_for_url(host + "/dashboard")
        for route in ["/dashboard", "/enter", "/view", "/cheque-deposits", "/backup", "/activity"]:
            print(route, flush=True)
            p.goto(host + route)
            assert p.locator('nav a[href="/activity"]').is_visible(), route
            assert p.locator('nav a[href*="candidate"]').count()==0
        p.goto(host+"/login")
        p.click('[data-system="candidate"]')
        p.fill("#username", "manager")
        p.fill("#password", pw)
        p.click("button[type=submit]")
        p.wait_for_url("**/candidate/dashboard")
        def check_layout(name):
            for width in (430,1586):
                p.set_viewport_size({"width":width,"height":990})
                p.evaluate("document.fonts.ready")
                assert p.evaluate("document.documentElement.scrollWidth")<=width, name
                if os.getenv("UTA_CAPTURE"):
                    p.screenshot(path=f"/tmp/{name}{width}.png",full_page=True)
        check_layout("candidate")
        p.click('nav a[href="/candidate/invoice"]')
        p.wait_for_url("**/candidate/invoice")
        assert p.locator("nav a").count() == 4
        assert not p.input_value("#invNumber")
        for k, v in {
            "invNumber": "001",
            "clientName": "A. Rahman",
            "passportNo": "NXXXX123",
            "destination": "Qatar",
            "invoiceNote": "A note for print",
        }.items():
            p.fill("#" + k, v)
        p.fill(".item-desc", "Document processing")
        p.fill(".item-price", "25000")
        assert p.inner_text('#chooseSign') == "Add Signature"
        p.click('#chooseSign')
        p.wait_for_selector('[data-slot="1"]:enabled')
        with p.expect_response(lambda r: r.url.endswith('/api/candidate/signatures') and r.request.method=='POST') as uploaded:
            p.locator('[data-upload="2"]').set_input_files('uta/static/invoice_logo.png')
        assert uploaded.value.ok
        p.click('[data-slot="2"]')
        assert 'Signature 2' in p.inner_text('#chooseSign')
        p.click('#chooseSign')
        p.click('[data-slot="1"]')
        assert "Signature 1" in p.inner_text('#chooseSign')
        p.click("#saveInvoiceBtn")
        p.wait_for_url("**/*?edit=*")
        p.reload()
        assert "Signature 1" in p.inner_text("#chooseSign")
        assert p.input_value("#invoiceNote") == "A note for print"
        p.wait_for_selector("#a4Content img")
        p.wait_for_function("document.querySelector('#printCopy')?.naturalWidth > 0")
        p.emulate_media(media="print")
        bounds = p.locator("#printCopy").bounding_box()
        assert abs(bounds["height"]*25.4/96 - 99) < .02 and abs(bounds["width"]*25.4/96 - 210) < .02, bounds
        assert bounds["y"] == bounds["x"] == 0, bounds
        sheet = pypdfium2.PdfDocument(p.pdf(prefer_css_page_size=True))
        assert len(sheet) == 1 and abs(sheet[0].get_height()*25.4/72 - 297) < 1
        sheet.close()
        p.emulate_media(media="screen")
        for width in [1380, 430]:
            p.set_viewport_size({"width": width, "height": 930})
            print(
                "invoice",
                width,
                p.locator("#a4Content img").bounding_box(),
                p.evaluate("document.documentElement.scrollWidth"),
            )
        p.set_viewport_size({"width": 1380, "height": 950})
        p.click('nav a[href="/candidate/salary-slip"]')
        p.fill("#employeeName", "Test")
        p.fill(".salary-amount", "65000")
        assert p.inner_text('#chooseSign') == "Add Signature"
        p.click('#chooseSign')
        p.click('[data-slot="1"]')
        p.click('#chooseSign')
        p.click('#clearSign')
        assert p.inner_text('#chooseSign') == "Add Signature"
        p.click('#chooseSign')
        p.click('[data-slot="1"]')
        p.click("#saveSalarySlipBtn")
        p.wait_for_url("**/*?edit=*")
        p.wait_for_selector("#salarySlip img")
        p.wait_for_function("document.querySelector('#printCopy')?.naturalWidth > 0")
        p.emulate_media(media="print")
        bounds = p.locator("#printCopy").bounding_box()
        assert abs(bounds["height"]*25.4/96 - 148.5) < .02 and abs(bounds["width"]*25.4/96 - 210) < .02, bounds
        assert bounds["y"] == bounds["x"] == 0, bounds
        sheet = pypdfium2.PdfDocument(p.pdf(prefer_css_page_size=True))
        assert len(sheet) == 1 and abs(sheet[0].get_height()*25.4/72 - 297) < 1
        sheet.close()
        p.emulate_media(media="screen")
        for width in [1380, 430]:
            p.set_viewport_size({"width": width, "height": 930})
            print(
                "salary",
                width,
                p.locator("#salarySlip img").bounding_box(),
                p.evaluate("document.documentElement.scrollWidth"),
            )
        p.set_viewport_size({"width": 1380, "height": 950})
        p.goto(host+"/candidate/dashboard")
        p.wait_for_selector("[data-slip-id]")
        p.wait_for_selector("[data-invoice-id]")
        check_layout("populated")
        p.click('nav a[href*="logout"]')
        p.wait_for_url("**/login")
        p.goto(host + "/dashboard")
        assert p.url.endswith("/dashboard")
        p.click(".btn-create-month")
        p.fill("#creationDate", "2026-12-01")
        p.fill("#openingBalance", "1000")
        with p.expect_response("**/create_month") as res:
            p.click(".old-create-confirm-btn")
        assert res.value.json()["success"], res.value.json()
        p.goto(host + "/enter")
        assert p.locator('nav a[href="/activity"]').is_visible()
        assert p.locator(".date-input").get_attribute("max") == "2026-12-31"
        p.fill(".date-input", "2026-12-20")
        p.fill(".subject-input", "Deposit")
        for field, amount, display in [(".in-payment","12000","12,000"),(".out-payment","10000","10,000")]:
            p.locator(field).press_sequentially(amount)
            assert p.input_value(field) == display, p.input_value(field)

        assert p.input_value(".date-input") == "2026-12-20"
        assert p.url == host + "/enter"
        with p.expect_response("**/save_records") as res:
            p.click(".btn-save")
        assert res.value.json()["success"], res.value.json()
        record = p.request.get(host + "/get_month_records/December_2026").json()["records"][0]
        assert record["balance"] == 3000, record
        p.goto(host + "/dashboard")
        p.wait_for_selector("#netBalance:text-is('3,000')")
        check_layout("accounts")
        p.click(".yearrow")
        p.wait_for_selector(".month-card")
        p.wait_for_selector(".month-card .stat-row")
        p.click("#yearBackButton")
        p.goto(host+"/activity")
        check_layout("activity")
        p.goto(host + "/view_month/December_2026")
        p.wait_for_selector('button[title="Edit Record"]')
        p.click('button[title="Edit Record"]')
        p.fill("#editSubject", "Updated payment")
        with p.expect_response("**/update_record_in_month") as res:
            p.click('button[onclick="confirmUpdateRecord()"]')
        assert res.value.json()["success"], res.value.json()
        p.wait_for_selector("text=Updated payment")
        p.click('button[title="Delete Record"]')
        with p.expect_response("**/delete_record_from_month") as res:
            p.click('button[onclick="confirmDeleteRecord()"]')
        assert res.value.json()["success"], res.value.json()
        p.wait_for_load_state("networkidle")
        p.goto(host + "/dashboard")
        with p.expect_response("**/end_month") as end:
            p.click('button[onclick="endMonth()"]')
        assert end.value.json()["success"],end.value.json()
        p.reload()
        p.wait_for_selector(".btn-create-month")
        assert not errors, errors
        print("Browser tests passed")
    finally:
        print("Page errors:", errors)
        b.close()
        server.shutdown()
        server.server_close()
