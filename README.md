# wowsite

A website for a CMaNGOS Classic (1.12.1) realm:

- **Home**: login and world server status, uptime, players and bots online,
  registered accounts. Refreshes itself every 30 seconds.
- **Server**: rates read live from `mangosd.conf` (an allow-list of keys;
  nothing else in that file is read), plus the player-facing sections of the
  realm guide (`SERVER-GUIDE.html`).
- **Who's online**: real players only. Playerbots (`RNDBOT…` accounts) show
  as a count.
- **Connect**: the `set realmlist` line, taken from `realmlist.address`. It
  warns when the realm is open only to this computer.
- **Create account**: makes a game account directly in the realmd database,
  with the same SRP6 salt and verifier the core makes. The world server
  doesn't need to be running.
- **Log in** with a game account to see its characters. A character page shows
  zone, guild, gold, played time and equipped items in quality colours.

Python standard library plus PyMySQL. No templates and no JavaScript framework.

## Run

```sh
python3 -m venv .venv && .venv/bin/pip install pymysql
tools/create-db-user.sh /path/to/mariadb /run/mysqld/mysqld.sock ~/.config/wowsite/db.cnf
cp example.toml ~/.config/wowsite/site.toml   # then set [vars] root and [site]
./run.sh                                      # http://127.0.0.1:8090/
```

Under a process supervisor (the wowadmin panel, for one), run
`.venv/bin/python serve.py --config …` instead. The script's fixed path in the
command line lets the supervisor recognise the process; `python -m` looks like
any other Python program. SIGTERM stops it cleanly.

`bind = "0.0.0.0"` listens on every interface and leaves reach to the
firewall. With UFW's default DROP, nothing outside this machine gets in until
port 8090 is allowed for the LAN.

`create-db-user.sh` has to be run by an account that can GRANT; here that is
the OS user over the MariaDB socket. It creates the `wowsite` user with only
what the site needs:

| | |
|---|---|
| `realmd.account` | SELECT on `id, username, s, v, gmlevel, locked, joindate`, INSERT on `username, s, v, joindate` |
| `realmd.realmlist`, `uptime`, `account_banned` | SELECT |
| `realmd.realmcharacters` | INSERT |
| `characters.characters`, `character_inventory`, `item_instance`, `guild`, `guild_member` | SELECT |
| `world.item_template` | SELECT |

It has no UPDATE or DELETE on anything. Session keys and tokens in `account`
are unreadable to it, and it can't change GM levels. The password is written
only to the 0600 `db.cnf` file and is sent to MariaDB on stdin, never in argv.

## Security

- Every query is parameterised, and every value is HTML-escaped on its way
  into a page.
- **Sessions:** a random token in an `HttpOnly; SameSite=Strict` cookie. It
  rotates at sign-in and sign-out and expires after 2 hours idle. Sessions live
  in memory, so a restart signs everyone out.
- **Every POST** needs the session's CSRF token, and an `Origin`/`Referer`
  header (when present) must match the host. Bodies are capped at 8 KB.
- **Sign-up:**
  - 10 attempts and 3 new accounts per IP per hour, and 30 new accounts per
    hour in total (all configurable).
  - A hidden honeypot field catches simple bots.
  - Names are 3–16 letters or digits; `RNDBOT…` is reserved for the bots.
  - Passwords are 6–16 printable ASCII characters.
- **Log-in:** 10 failures per IP and 5 per account name in 15 minutes. An
  unknown name costs the same work as a wrong password, so response timing
  doesn't reveal which names exist.
- **Character pages** check the owner in the SQL itself, so another account's
  character id returns 404.
- **Headers:** a strict CSP (scripts from self only), `frame-ancestors 'none'`
  and `nosniff`.
- It speaks plain HTTP and is meant for a LAN. For the internet, put it behind
  TLS (Caddy or similar) and lower the sign-up limits.

## Tests

```sh
.venv/bin/python -m unittest discover -s tests          # no realm needed
echo 'PASSWORD' | tools/realmd_login.py ACCOUNT         # against the live realmd
```

`tools/realmd_login.py` runs the 1.12.1 client's SRP6 login against realmd
and checks the server's proof. It is the end-to-end check that an account
created on the site can log in to the game. The password is read from the
terminal or stdin, never from argv.
