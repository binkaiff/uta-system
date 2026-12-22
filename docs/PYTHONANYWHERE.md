# PythonAnywhere update · existing site

Do the migration once on the machine that holds the authoritative records. If the hosted site contains the latest entries, use its own source folder. Never replace hosted data with an older laptop copy. The following is a staging and cutover guide. PythonAnywhere advises against SQLite in production, particularly with multiple workers on network storage. This build uses SQLite. Test privately with one worker. For multi-user production, plan a supported database migration or local-disk hosting first. A one-worker test does not guarantee production safety.

1. In Web record Python version, source directory, working directory, virtualenv path, static mappings and save the current WSGI file. Check available disk space. Use a Python version supported by the system image and by all dependencies. These examples use Python 3.12. Keep the previous virtualenv intact.
2. Upload a code-only archive named uta-system.zip containing the uta-system folder to your home folder via Files. Open Consoles → Bash. Start in a directory without a previous uta-system extraction. Do not extract inside the old app or a public static mapping.

```bash
cd "$HOME"
umask 077
test ! -e uta-system && unzip uta-system.zip
cd "$HOME/uta-system"
unset UTA_DATA_DIR UTA_LOCAL_HTTP
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
```

3. Pause edits and scheduled jobs. Use a maintenance window. Where available disable the old site, or temporarily replace its saved WSGI configuration with the following maintenance application and reload. Wait for current requests to finish.

```python
def application(environ, start_response):
    start_response("503 Service Unavailable", [("Content-Type", "text/plain"), ("Retry-After", "600")])
    return [b"Maintenance in progress"]
```

4. Replace mysite with the directory recorded in Web. Make a private backup, including the external data folder if configured. Download an independent copy and verify it before changing configuration.

```bash
OLD="$HOME/mysite"
test -d "$OLD" && tar -czf "$HOME/uta-before-$(date +%Y%m%d-%H%M%S).tar.gz" -C "$OLD" .
python upgrade.py "$OLD"
```

For custom SQLite point OLD directly at the directory with uta.sqlite3. For legacy passwords previously set only inside the old WSGI use `python upgrade.py "$OLD" --prompt` instead. To combine SQLite data with original usernames, use the --original command in README with server paths. Keep old password values out of command history. This release does not need them in its WSGI. If the source is on your Mac only, transfer a stopped, verified copy of the complete upgraded private folder securely into a fresh uta-system installation instead of running upgrade twice. Do not expose the folder via static mapping.

5. Run the checks. Do not use manage.py run on the host.

```bash
python manage.py status
python -c "from wsgi import application; print(application.test_client().get('/login', base_url='https://localhost').status_code)"
```

Expect Integrity ok, the correct counts and 200. If any step fails, restore the previous configuration and reload. Resolve issues in a fresh staging directory.

6. In Web, use the same Python version as the virtualenv. Enter absolute paths, replacing YOUR_USER.

| Web setting | Value |
|---|---|
| Source code and working directory | /home/YOUR_USER/uta-system |
| Virtualenv | /home/YOUR_USER/uta-system/.venv |
| Static URL | /static/ |
| Static directory | /home/YOUR_USER/uta-system/uta/static |

Remove obsolete public mappings for sensitive folders. Never map the whole project, private or uta/assets. If the old web app cannot use the required Python version, keep the working site and use a compatible staging web app before switching.

7. In the **Web tab WSGI configuration file**, use the following. Do not overwrite the package's own wsgi.py.

```python
import sys
sys.path.insert(0, "/home/YOUR_USER/uta-system")
from wsgi import application
```

8. Save. Confirm HTTPS is configured, enable Force HTTPS, then Reload. Open the HTTPS login page in a private browser window. Check both workspaces, profiles, records and print previews before allowing edits. If a 500 error appears, inspect the Web error log and remove secrets before sharing any excerpt. Reconfigure backup tasks for the new directory.

## Rollback

Before new writes, restore the previous WSGI, version, virtualenv, mappings and paths, then reload. Once new entries exist, freeze writes and preserve both databases before reconciling changes. Switching WSGI alone will not transfer records. Keep original backups and any private configuration outside public access.

## PythonAnywhere references

- https://help.pythonanywhere.com/pages/Flask/
- https://help.pythonanywhere.com/pages/VirtualEnvForWebsites/
- https://help.pythonanywhere.com/pages/StaticFiles/
- https://help.pythonanywhere.com/pages/ForcingHTTPS/
- https://help.pythonanywhere.com/pages/KindsOfDatabases/
