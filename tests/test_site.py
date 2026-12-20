"""Tests that need no realm: SRP6, input rules, limits, and the HTTP flows
against a stand-in database.

    .venv/bin/python -m unittest discover -s tests
"""

from __future__ import annotations

import http.client
import re
import struct
import tempfile
import threading
import unittest
import urllib.parse
from http.server import ThreadingHTTPServer
from pathlib import Path

from wowsite import gamedata as gd
from wowsite import security as sec
from wowsite import srp6, web


class Srp6(unittest.TestCase):
    def test_round_trip_ignores_case(self):
        s, v = srp6.make("Player", "Hunter-2")
        self.assertTrue(srp6.check("PLAYER", "hunter-2", s, v))
        self.assertFalse(srp6.check("PLAYER", "hunter-3", s, v))
        self.assertFalse(srp6.check("PLAYER2", "hunter-2", s, v))

    def test_stored_format(self):
        s, v = srp6.make("A", "B")
        self.assertEqual(len(s), 64)                  # top bit set: 32 bytes
        self.assertRegex(s + v, r"^[0-9A-F]+$")
        self.assertEqual(len(v) % 2, 0)

    def test_known_answer(self):
        # Fixed by hand from the core's formula so a refactor can't drift.
        salt = int("F" * 64, 16)
        h = srp6.hashlib.sha1(b"TEST:PASS").digest()
        x = int.from_bytes(srp6.hashlib.sha1(salt.to_bytes(32, "little") + h).digest(),
                           "little")
        self.assertEqual(srp6.verifier("test", "pass", salt), pow(7, x, srp6.N))

    def test_garbage_rows(self):
        self.assertFalse(srp6.check("A", "B", "", ""))
        self.assertFalse(srp6.check("A", "B", "zz", "11"))
        self.assertFalse(srp6.check("A", "B", "0", "11"))


class Rules(unittest.TestCase):
    def test_usernames(self):
        ok = lambda n: sec.username_problem(n, "RNDBOT") == ""
        self.assertTrue(ok("Kritik"))
        self.assertTrue(ok("abc123"))
        for bad in ["ab", "a" * 17, "has space", "naïve", "rndbot12", "x;DROP"]:
            self.assertFalse(ok(bad), bad)

    def test_passwords(self):
        self.assertEqual(sec.password_problem("Secret-1", "user"), "")
        for bad in ["short", "x" * 17, "has space1", "pässword1"]:
            self.assertNotEqual(sec.password_problem(bad, "user"), "", bad)
        self.assertNotEqual(sec.password_problem("username", "UserName"), "")

    def test_rate_limit(self):
        rl = sec.RateLimit(2, 60)
        self.assertFalse(rl.blocked("k"))
        rl.hit("k"); rl.hit("k")
        self.assertTrue(rl.blocked("k"))
        self.assertFalse(rl.blocked("other"))
        rl.clear("k")
        self.assertFalse(rl.blocked("k"))

    def test_session_rotate(self):
        ss = sec.Sessions()
        a = ss.new()
        b = ss.rotate(a)
        self.assertIsNone(ss.get(a.token))
        self.assertIs(ss.get(b.token), b)
        self.assertNotEqual(a.csrf, b.csrf)
        self.assertFalse(sec.csrf_ok(b, a.csrf))
        self.assertTrue(sec.csrf_ok(b, b.csrf))


class Dates(unittest.TestCase):
    def test_stamp(self):
        from datetime import datetime
        self.assertEqual(web.stamp(datetime(2026, 12, 5, 9, 30)), "5 December 2026")
        self.assertRegex(web.stamp(1_765_000_000), r"^\d{1,2} [A-Z][a-z]{2} \d{4}, \d\d:\d\d$")
        self.assertEqual(web.stamp(0), "never")

    def test_no_glibc_only_strftime(self):
        # glibc-only no-padding formats raise ValueError on Windows (account page broke).
        for f in Path(web.__file__).parent.glob("*.py"):
            self.assertNotRegex(f.read_text(), r"%-[a-zA-Z]", f.name)


