"""Run with Python 3.12 from the extracted release. Never write to the source."""
import argparse
import os
from pathlib import Path
import subprocess
import sys
import tarfile
from datetime import datetime

ROOT = Path(__file__).resolve().parent


def run(*args):
    subprocess.run(args, cwd=ROOT, check=True)


def snapshot(source, data):
    dest = ROOT.parent / ("uta-backup-" + datetime.now().strftime("%Y%m%d-%H%M%S-%f") + ".tar.gz")
    def include(info):
        if set(Path(info.name).parts) & {".venv","venv","__pycache__",".git","node_modules"}:
            return None
        return info
    with tarfile.open(dest, "x:gz") as archive:
        archive.add(source, arcname="source", filter=include)
        if (data / "uta.sqlite3").is_file() and not data.is_relative_to(source):
            archive.add(data, arcname="external-private", filter=include)
    with tarfile.open(dest, "r:gz") as archive:
        names = set()
        for entry in archive:
            names.add(entry.name)
            if entry.isfile():
                with archive.extractfile(entry) as stream:
                    while stream.read(1024 * 1024):
                        pass
        if (data / "uta.sqlite3").is_file():
            if not any(n.endswith("/uta.sqlite3") for n in names):
                raise SystemExit("Missing database in backup. Upgrade cancelled.")
        elif "source/app.py" not in names:
            raise SystemExit("Missing original app.py. Upgrade cancelled.")
    print("Private backup saved. Keep it offline.", dest, flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", nargs="?", type=Path)
    parser.add_argument("--hosted", action="store_true")
    parser.add_argument("--prompt", action="store_true")
    parser.add_argument("--original", type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    if sys.version_info < (3, 11):
        raise SystemExit("Use Python 3.12.")
    if (ROOT / "private").exists():
        raise SystemExit("Existing UTA installation found. Use a fresh extraction folder.")
    if not args.source and sys.platform == "darwin" and not args.hosted:
        result = subprocess.check_output(["osascript","-e",
            'POSIX path of (choose folder with prompt "Choose your current UTA folder with the latest records")'], text=True)
        args.source = Path(result.strip())
    if not args.source:
        parser.error("Pass the absolute path to your old project folder.")
    source = args.source.expanduser().resolve(strict=True)
    if not source.is_dir() or ROOT.is_relative_to(source) or source.is_relative_to(ROOT):
        raise SystemExit("Use separate folders for the previous and new releases.")
    os.environ.pop("UTA_DATA_DIR", None)
    os.environ.pop("UTA_LOCAL_HTTP", None)
    env = ROOT / ".venv"
    py = env / "bin" / "python"
    if not py.exists():
        run(sys.executable,"-m","venv",env)
    run(py,"-m","pip","install","-r","requirements.txt")
    output = subprocess.check_output([py,"-c",
        "from upgrade import locate,Path; import sys; print(locate(Path(sys.argv[1])))",
        source], cwd=ROOT, text=True).strip()
    data = Path(output).resolve()
    sql = (data / "uta.sqlite3").is_file()
    old = any((source / n).is_file() for n in ["months_data.json","cheque_deposits.json","candidate_data/invoices.json","candidate_data/salary_slips.json"])
    if sql == old or (sql and ROOT.is_relative_to(data)):
        raise SystemExit("Source missing or ambiguous. Select the old project or the exact SQLite private folder.")
    print("Source", data if sql else source, "Destination", ROOT / "private", sep="\n")
    if input("Stop all writes to the old site first. Type UPDATE to continue: ").strip() != "UPDATE":
        raise SystemExit("Cancelled before migration.")
    snapshot(source, data)
    options = []
    if args.original:
        options.extend(["--original", args.original.expanduser().resolve(strict=True)])
    if args.prompt:
        options.append("--prompt")
    run(py, "upgrade.py", source, *options)
    run(py, "manage.py", "status")
    if args.hosted:
        run(py, "-c", "from wsgi import application; assert application.test_client().get('/login',base_url='https://localhost').status_code==200")
        print("Staging check passed. The live website has not been switched.")
        print("Web app source and working directory", ROOT)
        print("Virtualenv",env)
        print("Static mapping /static/",ROOT / "uta/static")
        print("PythonAnywhere WSGI configuration (save the previous file first)")
        print("import sys\nsys.path.insert(0, " + repr(str(ROOT)) + ")\nfrom wsgi import application")
    else:
        print("Open http://127.0.0.1:5050/login",flush=True)
        os.environ["PORT"]="5050"
        os.chdir(ROOT)
        os.execv(str(py),[str(py),"manage.py","run"])


if __name__ == "__main__":
    main()
