"""Every query the site makes. Parameters always go through the driver.

Runs as the least-privilege `wowsite` MariaDB user (tools/create-db-user.sh):
it can read realm, character and item data and add accounts, nothing more.
"""

from __future__ import annotations

import contextlib
from dataclasses import dataclass

import pymysql
import pymysql.cursors

from . import srp6


class DbError(Exception):
    pass


@dataclass
class DbConfig:
    defaults_file: str
    realmd: str = "classicrealmd"
    characters: str = "classiccharacters"
    world: str = "classicmangos"
    realm_id: int = 1
    bot_prefix: str = "RNDBOT"


def _ident(name: str) -> str:
    if not name.replace("_", "").isalnum():
        raise ValueError(f"bad database name {name!r}")
    return f"`{name}`"


class Db:
    def __init__(self, cfg: DbConfig):
        self.cfg = cfg
        self.R = _ident(cfg.realmd)
        self.C = _ident(cfg.characters)
        self.W = _ident(cfg.world)
        self.bot_like = cfg.bot_prefix.replace("%", "").replace("_", r"\_") + "%"

    @contextlib.contextmanager
    def cursor(self):
        try:
            conn = pymysql.connect(read_default_file=self.cfg.defaults_file,
                                   charset="utf8mb4", connect_timeout=5,
                                   read_timeout=15, write_timeout=15,
                                   autocommit=False,
                                   cursorclass=pymysql.cursors.DictCursor)
        except pymysql.MySQLError as exc:
            raise DbError("database unavailable") from exc
        try:
            with conn.cursor() as cur:
                yield cur
            conn.commit()
        except pymysql.MySQLError as exc:
            conn.rollback()
            raise DbError(str(exc)) from exc
        finally:
            conn.close()

    # --- realm ---------------------------------------------------------------

    def realm(self) -> dict | None:
        with self.cursor() as cur:
            cur.execute(f"SELECT id, name, address, port FROM {self.R}.realmlist"
                        " WHERE id = %s", (self.cfg.realm_id,))
            realm = cur.fetchone()
            cur.execute(f"SELECT starttime, uptime, maxplayers FROM {self.R}.uptime"
                        " WHERE realmid = %s ORDER BY starttime DESC LIMIT 1",
                        (self.cfg.realm_id,))
            up = cur.fetchone()
        if realm and up:
            realm.update(up)
        return realm

    def population(self) -> dict:
        with self.cursor() as cur:
            cur.execute(
                f"SELECT a.username LIKE %s AS bot, COUNT(*) AS chars,"
                f"       COALESCE(SUM(c.online), 0) AS online"
                f"  FROM {self.C}.characters c"
                f"  JOIN {self.R}.account a ON a.id = c.account"
                f" GROUP BY bot", (self.bot_like,))
            rows = {bool(r["bot"]): r for r in cur.fetchall()}
            cur.execute(f"SELECT COUNT(*) AS n FROM {self.R}.account"
                        " WHERE username NOT LIKE %s", (self.bot_like,))
            accounts = cur.fetchone()["n"]
        players = rows.get(False, {"chars": 0, "online": 0})
        bots = rows.get(True, {"chars": 0, "online": 0})
        return {"accounts": accounts,
                "characters": int(players["chars"]),
                "players_online": int(players["online"]),
                "bots": int(bots["chars"]),
                "bots_online": int(bots["online"])}

    def online_players(self) -> list[dict]:
        with self.cursor() as cur:
            cur.execute(
                f"SELECT c.name, c.race, c.class, c.gender, c.level, c.zone"
                f"  FROM {self.C}.characters c"
                f"  JOIN {self.R}.account a ON a.id = c.account"
                f" WHERE c.online = 1 AND a.username NOT LIKE %s"
                f" ORDER BY c.level DESC, c.name", (self.bot_like,))
            return list(cur.fetchall())

    # --- accounts ------------------------------------------------------------

    def account_exists(self, username: str) -> bool:
        with self.cursor() as cur:
            cur.execute(f"SELECT 1 FROM {self.R}.account WHERE username = %s",
                        (srp6.normalize(username),))
            return cur.fetchone() is not None

    def create_account(self, username: str, password: str) -> int | None:
        """The core's AccountMgr::CreateAccount, minus the console.
        Returns the new id, or None if the name was taken meanwhile."""
        name = srp6.normalize(username)
        s, v = srp6.make(name, password)
        try:
            with self.cursor() as cur:
                cur.execute(f"INSERT INTO {self.R}.account (username, v, s, joindate)"
                            " VALUES (%s, %s, %s, NOW())", (name, v, s))
                acct = cur.lastrowid
                cur.execute(f"INSERT INTO {self.R}.realmcharacters"
                            " (realmid, acctid, numchars)"
                            f" SELECT id, %s, 0 FROM {self.R}.realmlist",
                            (acct,))
                return acct
        except DbError as exc:
            if "Duplicate entry" in str(exc):
                return None
            raise

    def authenticate(self, username: str, password: str) -> dict | None:
        name = srp6.normalize(username)
        with self.cursor() as cur:
            cur.execute(f"SELECT id, username, s, v, joindate FROM {self.R}.account"
                        " WHERE username = %s", (name,))
            row = cur.fetchone()
        if row is None:
            # Spend the same work as a real check so timing doesn't tell
            # which names exist.
            srp6.check(name, password, "1", "1")
            return None
        if not srp6.check(name, password, row["s"] or "", row["v"] or ""):
            return None
        return {"id": row["id"], "username": row["username"],
                "joindate": row["joindate"]}

    def account_info(self, account_id: int) -> dict | None:
        with self.cursor() as cur:
            cur.execute(f"SELECT id, username, joindate FROM {self.R}.account"
                        " WHERE id = %s", (account_id,))
            info = cur.fetchone()
            if info is None:
                return None
            cur.execute(f"SELECT banned_at, expires_at, reason FROM {self.R}.account_banned"
                        " WHERE account_id = %s AND active = 1 LIMIT 1", (account_id,))
            info["ban"] = cur.fetchone()
        return info

    # --- characters ----------------------------------------------------------

    def characters(self, account_id: int) -> list[dict]:
        with self.cursor() as cur:
            cur.execute(
                f"SELECT guid, name, race, class, gender, level, zone, money,"
                f"       totaltime, online, logout_time"
                f"  FROM {self.C}.characters WHERE account = %s"
                f" ORDER BY level DESC, name", (account_id,))
            return list(cur.fetchall())

    def character(self, account_id: int, guid: int) -> dict | None:
        """One of this account's characters, with guild and equipment.
        The account check is in the query: no other account's guid works."""
        with self.cursor() as cur:
            cur.execute(
                f"SELECT guid, name, race, class, gender, level, xp, zone, money,"
                f"       totaltime, leveltime, online, logout_time, health,"
                f"       honor_highest_rank, stored_honorable_kills"
                f"  FROM {self.C}.characters WHERE guid = %s AND account = %s",
                (guid, account_id))
            ch = cur.fetchone()
            if ch is None:
                return None
            cur.execute(
                f"SELECT g.name FROM {self.C}.guild_member gm"
                f"  JOIN {self.C}.guild g ON g.guildid = gm.guildid"
                f" WHERE gm.guid = %s", (guid,))
            g = cur.fetchone()
            ch["guild"] = g["name"] if g else ""
            cur.execute(
                f"SELECT ci.slot, it.entry, it.name, it.Quality AS quality,"
                f"       it.ItemLevel AS ilvl"
                f"  FROM {self.C}.character_inventory ci"
                f"  JOIN {self.C}.item_instance ii ON ii.guid = ci.item"
                f"  JOIN {self.W}.item_template it ON it.entry = ii.itemEntry"
                f" WHERE ci.guid = %s AND ci.bag = 0 AND ci.slot < 19"
                f" ORDER BY ci.slot", (guid,))
            ch["gear"] = list(cur.fetchall())
        return ch
