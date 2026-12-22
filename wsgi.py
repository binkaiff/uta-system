"""Hosted WSGI entry point. Never start the Flask development server here."""
import os
from pathlib import Path

root = Path(__file__).resolve().parent
os.environ["UTA_LOCAL_HTTP"] = "0"
os.environ["UTA_DATA_DIR"] = str(root / "private")
if not (root / "private" / "uta.sqlite3").is_file():
    raise RuntimeError("Complete the offline upgrade before starting the web app.")
from uta.web import app as application
