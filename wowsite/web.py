"""The realm website: a small threaded HTTP server, stdlib plus PyMySQL.

Pages are built here as strings; every value from the database or the
visitor passes through `e()` (html.escape) on its way into markup.
"""

from __future__ import annotations

import html
import ipaddress
import json
import mimetypes
import socket
import sys
import threading
import time
import tomllib
import traceback
import urllib.parse
from datetime import datetime
from http import cookies
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import gamedata as gd
from . import security as sec
from .db import Db, DbConfig, DbError

HERE = Path(__file__).resolve().parent
STATIC = HERE / "static"
COOKIE = "wowsite"
MAX_BODY = 8 * 1024

CSP = ("default-src 'self'; img-src 'self' data:; script-src 'self'; "
       "style-src 'self' https://fonts.googleapis.com; "
       "font-src https://fonts.gstatic.com; form-action 'self'; "
       "frame-ancestors 'none'; base-uri 'none'; object-src 'none'")


def e(value) -> str:
    return html.escape("" if value is None else str(value), quote=True)


# --- configuration ------------------------------------------------------------

class Config:
    def __init__(self, path: Path):
        raw = tomllib.loads(path.read_text(encoding="utf-8-sig"))
        # ${config_dir} may appear inside other [vars] (root = "${config_dir}/..")
        config_dir = str(path.resolve().parent)
        vars_ = {k: str(v).replace("${config_dir}", config_dir)
                 for k, v in raw.get("vars", {}).items()}
        vars_.setdefault("config_dir", config_dir)

        def p(value) -> Path | None:
            if not value:
                return None
            for k, v in vars_.items():
                value = value.replace("${" + k + "}", v)
            return Path(value).expanduser()

        site = raw.get("site", {})
        self.title = site.get("title", "Classic Realm")
        self.tagline = site.get("tagline", "World of Warcraft 1.12.1")
        self.bind = site.get("bind", "127.0.0.1")
        self.port = int(site.get("port", 8090))
        self.client_note = site.get("client_note", "")
        # Optional footer credit, e.g. who built this copy of the realm.
        self.credit = str(site.get("credit", ""))
        url = str(site.get("credit_url", ""))
        self.credit_url = url if url.startswith(("https://", "http://")) else ""

        dbc = raw.get("database", {})
        realm = raw.get("realm", {})
        self.db = DbConfig(defaults_file=str(p(dbc.get("defaults_file"))),
                           realmd=dbc.get("realmd", "classicrealmd"),
                           characters=dbc.get("characters", "classiccharacters"),
                           world=dbc.get("world", "classicmangos"),
                           realm_id=int(realm.get("id", 1)),
                           bot_prefix=realm.get("bot_prefix", "RNDBOT"))
        self.status_host = realm.get("status_host", "127.0.0.1")
        self.login_port = int(realm.get("login_port", 3724))
        self.files = gd.RealmFiles(p(realm.get("dbc_dir")),
                                   p(realm.get("mangosd_conf")),
                                   p(realm.get("aiplayerbot_conf")),
                                   p(realm.get("guide_html")))

        su = raw.get("signup", {})
        self.signup_enabled = bool(su.get("enabled", True))
        self.signup_attempts = sec.RateLimit(int(su.get("attempts_per_ip_hour", 10)), 3600)
        self.signup_per_ip = sec.RateLimit(int(su.get("accounts_per_ip_hour", 3)), 3600)
        self.signup_total = sec.RateLimit(int(su.get("accounts_per_hour", 30)), 3600)
        self.login_per_ip = sec.RateLimit(10, 900)
        self.login_per_name = sec.RateLimit(5, 900)


# --- live status (cached so a busy page doesn't hammer the ports) -------------

class Status:
    TTL = 10

    def __init__(self, cfg: Config, db: Db):
        self.cfg, self.db = cfg, db
        self._at = 0.0
        self._value: dict = {}
        self._lock = threading.Lock()

    @staticmethod
    def _port_open(host: str, port: int) -> bool:
        try:
            with socket.create_connection((host, port), timeout=1.5):
                return True
        except OSError:
            return False

    def get(self) -> dict:
        with self._lock:
            if time.monotonic() - self._at < self.TTL and self._value:
                return self._value
            v: dict = {"db": True}
            try:
                v["realm"] = self.db.realm() or {}
                v["pop"] = self.db.population()
            except DbError:
                v.update(db=False, realm={}, pop={})
            world_port = int(v["realm"].get("port") or 8085)
            v["login_up"] = self._port_open(self.cfg.status_host, self.cfg.login_port)
            v["world_up"] = self._port_open(self.cfg.status_host, world_port)
            self._value, self._at = v, time.monotonic()
            return v


