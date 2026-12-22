"""Make a verified, independent installation from an offline UTA source."""
import argparse
from contextlib import closing
import os
from pathlib import Path
import secrets
import shutil
import sqlite3
import tempfile
from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parent
TARGET = ROOT / "private"


def locate(source):
    if (source / "uta.sqlite3").is_file():
        return source
    configured = dotenv_values(source / ".env").get("UTA_DATA_DIR")
    if configured:
        directory = Path(configured).expanduser()
        if not directory.is_absolute():
            directory = source / directory
        return directory.resolve()
    return source / "private"


def clone_sqlite(old, stage):
    with closing(sqlite3.connect(old.as_uri() + "?mode=ro", uri=True)) as src:
        names = {r[0] for r in src.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {"users", "docs", "meta", "files", "attempts", "requests", "audit"} <= names:
            raise ValueError("Not a UTA database")
        with closing(sqlite3.connect(stage / "uta.sqlite3")) as dest:
            src.backup(dest, pages=256)
            if dest.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise ValueError("Database integrity check failed")
    photos = old.parent / "profiles"
    if photos.is_dir():
        (stage / "profiles").mkdir(exist_ok=True)
        for img in photos.glob("*.png"):
            if img.is_file() and not img.is_symlink():
                shutil.copyfile(img, stage / "profiles" / img.name)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="Old project or private SQLite folder")
    parser.add_argument("--original", type=Path, help="Use the supplied original app's logins in the new copy, including matching names")
    parser.add_argument("--prompt", action="store_true", help="Enter legacy passwords privately if they were set outside the source folder")
    args = parser.parse_args()
    source = args.source.expanduser().resolve(strict=True)
    # A status check can create an empty snapshots directory.
    if TARGET.is_dir() and not TARGET.is_symlink():
        empty = TARGET / "snapshots"
        if empty.is_dir() and not empty.is_symlink() and not any(empty.iterdir()):
            empty.rmdir()
        if not any(TARGET.iterdir()):
            TARGET.rmdir()
    if TARGET.exists() or TARGET.is_symlink():
        raise SystemExit("The private data folder already exists. Use a fresh release folder. Nothing overwritten.")
    data = locate(source)
    dbfile = data / "uta.sqlite3"
    legacy = (source / "months_data.json").is_file() or (source / "cheque_deposits.json").is_file() or any((source / "candidate_data").glob("*.json"))
    if legacy and dbfile.is_file():
        raise SystemExit("Both data formats found. Pass the SQLite private directory or a separate legacy copy.")
    if not dbfile.is_file() and not legacy:
        raise SystemExit("No records found. Check the source and UTA_DATA_DIR. No new database created.")
    original = args.original or (source if legacy else None)
    settings = None
    if args.prompt and not original:
        parser.error("--prompt needs the original login source")
    if original:
        from uta.legacy import login_settings
        try:
            settings = login_settings(original.expanduser().resolve(strict=True), args.prompt)
        except Exception:
            raise SystemExit("Check the original UTA app.py and login configuration. No data changed.") from None
    os.umask(0o077)
    with tempfile.TemporaryDirectory(dir=ROOT, prefix=".upgrade-") as temp:
        stage = Path(temp) / "private"
        stage.mkdir()
        os.environ["UTA_DATA_DIR"] = str(stage)
        if dbfile.is_file():
            clone_sqlite(dbfile, stage)
        from uta import storage as st, web
        if legacy:
            st.migrate(web, source)
        with closing(st.connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            if settings:
                from uta.legacy import import_logins
                import_logins(db, settings, st.PH)
            if not db.execute("SELECT 1 FROM users").fetchone():
                raise SystemExit("No users found. Check the data source or specify --original.")
            db.execute("UPDATE meta SET v=? WHERE k='secret'", (secrets.token_urlsafe(48),))
            db.commit()
            if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise SystemExit("Check failed. Previous system unchanged.")
            for table in ("users", "docs", "files", "audit"):
                print(table, db.execute("SELECT COUNT(*) FROM " + table).fetchone()[0])
        st.snapshot("after-upgrade")
        if TARGET.exists():
            raise SystemExit("Destination changed. Stopped.")
        stage.rename(TARGET)
    print("Upgrade verified.", TARGET)
    print("Sign in again. Compare months, balances, documents and profiles before entering new data.")


if __name__ == "__main__":
    main()
