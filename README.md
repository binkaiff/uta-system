# UTA Management System

The repository root contains the Flask app, management commands and tests. Private records, logins, portraits and signatures live outside version control. Keep your existing private/ directory when updating a working installation. See START-HERE.txt before installing.

## Mac update · பழைய பதிவுகளைப் பாதுகாக்க

1. Stop the old server with Control + C. Pause all other writers. Back up the entire old directory, including hidden configuration, all historical backup folders and any external data directory. Keep the backup on a separate drive. Identify the folder containing the latest business records.
2. Extract uta-system.zip into Downloads. Use Python 3.12. Run these commands in Terminal.

```bash
cd "$HOME/Downloads/uta-system"
unset UTA_DATA_DIR
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
```

3. Choose **one** command below. Substitute actual paths. A useful Mac shortcut is typing `python upgrade.py ` and dragging the old folder from Finder into Terminal.

| Source | Run once |
|---|---|
| Original app.py with months_data.json, Excel, cheque and candidate files | `python upgrade.py "$HOME/Downloads/uta-system-old"` |
| V3–V5.1 with private/uta.sqlite3, keep its current logins | `python upgrade.py "$HOME/Downloads/UTA-Management-System-v5.1"` |
| V5.1 data with the original app's sign-ins | `python upgrade.py "$HOME/Downloads/UTA-Management-System-v5.1" --original "$HOME/Downloads/uta-system-old"` |

With --original the new copy replaces matching usernames, roles and passwords with the legacy settings and adds missing legacy users. Unrelated SQLite users remain. Check enabled accounts before reopening. There is no automatic merging of business records from multiple systems. For a custom SQLite location pass the directory containing uta.sqlite3 directly. Never point the running app at the live old DB.

Original credentials are read once from legacy app.py defaults, its .env or current environment. Old Python code is never executed. If you set passwords through a separate WSGI file, append `--prompt` to the legacy command to enter all passwords privately. If you used UTA_USERS_JSON outside the original folder, supply it through your private server environment before importing. The shared Candidate password is requested privately when missing. Nothing is echoed. Use the old value twice. If there never was a Candidate password, choose a strong new one. No plaintext password is saved by the upgrade. Use the correct workspace on the login page.

4. After “Upgrade verified”, check the counts and storage path.

```bash
python manage.py status
PORT=5050 python manage.py run
```

Open http://127.0.0.1:5050/login and sign in again. Confirm each workspace, profile, active month, opening and closing balances, row counts, cheques, invoice and salary totals and signatures. Keep testing read-only until balances agree. Press Control + C to stop.

### Run again

```bash
cd "$HOME/Downloads/uta-system"
unset UTA_DATA_DIR
PORT=5050 .venv/bin/python manage.py run
```

Do not run setup, migrate or upgrade again. The upgrade refuses to replace an existing installation. If you selected the wrong source, retain the previous folders and extract a fresh copy for another attempt. For a genuinely empty installation only, use python manage.py setup before running. To back up the app stop the server, copy the entire private folder and use python manage.py backup for an additional SQLite snapshot. Historical backup archives remain in the old directory. Keep them. Local and hosted installations do not sync.

## Project map

| Path | Purpose |
|---|---|
| upgrade.py | Offline staging, verification and first installation |
| manage.py | Local launcher, account maintenance, backups and status |
| wsgi.py | Hosted application entry |
| uta/web.py | Flask routes and accounting workflows |
| uta/legacy.py, uta/guard.py, uta/storage.py | Import, workspace authentication, transaction control and storage |
| uta/paperwork.py, uta/signatures.py | PDF output and signature handling |
| uta/templates, uta/static | Views, styles, scripts and offline OCR |
| uta/assets | Non-public fonts, initial signature and portraits |
| private | Created during migration. SQLite, profiles and snapshots |
| docs/PYTHONANYWHERE.md | Hosted update and rollback |
| tests | Isolated unit and browser checks |

The profile route uses the authenticated account. To replace a portrait, put the corresponding PNG in private/profiles under the lowercase login name. Keep this folder outside public mappings. Missing portraits fall back to the company logo. Legacy Accounts and Candidate passwords stay separate. The operator command manage.py user replaces a whole account with a single new password and role. Do not use it for a normal migration.

Run `python -m unittest discover` in a test checkout. Optional UI tests require Playwright with Chromium. Set CHROME_PATH to the Chromium executable and run `python -m tests.browser_test` and `python -m tests.manual_test`. See docs/TESTS.md.
