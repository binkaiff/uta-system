"""One-time import for the original UTA account configuration. Never execute old code."""
import ast
import json
import os
import re
import secrets
from dotenv import dotenv_values


def login_settings(folder, prompt=False):
    cfg = dotenv_values(folder / ".env")
    source = (folder / "app.py").read_text(encoding="utf-8-sig")
    tree = ast.parse(source)
    values = {node.targets[0].id: node.value for node in tree.body
              if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name)}

    def option(node):
        if not isinstance(node, ast.Call) or ast.unparse(node.func) != "os.getenv":
            raise ValueError("Unsupported original configuration")
        key = ast.literal_eval(node.args[0])
        if key not in {"THANZEEL_PASSWORD", "KAIFF_PASSWORD", "CANDIDATE_PASSWORD"}:
            raise ValueError("Unknown login setting")
        if key in os.environ:
            return os.environ[key]
        if key in cfg:
            return cfg[key]
        return ast.literal_eval(node.args[1])

    raw = os.getenv("UTA_USERS_JSON", cfg.get("UTA_USERS_JSON"))
    if raw:
        accounts = {k.lower(): v for k, v in json.loads(raw).items()}
    else:
        record = values["DEFAULT_USERS"]
        accounts = {ast.literal_eval(k): option(v.args[0])
                    for k, v in zip(record.keys, record.values)}
    candidates = set(ast.literal_eval(values["CANDIDATE_USERS"]))
    auth = values["CANDIDATE_PASSWORD"]
    if isinstance(auth.func, ast.Attribute) and auth.func.attr == "strip":
        auth = auth.func.value
    candidate_password = option(auth).strip()
    if prompt:
        import getpass
        for name in accounts:
            entry = getpass.getpass(f"Existing Accounts password for {name} (hidden): ")
            if entry != getpass.getpass("Repeat Accounts password: "):
                raise ValueError("Passwords did not match")
            accounts[name] = entry
    if prompt or not candidate_password:
        import getpass, sys
        if not sys.stdin.isatty():
            raise ValueError("Missing candidate configuration")
        candidate_password = getpass.getpass("Existing Candidate password (hidden): ").strip()
        if candidate_password != getpass.getpass("Repeat Candidate password: ").strip():
            raise ValueError("Passwords did not match")
    if not accounts or not candidates or not candidate_password:
        raise ValueError("Incomplete login configuration")
    if not all(isinstance(v, str) and v for v in accounts.values()):
        raise ValueError("Invalid account settings")
    if not all(re.fullmatch(r"[a-z0-9_.-]{1,40}", k) for k in set(accounts) | candidates):
        raise ValueError("Invalid username")
    return accounts, candidates, candidate_password


def import_logins(db, settings, hasher):
    accounts, candidates, shared = settings
    for name in sorted(set(accounts) | candidates):
        both = name in accounts and name in candidates
        role = "admin" if both else "accounts" if name in accounts else "candidate"
        epoch = secrets.token_hex(12)
        db.execute("DELETE FROM candidate_auth WHERE name=?", (name,))
        db.execute("INSERT OR REPLACE INTO users VALUES(?,?,?,?)",
                   (name, role, hasher.hash(accounts.get(name, shared)), epoch))
        if both:
            db.execute("INSERT INTO candidate_auth VALUES(?,?,?)",
                       (name, epoch, hasher.hash(shared)))
    db.execute("INSERT INTO audit(actor,event) VALUES('cli','legacy logins imported')")
