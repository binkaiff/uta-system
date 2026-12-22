"""Workspace isolation and private profile delivery on an isolated database."""
from tests import test_system as suite
from uta.legacy import import_logins
import unittest
import secrets
from contextlib import closing


class ProfileTests(unittest.TestCase):
    def test_workspace_signins(self):
        client = suite.Test()
        client.c = suite.a.app.test_client()
        client.refresh()
        self.assertEqual(client.c.get("/profile-photo").status_code, 401)
        first, second = secrets.token_urlsafe(20), secrets.token_urlsafe(20)
        settings = ({"kaiff":first, "thanzeel":first}, {"kaiff","thanzeel","firnas"}, second)
        with closing(suite.st.connect()) as db:
            import_logins(db, settings, suite.st.PH)
        from PIL import Image
        profiles = suite.st.HOME / "profiles"
        profiles.mkdir(exist_ok=True)
        for index, user in enumerate(settings[1]):
            Image.new("RGB", (24, 24), (80*index, 90, 120)).save(profiles / (user + ".png"))
        for name, system, pwd in [
            ("kaiff","candidate",first), ("kaiff","accounts",second),
            ("firnas","accounts",second)
        ]:
            client.send("/login", dict(username=name, password=pwd, system=system), 401)
        for name, system, pwd in [
            ("kaiff","accounts",first), ("thanzeel","accounts",first),
            ("kaiff","candidate",second), ("firnas","candidate",second),
            ("thanzeel","candidate",second)
        ]:
            client.send("/login", dict(username=name, password=pwd, system=system))
            with client.c.get("/profile-photo?workspace="+system) as photo:
                self.assertEqual(photo.status_code, 200)
                self.assertEqual(photo.data, (profiles / (name+".png")).read_bytes())
            self.assertEqual(client.c.get("/static/"+name+".png").status_code,404)