class Files(unittest.TestCase):
    def test_area_table(self):
        strings = b"\0Elwynn Forest\0"
        rec = [12] + [0] * 10 + [1] + [0] * 13
        data = (struct.pack("<4s4I", b"WDBC", 1, 25, 100, len(strings))
                + struct.pack("<25I", *rec) + strings)
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "AreaTable.dbc").write_bytes(data)
            files = gd.RealmFiles(Path(d), None, None, None)
            self.assertEqual(files.zone(12), "Elwynn Forest")
            self.assertEqual(files.zone(99), "Unknown")

    def test_conf_allow_list(self):
        with tempfile.TemporaryDirectory() as d:
            conf = Path(d) / "mangosd.conf"
            conf.write_text('LoginDatabaseInfo = "h;1;u;SECRET;db"\n'
                            "Rate.XP.Kill = 8\nMotd = \"Hi\"\n")
            got = gd.RealmFiles(None, conf, None, None).conf()
            self.assertEqual(got, {"Rate.XP.Kill": "8", "Motd": "Hi"})

    def test_guide_sections(self):
        with tempfile.TemporaryDirectory() as d:
            g = Path(d) / "g.html"
            g.write_text(
                '<section id="at-a-glance"><div class="rail"><h2>At a glance</h2>'
                '</div><div class="body"><p>See <a href="#running-the-server">x</a>,'
                ' <a href="#known-limits">y</a>, <a href="OTHER.md">z</a>.</p></div>'
                '</section><section id="known-limits"><div class="rail"><h2>Known'
                ' limits</h2></div><div class="body"><p>k</p></div></section>'
                '<section id="running-the-server"><h2>Admin</h2></section>')
            guide = gd.RealmFiles(None, None, None, g).guide()
            self.assertEqual([s for s, _, _ in guide], ["at-a-glance", "known-limits"])
            body = guide[0][2]
            self.assertIn('<a href="#known-limits">y</a>', body)
            self.assertNotIn("running-the-server", body)
            self.assertNotIn("OTHER.md", body)


# --- HTTP flows against a stand-in database ----------------------------------

class FakeDb:
    def __init__(self):
        self.accounts: dict[str, dict] = {}
        self.chars = {1: {"guid": 1, "account": 100, "name": "Other"}}

    def realm(self):
        return {"id": 1, "name": "Test", "address": "127.0.0.1", "port": 1}

    def population(self):
        return {"accounts": len(self.accounts), "characters": 0,
                "players_online": 0, "bots": 0, "bots_online": 0}

    def online_players(self):
        return []

    def account_exists(self, name):
        return name.upper() in self.accounts

    def create_account(self, name, password):
        s, v = srp6.make(name, password)
        acct = {"id": len(self.accounts) + 1, "username": name.upper(), "s": s, "v": v,
                "joindate": None}
        self.accounts[name.upper()] = acct
        return acct["id"]

    def authenticate(self, name, password):
        a = self.accounts.get(name.upper())
        if a and srp6.check(name, password, a["s"], a["v"]):
            return a
        return None

    def account_info(self, account_id):
        for a in self.accounts.values():
            if a["id"] == account_id:
                return {**a, "ban": None}
        return None

    def characters(self, account_id):
        return []

    def character(self, account_id, guid):
        c = self.chars.get(guid)
        return c if c and c["account"] == account_id else None