def is_local_only(address: str) -> bool:
    try:
        return ipaddress.ip_address(address).is_loopback
    except ValueError:
        return address.lower() == "localhost"


def uptime_text(st: dict) -> str:
    """From the start time: the stored uptime only moves every few minutes."""
    start = st["realm"].get("starttime")
    if not st["world_up"] or not start:
        return "—"
    return gd.duration(time.time() - int(start))


# --- page pieces ---------------------------------------------------------------

def coins(copper: int) -> str:
    g, s, c = gd.money(copper)
    parts = []
    if g:
        parts.append(f'<span class="coin gold">{g:,}</span>')
    if g or s:
        parts.append(f'<span class="coin silver">{s}</span>')
    parts.append(f'<span class="coin copper">{c}</span>')
    return "".join(parts)


def who(row: dict) -> str:
    """Level · race · class line with the class colour."""
    cls = gd.CLASS_KEYS.get(row["class"], "")
    return (f'Level {e(row["level"])} {e(gd.RACES.get(row["race"], "?"))} '
            f'<span class="cls-{cls}">{e(gd.CLASSES.get(row["class"], "?"))}</span>')


def faction_badge(race: int) -> str:
    f = gd.faction(race)
    return f'<span class="faction {f}">{f.title()}</span>'


def stamp(ts) -> str:
    # No-padding day formats (percent, dash, d) are glibc-only: ValueError on Windows.
    if isinstance(ts, datetime):
        return f"{ts.day} {ts:%B %Y}"
    if ts:
        d = datetime.fromtimestamp(int(ts))
        return f"{d.day} {d:%b %Y, %H:%M}"
    return "never"


class Site:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.db = Db(cfg.db)
        self.status = Status(cfg, self.db)
        self.sessions = sec.Sessions()
        self.static = {p.name: p for p in STATIC.iterdir() if p.is_file()}

    # --- layout -------------------------------------------------------------

    def page(self, title: str, body: str, sess: sec.Session | None,
             active: str = "") -> str:
        cfg, st = self.cfg, self.status.get()
        up = st["login_up"] and st["world_up"]
        credit = ""
        if cfg.credit:
            credit = (f' <a href="{e(cfg.credit_url)}" rel="noopener noreferrer">{e(cfg.credit)}</a>.'
                      if cfg.credit_url else f" {e(cfg.credit)}.")
        nav = [("/", "Home"), ("/server", "Server"), ("/online", "Who's online"),
               ("/connect", "Connect")]
        links = "".join(
            f'<a href="{h}"{" class=on" if active == h else ""}>{t}</a>'
            for h, t in nav)
        if sess and sess.account_id:
            acct = (f'<a href="/account"{" class=on" if active == "/account" else ""}>'
                    f'{e(sess.username.title())}</a>'
                    f'<form method="post" action="/logout" class="inline">'
                    f'<input type="hidden" name="csrf" value="{e(sess.csrf)}">'
                    f'<button class="linkish">Log out</button></form>')
        else:
            acct = (f'<a href="/login"{" class=on" if active == "/login" else ""}>Log in</a>'
                    f'<a href="/signup" class="cta">Create account</a>')
        flash = ""
        if sess and sess.flash:
            flash = f'<div class="flash">{e(sess.flash)}</div>'
            sess.flash = ""
        return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{e(title)} · {e(cfg.title)}</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Cinzel:wght@500;700;900&family=Crimson+Pro:ital,wght@0,400;0,600;1,400&display=swap">
<link rel="stylesheet" href="/static/style.css">
<link rel="icon" href="/static/favicon.ico" sizes="any">
<link rel="icon" href="/static/emblem.png" type="image/png">
<link rel="apple-touch-icon" href="/static/apple-touch-icon.png">
<script src="/static/site.js" defer></script>
</head>
<body>
<header class="masthead">
  <div class="wrap">
    <a href="/" aria-hidden="true" tabindex="-1"><img class="emblem" src="/static/emblem.png" alt="" width="84" height="84"></a>
    <a class="wordmark" href="/">{e(cfg.title)}</a>
    <p class="tagline">{e(cfg.tagline)}</p>
    <span class="pill {"up" if up else "down"}" data-live="pill">{"Realm online" if up else "Realm offline"}</span>
  </div>
