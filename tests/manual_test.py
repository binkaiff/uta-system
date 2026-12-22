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
        p.click(".btn-create-month")
        p.fill("#creationDate", "2026-12-01")
        p.fill("#openingBalance", "1000")
        with p.expect_response("**/create_month") as res:
            p.click(".old-create-confirm-btn")
        assert res.value.json()["success"]
        p.goto(host+"/cheque-deposits")
        p.fill("#chequeDate", "2026-12-21")
        p.fill("#chequeAmount", "20000")
        with p.expect_response("**/save_cheque_deposit") as saved:
            p.click(".btn-save-cheque")
        dep = saved.value.json()["deposit"]
        assert dep["amount"] == 20000 and not dep["image_filename"]
        p.wait_for_selector(".saved-count:text-is('1 saved')")
        assert dep["deposit_id"] in p.inner_text(".cheque-list-table")
        assert not p.request.get(host+"/get_month_records/December_2026").json()["records"]
        print("Date + amount alone persisted after reload")
        receipt = b.new_page()
        receipt.set_content("""<pre style="padding:30px;width:800px;font:24px/1.7 monospace">Meet 'N Eat
17-12-2026 11:43 PM
Item                   Qty     Rate    Amount
Hot Crispy Burger        2  1870.00   3740.00
Coffee                   1   140.00    140.00
TOTAL                                3,880.00</pre>""")
        photo = receipt.locator("pre").screenshot()
        receipt.close()
        p.set_input_files("#slipImage",dict(name="sample.png",mimeType="image/png",buffer=photo))
        p.wait_for_function("document.querySelector('#rawText').value.length > 0",timeout=30000)
        print(p.input_value("#rawText"))
        assert p.input_value("#chequeAmount")=="3880.00"
        assert p.input_value("#chequeDate")=="2026-12-17"
        assert p.input_value("#chequeTime").startswith("23:43")
        bank=p.evaluate(r"""parseOCRText('Date: 21/12/2026 Time: 09:15\nAccount No: 000123\nCheque No Bank Branch Amount\n00219 BOC Colombo 15,980.30')""")
        assert bank['amount']=='15980.30' and bank['bank']=='BOC' and bank['account_number']=='000123',bank
        assert not p.evaluate(r"parseOCRText('Item Rate Amount\n1 2 1870.00 3740.00').amount")
        p.reload()
        p.evaluate("window.Tesseract={recognize:()=>new Promise(resolve=>window.doneScan=resolve)}")
        p.set_input_files("#slipImage",dict(name="bad.png",mimeType="image/png",buffer=b"broken"))
        p.fill("#chequeDate","2026-12-21")
        p.fill("#chequeAmount","12000")
        p.fill("#bank","Typed")
        p.evaluate(r"doneScan({data:{text:'Date 02/12/2026\nAmount 222\nBank Incorrect'}})")
        p.wait_for_function("document.querySelector('#rawText').value.length > 0")
        assert p.input_value("#chequeAmount")=="12000" and p.input_value("#bank")=="Typed"
        with p.expect_response("**/save_cheque_deposit") as r:
            p.click(".btn-save-cheque")
        data=r.value.json()
        assert data["image_skipped"] and data['deposit']['date']=='2026-12-21', data
        p.wait_for_selector("#chequeMessage:has-text('without an image')")
        p.fill("#chequeDate","2026-12-21")
        p.fill("#chequeAmount","3400")
        with p.expect_response("**/add_cheque_deposit_to_excel") as r:
            p.click(".btn-add-excel")
        assert r.value.json()["success"],r.value.json()
        assert p.request.get(host + "/get_month_records/December_2026").json()["records"][0]["balance"]==4400
        assert not errors,errors
        print('Manual + late OCR + invalid attachment + Excel passed')
    finally:
        b.close()
        server.shutdown()
