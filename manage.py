"""UTA operator commands. Run from the new extracted project directory."""

import argparse, getpass, os, sys, sqlite3, secrets, shutil
from pathlib import Path
from contextlib import closing
from uta import storage as st


def restore(path):
    path = Path(path).expanduser().resolve(strict=True)
    if path == st.DB:
        raise ValueError("Choose a backup, not the current database.")
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as src:
        names = {
            r[0]
            for r in src.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        if (
            not {"users", "docs", "meta", "files", "attempts", "requests", "audit"}
            <= names
            or src.execute("PRAGMA integrity_check").fetchone()[0] != "ok"
        ):
            raise ValueError("Not a verified UTA database")
        before = st.snapshot("before-restore")
        tmp = st.HOME / (secrets.token_hex(12) + ".tmp")
        try:
            with closing(sqlite3.connect(tmp)) as dest:
                src.backup(dest)
                dest.execute(
                    "UPDATE meta SET v=? WHERE k='secret'", (secrets.token_urlsafe(48),)
                )
                dest.execute("INSERT INTO audit(actor,event) VALUES('cli','restore')")
                dest.commit()
            tmp.chmod(0o600)
            os.replace(tmp, st.DB)
        finally:
            tmp.unlink(missing_ok=True)
        print("Previous state retained at", before)


def main():
    parser = argparse.ArgumentParser(description="UTA management")
    cmd = parser.add_subparsers(dest="action", required=True)
    for name in ("setup", "run", "backup", "daily", "status"):
        cmd.add_parser(name)
    add = cmd.add_parser("user")
    add.add_argument("username")
    add.add_argument("role", choices=st.ROLES)
    remove = cmd.add_parser("disable")
    remove.add_argument("username")
    cmd.add_parser("migrate").add_argument("source")
    recover = cmd.add_parser("restore")
    recover.add_argument("file")
    recover.add_argument("--offline", action="store_true", required=True)
    cmd.add_parser("install-marks").add_argument("archive")
    args = parser.parse_args()
    if args.action in ("run", "status", "backup", "daily", "install-marks") and not st.DB.exists():
        raise SystemExit("No database found. Upgrade the old data first or set up a new account for a blank installation.")
    if args.action == "run":
        os.environ["UTA_LOCAL_HTTP"] = "1"
    st.init()
    if args.action in ("setup", "user"):
        if args.action == "setup":
            with closing(st.connect()) as db:
                if db.execute("SELECT 1 FROM users").fetchone():
                    raise ValueError(
                        "Already configured. Use user to update an account."
                    )
            username = input("New admin username: ").strip().lower()
            role = "admin"
        else:
            username, role = args.username.lower(), args.role
        pwd = getpass.getpass("Private password (at least 12 characters): ")
        if pwd != getpass.getpass("Confirm password: "):
            raise ValueError("Passwords do not match")
        st.user(username, role, pwd)
        print("Account ready:", username, role)
    elif args.action == "install-marks":
        import zipfile
        from io import BytesIO
        from uta import signatures
        with zipfile.ZipFile(Path(args.archive).expanduser()) as archive:
            names = {"signature.webp": 1, "seal.webp": "seal"}
            if sorted(archive.namelist()) != sorted(names) or any(
                item.file_size > 10000000 for item in archive.infolist()
            ):
                raise SystemExit("Expected the private signature and seal archive.")
            marks = {slot: archive.read(name) for name, slot in names.items()}
        print("Backup:", st.snapshot("before-marks"))
        with closing(st.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            for slot, raw in marks.items():
                signatures.replace(db, slot, BytesIO(raw))
            db.execute("UPDATE meta SET v=CAST(v AS INTEGER)+1 WHERE k='revision'")
            db.execute("INSERT INTO audit(actor,event,detail) VALUES(?,?,?)",
                       ("operator", "install_marks", "Signature 1 and invoice seal"))
        print("Installed signature 1 and seal in", st.DB)
    elif args.action == "disable":
        with closing(st.connect()) as db:
            db.execute("DELETE FROM users WHERE name=?", (args.username.lower(),))
    elif args.action == "daily":
        print(st.snapshot())
    elif args.action == "backup":
        print(st.snapshot("manual"))
    elif args.action == "restore":
        restore(args.file)
    elif args.action == "status":
        with closing(st.connect()) as db:
            print(
                "Storage:",
                st.DB,
                "Integrity:",
                db.execute("PRAGMA quick_check").fetchone()[0],
            )
            for table in ("users", "docs", "files", "audit", "refund_batches", "refund_claims", "refund_documents", "refund_cheques"):
                print(table, db.execute("SELECT count(*) FROM " + table).fetchone()[0])
    elif args.action == "migrate":
        from uta import web as app

        st.migrate(app, args.source)
        print("Migration complete.", st.snapshot("after-import"))
    elif args.action == "run":
        from uta import web as app

        app.app.run(host="127.0.0.1", port=int(os.getenv("PORT", "5000")), debug=False)


if __name__ == "__main__":
    main()