</header>
<nav class="mainnav"><div class="wrap">
  <div class="links">{links}</div><div class="acct">{acct}</div>
</div></nav>
<main class="wrap">{flash}{body}</main>
<footer><div class="wrap">{e(cfg.title)} · a private World of Warcraft 1.12.1 realm on CMaNGOS.{credit}
World of Warcraft is a trademark of Blizzard Entertainment; this site is not affiliated with it.</div></footer>
</body>
</html>"""

    # --- pages --------------------------------------------------------------

    def connect_box(self, st: dict) -> str:
        address = st["realm"].get("address") or "127.0.0.1"
        line = f"set realmlist {address}"
        note = ""
        if is_local_only(address):
            note = ('<p class="warn">The realm is open to this computer only right now. '
                    'Players on other machines can connect once the admin switches it '
                    'to <em>Open to LAN</em>.</p>')
        return f"""<div class="realmlist">
  <code id="realmlist">{e(line)}</code>
  <button type="button" class="copy" data-copy="realmlist">Copy</button>
</div>{note}"""

    def home(self, sess) -> str:
        st, conf = self.status.get(), self.cfg.files.conf()
        realm, pop = st["realm"], st["pop"]
        uptime = uptime_text(st)
        motd = conf.get("Motd", "")

        def tile(label, value, live=""):
            attr = f' data-live="{live}"' if live else ""
            return f'<div class="tile"><span{attr}>{value}</span><small>{label}</small></div>'

        def light(ok):
            return (f'<b class="{"ok" if ok else "bad"}">{"Online" if ok else "Offline"}</b>')

        tiles = "".join([
            tile("Login server", light(st["login_up"]), "login"),
            tile("World server", light(st["world_up"]), "world"),
            tile("Uptime", e(uptime), "uptime"),
            tile("Players online", e(pop.get("players_online", "—")), "players"),
            tile("Bots in the world", e(pop.get("bots_online", "—")), "bots"),
            tile("Accounts", e(pop.get("accounts", "—")), "accounts"),
        ])
        rates = self.rate_rows(conf, short=True)
        dbwarn = ("" if st["db"] else
                  '<p class="warn">The realm database is not answering, so some '
                  'figures are missing.</p>')
        return f"""
<section class="hero">
  <h1>Realm status</h1>
  {f'<p class="motd">“{e(motd)}”</p>' if motd else ""}
  {dbwarn}
  <div class="tiles">{tiles}</div>
</section>
<div class="grid2">
  <section class="card">
    <h2>Join the realm</h2>
    <ol class="steps">
      <li><a href="/signup">Create an account</a> here.</li>
      <li>Point your 1.12.1 client at the realm:</li>
    </ol>
    {self.connect_box(st)}
    <p class="small">More detail, and how to get the client, on <a href="/connect">Connect</a>.</p>
  </section>
  <section class="card">
    <h2>Rates</h2>
    <table class="kv">{rates}</table>
    <p class="small">Everything that's different here: <a href="/server">Server</a>.</p>
  </section>
</div>
<section class="card">
  <h2>Who's online <small><a href="/online">full list</a></small></h2>
  {self.player_table(limit=10)}
</section>"""

    def rate_rows(self, conf: dict, short: bool = False) -> str:
        rows = []
        brief = {"Rate.XP.Kill", "Rate.XP.Quest", "Rate.XP.Explore",
                 "Rate.Drop.Money", "Rate.Talent", "MaxPlayerLevel"}
        for key, label, unit in gd.RATE_KEYS:
            if short and key not in brief:
                continue
            if key == "Motd" or key not in conf:
                continue
            val = conf[key]
            rows.append(f"<tr><th>{e(label)}</th><td>{e(unit)}{e(val)}</td></tr>")
        bots = conf.get("AiPlayerbot.MaxRandomBots")
        if bots:
            rows.append(f"<tr><th>Playerbots</th><td>up to {e(bots)}</td></tr>")
        return "".join(rows)

    def player_table(self, limit: int | None = None) -> str:
        try:
            rows = self.db.online_players()
        except DbError:
            return '<p class="muted">The player list is unavailable right now.</p>'
        st = self.status.get()
        bots = st["pop"].get("bots_online", 0)
        if not rows:
            return (f'<p class="muted">No players online right now'
                    f'{f" — {bots} bots are out adventuring" if bots else ""}.</p>')
        shown = rows[:limit] if limit else rows
        body = "".join(
            f'<tr><td class="name">{e(r["name"])}</td><td>{faction_badge(r["race"])}</td>'
            f'<td>{who(r)}</td><td>{e(self.cfg.files.zone(r["zone"]))}</td></tr>'
            for r in shown)
        more = (f'<p class="small">and {len(rows) - len(shown)} more.</p>'
                if len(shown) < len(rows) else "")
        return (f'<div class="tablewrap"><table class="list"><tr><th>Name</th>'
                f'<th>Faction</th><th>Character</th><th>Zone</th></tr>{body}</table>'
                f'</div>{more}<p class="small">{e(bots)} playerbots online as well.</p>')

    def online(self, sess) -> str:
        pop = self.status.get()["pop"]
        return f"""<section class="card">