class Http(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cfgfile = Path(cls.tmp.name) / "site.toml"
        cfgfile.write_text('[site]\ntitle = "Test"\n[database]\n'
                           'defaults_file = "/nonexistent"\n'
                           '[realm]\nstatus_host = "127.0.0.1"\nlogin_port = 1\n'
                           '[signup]\naccounts_per_ip_hour = 2\n')
        site = web.Site(web.Config(cfgfile))
        site.db = FakeDb()
        site.status.db = site.db
        web.Handler.site = site
        web.Handler.log_message = lambda *a: None
        cls.site = site
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), web.Handler)
        cls.port = cls.httpd.server_address[1]
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.tmp.cleanup()

    def req(self, method, path, form=None, cookie="", headers=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        h = {"Cookie": cookie} if cookie else {}
        body = None
        if form is not None:
            body = urllib.parse.urlencode(form)
            h["Content-Type"] = "application/x-www-form-urlencoded"
        h.update(headers or {})
        c.request(method, path, body, h)
        r = c.getresponse()
        data = r.read().decode()
        set_cookie = r.getheader("Set-Cookie") or ""
        m = re.match(r"wowsite=([^;]+)", set_cookie)
        return r.status, data, (f"wowsite={m.group(1)}" if m else cookie), r

    def fresh(self, path="/signup"):
        _, body, cookie, _ = self.req("GET", path)
        token = re.search(r'name="csrf" value="([^"]+)"', body).group(1)
        return cookie, token

    def test_pages(self):
        for path in ["/", "/server", "/online", "/connect", "/signup", "/login"]:
            status, body, _, r = self.req("GET", path)
            self.assertEqual(status, 200, path)
            self.assertIn("frame-ancestors 'none'", r.getheader("Content-Security-Policy"))
        self.assertEqual(self.req("GET", "/account")[0], 303)
        self.assertEqual(self.req("GET", "/static/../web.py")[0], 404)
        self.assertEqual(self.req("GET", "/static/style.css")[0], 200)

    def test_csrf_and_origin(self):
        cookie, token = self.fresh()
        form = {"username": "csrfuser", "password": "Secret-1", "password2": "Secret-1"}
        self.assertEqual(self.req("POST", "/signup", {**form, "csrf": "bad"}, cookie)[0], 303)
        self.assertEqual(self.req("POST", "/signup", {**form, "csrf": token}, cookie,
                                  {"Origin": "http://evil.example"})[0], 303)
        self.assertFalse(self.site.db.account_exists("csrfuser"))

    def test_signup_login_and_ownership(self):
        cookie, token = self.fresh()
        form = {"csrf": token, "username": "Hero", "password": "Secret-1",
                "password2": "Secret-1"}
        status, _, cookie2, _ = self.req("POST", "/signup", form, cookie)
        self.assertEqual(status, 303)
        self.assertNotEqual(cookie, cookie2)            # rotated at sign-in
        status, body, _, _ = self.req("GET", "/account", cookie=cookie2)
        self.assertEqual(status, 200)
        self.assertIn("Account HERO created", body)
        # someone else's character is a 404, not a leak
        self.assertEqual(self.req("GET", "/character/1", cookie=cookie2)[0], 404)
        # the old pre-login cookie is dead
        self.assertEqual(self.req("GET", "/account", cookie=cookie)[0], 303)
        # log in again, case-insensitively
        c3, t3 = self.fresh("/login")
        status, _, c4, _ = self.req("POST", "/login", {"csrf": t3, "username": "hero",
                                                      "password": "SECRET-1"}, c3)
        self.assertEqual(status, 303)
        self.assertEqual(self.req("GET", "/account", cookie=c4)[0], 200)

    def test_honeypot(self):
        cookie, token = self.fresh()
        self.req("POST", "/signup", {"csrf": token, "username": "botty",
                                     "password": "Secret-1", "password2": "Secret-1",
                                     "website": "http://spam"}, cookie)
        self.assertFalse(self.site.db.account_exists("botty"))


if __name__ == "__main__":
    unittest.main()


class Credit(unittest.TestCase):
    def render(self, extra):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "site.toml"
            f.write_text('[site]\ntitle = "T"\n' + extra + '[database]\ndefaults_file = "/x"\n')
            site = web.Site(web.Config(f))
            site.status.get = lambda: {"login_up": False, "world_up": False}
            return site.page("Home", "", None)

    def test_credit_with_link(self):
        html = self.render('credit = "Repack by nzkritik"\ncredit_url = "https://github.com/nzkritik"\n')
        self.assertIn('<a href="https://github.com/nzkritik" rel="noopener noreferrer">Repack by nzkritik</a>', html)

    def test_no_credit_by_default(self):
        self.assertNotIn("Repack", self.render(""))

    def test_unsafe_link_dropped(self):
        html = self.render('credit = "<b>x</b>"\ncredit_url = "javascript:alert(1)"\n')
        self.assertNotIn("javascript:", html)
        self.assertIn("&lt;b&gt;x&lt;/b&gt;", html)


class ConfigPaths(unittest.TestCase):
    def test_config_dir_inside_vars(self):
        import tempfile
        with tempfile.TemporaryDirectory() as t:
            cfg = Path(t) / "website" / "site.toml"
            cfg.parent.mkdir()
            cfg.write_text('[vars]\nroot = "${config_dir}/.."\n'
                           '[site]\ntagline = "a \u00b7 b"\n'
                           '[realm]\ndbc_dir = "${root}/dbc"\n', encoding="utf-8")
            c = web.Config(cfg)
            self.assertEqual(c.tagline, "a \u00b7 b")
            self.assertEqual(c.files._zones.path.resolve(), (Path(t) / "dbc" / "AreaTable.dbc").resolve())
