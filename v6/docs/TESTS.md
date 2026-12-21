# Verification record

Python 3.12, local Flask test client, isolated SQLite storage and Chromium.

| Test | Verified behavior |
|---|---|
| Access | CSRF rejection, workspace permissions, rate limit |
| Attachments | Accept and retrieve PNG, reject unreadable image |
| Cheques | Add, repeat link, edit amount, linked delete and PDF |
| Concurrency | Two writes against one revision produce one commit and one conflict |
| Documents | Create, edit, retrieve, delete, manual invoice number, duplicate rejection, note, preview, PDF dimensions |
| Hidden cheque | Hidden auto deposit stays hidden after references change |
| Limits | Four invoice lines, six salary lines, overflow rejection and case-insensitive duplicates |
| Migration | Import legacy workbook and candidate data, block second import |
| Dual amounts | IN 12,000 and OUT 10,000, date persistence and balance after editing |
| Money | Invalid amounts, month mismatch, stale references, stable ID, edit, delete and balance |
| Pages | Workspace pages, reports, candidate navigation, independent logout |
| Replace | Metadata matches opening balance, backup, download, re-import, archive and restore |
| Restore | Restore database and sign in again |
| Signature versions | Upload, replace, remove, admin permissions, invalid file and retained version |
| Signed print | Compare signed and unsigned PDF regions for both layouts |
| Retry | Simulated cheque sync failure rolls back, retry commits once |

The local browser test exercised login, checking the absence of Candidate links in Accounts, signing in separately to Candidates, checking admin Activity links, opening Invoice, checking A4 browser print and receipt dimensions, typing both amounts digit by digit, entering and reloading an invoice with a note, saving a salary slip, preview image layout at 1380 and 430 CSS pixels, candidate logout, month creation and transaction creation, editing and deletion. External network requests were blocked. An isolated migration trial on a copy of the supplied archive matched opening balance, row count and transaction date, subject, incoming and outgoing values. No real records are bundled.

Physical printing, printer drivers, production hosting, OCR on all bank formats, load testing, native phone browsers and independent security testing remain unverified.

## Version 4

The browser test closes an active test month and verifies the creation control returns. The manual entry test uses an English receipt image, checks the date, time and total, then checks that late suggestions cannot replace typed values. The workbook tests check import, opening and running balances, cheque placement, headers, amounts and merged title. Tests run with isolated data. Always compare OCR suggestions to the original before saving.