<h1>Who's online</h1>
<p class="muted">{e(pop.get("players_online", 0))} players and
{e(pop.get("bots_online", 0))} playerbots. Bots aren't listed.</p>
{self.player_table()}
</section>"""

    def server(self, sess) -> str:
        conf = self.cfg.files.conf()
        guide = self.cfg.files.guide()
        toc = "".join(f'<li><a href="#{e(sid)}">{e(t)}</a></li>' for sid, t, _ in guide)
        sections = "".join(
            f'<section class="card guide" id="{e(sid)}"><h2>{e(t)}</h2>{body}</section>'
            for sid, t, body in guide)
        return f"""<section class="card">
<h1>About the server</h1>
<p>A World of Warcraft 1.12.1 realm on CMaNGOS Classic, tuned so one person or
a small group can see the whole game, with playerbots to fill the world.</p>
<div class="grid2">
  <div><h2>Rates</h2><table class="kv">{self.rate_rows(conf)}</table>
  <p class="small">Read live from the server's configuration.</p></div>
  <div><h2>In this guide</h2><ul class="toc">{toc}</ul></div>
</div>
</section>
{sections}"""

    def connect(self, sess) -> str:
        st = self.status.get()
        note = e(self.cfg.client_note) if self.cfg.client_note else (
            "Ask the realm's admin for a copy of the 1.12.1 client.")
        return f"""<section class="card">
<h1>Connect</h1>
<ol class="steps big">
  <li><strong>Get the client.</strong> The realm runs patch 1.12.1 (build 5875);
  no other version can log in. {note}</li>
  <li><strong>Make an account</strong> on the <a href="/signup">sign-up page</a>.</li>
  <li><strong>Point the client at the realm.</strong> Open <code>realmlist.wtf</code>
  in the game folder and replace what's there with:
  {self.connect_box(st)}
  Players with the <em>WoW Launcher</em> can pick the server from its list instead.</li>
  <li><strong>Coming from another realm?</strong> Delete the <code>WDB</code> folder
  in the game folder first (the launcher's <em>Clear cache</em> does the same), or
  you'll see other realms' item and quest data.</li>
  <li><strong>Log in</strong> with the account name and password you chose here.</li>
</ol>
</section>"""

    def form_page(self, sess, kind: str, error: str = "", username: str = "") -> str:
        if kind == "signup":
            if not self.cfg.signup_enabled:
                return ('<section class="card narrow"><h1>Create an account</h1>'
                        '<p>Sign-ups are closed at the moment.</p></section>')
            extra = """
  <label>Confirm password<input type="password" name="password2" required
    maxlength="16" autocomplete="new-password"></label>
  <label class="hp" aria-hidden="true">Website<input name="website" tabindex="-1"
    autocomplete="off"></label>"""
            title, button, pw_ac = "Create an account", "Create account", "new-password"
            intro = ("<p class=\"muted\">This is your game login. Names are 3–16 letters "
                     "or digits; passwords 6–16 characters. The game ignores case in both.</p>")
            foot = '<p class="small">Already have one? <a href="/login">Log in</a>.</p>'
        else:
            extra = ""
            title, button, pw_ac = "Log in", "Log in", "current-password"
            intro = '<p class="muted">Use your game account to see your characters.</p>'
            foot = '<p class="small">No account yet? <a href="/signup">Create one</a>.</p>'
        err = f'<p class="error">{e(error)}</p>' if error else ""
        return f"""<section class="card narrow">
<h1>{title}</h1>
{intro}{err}
<form method="post" action="/{kind}" class="stack">
  <input type="hidden" name="csrf" value="{e(sess.csrf)}">
  <label>Account name<input name="username" required maxlength="16"
    value="{e(username)}" autocomplete="username" autocapitalize="characters"
    spellcheck="false"></label>
  <label>Password<input type="password" name="password" required maxlength="16"
    autocomplete="{pw_ac}"></label>{extra}
  <button class="primary">{button}</button>
</form>
{foot}
</section>"""

    def account(self, sess) -> str:
        info = self.db.account_info(sess.account_id)
        if info is None:
            return '<section class="card"><p>This account no longer exists.</p></section>'
        chars = self.db.characters(sess.account_id)
        ban = ""
        if info.get("ban"):
            b = info["ban"]
            ban = (f'<p class="error">This account is banned'
                   f'{": " + e(b["reason"]) if b.get("reason") else ""}.</p>')
        if chars:
            cards = "".join(f"""
<a class="char {gd.faction(c["race"])}" href="/character/{int(c["guid"])}">
  <span class="cname cls-{gd.CLASS_KEYS.get(c["class"], "")}">{e(c["name"])}</span>
  <span>{who(c)}</span>
  <span class="muted">{e(self.cfg.files.zone(c["zone"]))}</span>
  <span>{coins(c["money"])}</span>
  {'<span class="pill up small">online</span>' if c["online"] else ""}
</a>""" for c in chars)
            body = f'<div class="chars">{cards}</div>'
        else:
            body = ('<p class="muted">No characters yet: log in to the game and '
                    'make one.</p>')
        return f"""<section class="card">
<h1>{e(info["username"].title())}</h1>
<p class="muted">Account created {e(stamp(info["joindate"]))}.</p>{ban}
<h2>Characters</h2>{body}
</section>"""

    def character(self, sess, guid: int) -> str | None:
        c = self.db.character(sess.account_id, guid)
        if c is None:
            return None
        gear_by_slot = {g["slot"]: g for g in c["gear"]}
        rows = []
        for slot, name in enumerate(gd.SLOTS):
            g = gear_by_slot.get(slot)
            if g:
                q = gd.QUALITY.get(g["quality"], "common")
                item = (f'<a class="q-{q}" href="https://www.wowhead.com/classic/item={int(g["entry"])}"'
                        f' rel="noopener noreferrer" target="_blank">{e(g["name"])}</a>'
                        f' <small class="muted">ilvl {e(g["ilvl"])}</small>')
            else:
                item = '<span class="muted">—</span>'
            rows.append(f"<tr><th>{e(name)}</th><td>{item}</td></tr>")
        facts = [
            ("Zone", e(self.cfg.files.zone(c["zone"]))),
            ("Guild", e(c["guild"]) if c["guild"] else '<span class="muted">none</span>'),
            ("Gold", coins(c["money"])),
            ("Played", e(gd.duration(c["totaltime"]))),
            ("This level", e(gd.duration(c["leveltime"]))),
            ("Last seen", "online now" if c["online"] else e(stamp(c["logout_time"]))),
            ("Honorable kills", e(c["stored_honorable_kills"])),
        ]
        facts_html = "".join(f"<tr><th>{k}</th><td>{v}</td></tr>" for k, v in facts)
        return f"""<p class="small"><a href="/account">← All characters</a></p>
<section class="card charsheet {gd.faction(c["race"])}">
  <h1 class="cls-{gd.CLASS_KEYS.get(c["class"], "")}">{e(c["name"])}</h1>
  <p>{who(c)} {faction_badge(c["race"])}</p>
  <div class="grid2">
    <div><h2>Details</h2><table class="kv">{facts_html}</table></div>
    <div><h2>Equipment</h2><table class="kv gear">{"".join(rows)}</table></div>
  </div>
</section>"""


# --- HTTP plumbing -------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    site: Site
    server_version = "wowsite"
    sys_version = ""

    def log_message(self, fmt, *args):            # quieter, one line per request
        sys.stderr.write(f"{self.address_string()} {fmt % args}\n")

    # session from the cookie; a new anonymous one when needed
    def _session(self, create: bool) -> tuple[sec.Session | None, bool]:
        jar = cookies.SimpleCookie()
        try:
            jar.load(self.headers.get("Cookie", ""))
        except cookies.CookieError:
            pass
        token = jar[COOKIE].value if COOKIE in jar else None
        sess = self.site.sessions.get(token)
        if sess is None and create:
            return self.site.sessions.new(), True
        return sess, False

    def _send(self, code: int, body: bytes, ctype: str,
              sess: sec.Session | None = None, set_cookie: bool = False,
              extra: dict | None = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Content-Security-Policy", CSP)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header("X-Frame-Options", "DENY")
        if ctype.startswith("text/html"):
            self.send_header("Cache-Control", "no-store")
        if sess is not None and set_cookie:
            self.send_header("Set-Cookie", f"{COOKIE}={sess.token}; Path=/; HttpOnly; "
                                           "SameSite=Strict")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _html(self, code, title, body, sess, new, active=""):
        page = self.site.page(title, body, sess, active).encode()
        self._send(code, page, "text/html; charset=utf-8", sess, new)

    def _redirect(self, to: str, sess=None, new=False):
        self._send(303, b"", "text/plain", sess, new, {"Location": to})

    def _not_found(self, sess, new):
        self._html(404, "Not found", '<section class="card"><h1>Not found</h1>'
                   '<p>There is nothing at this address.</p></section>', sess, new)

    def _db_down(self, sess, new):
        self._html(503, "Unavailable", '<section class="card"><h1>Realm database '
                   'unavailable</h1><p>The realm’s database is not answering. Try again '
                   'in a minute.</p></section>', sess, new)

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        try:
            self._get()
        except DbError:
            sess, new = self._session(True)
            self._db_down(sess, new)
        except Exception:                                   # noqa: BLE001
            traceback.print_exc()
            self._send(500, b"Internal error", "text/plain")

    def do_POST(self):
        try:
            self._post()
        except DbError:
            traceback.print_exc()
            sess, new = self._session(True)
            self._db_down(sess, new)
        except Exception:                                   # noqa: BLE001
            traceback.print_exc()
            self._send(500, b"Internal error", "text/plain")

    def _get(self):
        url = urllib.parse.urlsplit(self.path)
        path = url.path
        site = self.site

        if path.startswith("/static/"):
            f = site.static.get(path[len("/static/"):])
            if f is None:
                return self._send(404, b"not found", "text/plain")
            ctype = mimetypes.guess_type(f.name)[0] or "application/octet-stream"
            if ctype.startswith("text/") or ctype.endswith("javascript"):
                ctype += "; charset=utf-8"
            return self._send(200, f.read_bytes(), ctype,
                              extra={"Cache-Control": "max-age=300"})

        if path == "/api/status":
            st = site.status.get()
            realm, pop = st["realm"], st["pop"]
            out = {"login_up": st["login_up"], "world_up": st["world_up"],
                   "uptime": uptime_text(st),
                   "players_online": pop.get("players_online"),
                   "bots_online": pop.get("bots_online"),
                   "accounts": pop.get("accounts")}
            return self._send(200, json.dumps(out).encode(), "application/json")

        sess, new = self._session(True)
        if path == "/":
            return self._html(200, "Home", site.home(sess), sess, new, "/")
        if path == "/server":
            return self._html(200, "Server", site.server(sess), sess, new, "/server")
        if path == "/online":
            return self._html(200, "Who's online", site.online(sess), sess, new, "/online")
        if path == "/connect":
            return self._html(200, "Connect", site.connect(sess), sess, new, "/connect")
        if path in ("/signup", "/login"):
            if sess.account_id:
                return self._redirect("/account", sess, new)
            title = "Create an account" if path == "/signup" else "Log in"
            return self._html(200, title, site.form_page(sess, path[1:]), sess, new, path)
        if path == "/account" or path.startswith("/character/"):
            if not sess.account_id:
                return self._redirect("/login", sess, new)
            if path == "/account":
                return self._html(200, "Your account", site.account(sess), sess, new,
                                  "/account")
            tail = path[len("/character/"):]
            if not tail.isdigit() or len(tail) > 10:
                return self._not_found(sess, new)
            body = site.character(sess, int(tail))
            if body is None:
                return self._not_found(sess, new)
            return self._html(200, "Character", body, sess, new, "/account")
        return self._not_found(sess, new)

    def _same_origin(self) -> bool:
        """Belt and braces with SameSite + CSRF tokens: a browser's Origin (or
        Referer) must name this host if it sends one."""
        host = self.headers.get("Host", "")
        for header in ("Origin", "Referer"):
            val = self.headers.get(header)
            if val:
                return urllib.parse.urlsplit(val).netloc == host
        return True

    def _form(self) -> dict[str, str] | None:
        if not self.headers.get("Content-Type", "").startswith(
                "application/x-www-form-urlencoded"):
            return None
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            return None
        if length < 0 or length > MAX_BODY:
            return None
        raw = self.rfile.read(length).decode("utf-8", "replace")
        parsed = urllib.parse.parse_qs(raw, keep_blank_values=True, max_num_fields=20)
        return {k: v[0] for k, v in parsed.items()}

    def _post(self):
        path = urllib.parse.urlsplit(self.path).path
        site, cfg = self.site, self.site.cfg
        sess, new = self._session(True)
        form = self._form()
        if form is None or not self._same_origin() or not sec.csrf_ok(
                sess, form.get("csrf", "")):
            # Usually an old tab after a restart: send them back to a fresh form.
            sess.flash = "That form had expired. Please try again."
            back = path if path in ("/signup", "/login") else "/"
            return self._redirect(back, sess, new)

        ip = self.client_address[0]

        if path == "/logout":
            fresh = site.sessions.rotate(sess)
            fresh.flash = "Logged out."
            return self._redirect("/", fresh, True)

        if path == "/login":
            username = form.get("username", "").strip()
            password = form.get("password", "")
            key = username.upper()
            if cfg.login_per_ip.blocked(ip) or cfg.login_per_name.blocked(key):
                return self._html(429, "Log in", site.form_page(
                    sess, "login", "Too many failed attempts. Wait 15 minutes and "
                    "try again.", username), sess, new, "/login")
            acct = None
            if sec.USERNAME_RE.fullmatch(username) and len(password) <= 16:
                acct = site.db.authenticate(username, password)
            if acct is None:
                cfg.login_per_ip.hit(ip)
                cfg.login_per_name.hit(key)
                return self._html(200, "Log in", site.form_page(
                    sess, "login", "Wrong account name or password.", username),
                    sess, new, "/login")
            cfg.login_per_name.clear(key)
            fresh = site.sessions.rotate(sess)
            fresh.account_id, fresh.username = acct["id"], acct["username"]
            return self._redirect("/account", fresh, True)

        if path == "/signup":
            if not cfg.signup_enabled:
                return self._redirect("/signup", sess, new)
            username = form.get("username", "").strip()
            password = form.get("password", "")

            def again(msg, code=200):
                return self._html(code, "Create an account",
                                  site.form_page(sess, "signup", msg, username),
                                  sess, new, "/signup")

            if form.get("website"):                     # the hidden honeypot
                return again("Something went wrong. Please try again.")
            if cfg.signup_attempts.blocked(ip) or cfg.signup_per_ip.blocked(ip) \
                    or cfg.signup_total.blocked("all"):
                return again("Too many sign-ups for now. Try again in an hour.", 429)
            problem = (sec.username_problem(username, cfg.db.bot_prefix)
                       or sec.password_problem(password, username))
            if not problem and password != form.get("password2", ""):
                problem = "The two passwords don't match."
            if problem:
                return again(problem)
            cfg.signup_attempts.hit(ip)
            if site.db.account_exists(username):
                return again("That account name is taken.")
            acct_id = site.db.create_account(username, password)
            if acct_id is None:
                return again("That account name is taken.")
            cfg.signup_per_ip.hit(ip)
            cfg.signup_total.hit("all")
            print(f"account created: {username.upper()} (id {acct_id}) from {ip}",
                  file=sys.stderr)
            fresh = site.sessions.rotate(sess)
            fresh.account_id, fresh.username = acct_id, username.upper()
            fresh.flash = (f"Account {username.upper()} created. You can log in to "
                           "the game with it now.")
            return self._redirect("/account", fresh, True)

        self._not_found(sess, new)


def serve(cfg: Config) -> None:
    site = Site(cfg)
    Handler.site = site
    httpd = ThreadingHTTPServer((cfg.bind, cfg.port), Handler)
    httpd.daemon_threads = True
    where = (f"all interfaces, port {cfg.port}" if cfg.bind in ("0.0.0.0", "::")
             else f"http://{cfg.bind}:{cfg.port}/")
    print(f"{cfg.title} website on {where}", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
