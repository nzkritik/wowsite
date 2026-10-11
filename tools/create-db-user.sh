#!/usr/bin/env bash
# Create (or re-key) the site's least-privilege MariaDB user and write its
# credentials to a 0600 client file. Run as an account that can GRANT — here
# the OS user via unix_socket, so no admin password is typed or stored.
#
#   tools/create-db-user.sh MARIADB_CLIENT SOCKET CNF_OUT [REALMD CHARS WORLD]
#
# The new password goes to the server on stdin and to CNF_OUT only; it is
# never an argument, so it never shows in `ps`.
set -euo pipefail

client=${1:?mariadb client path}
socket=${2:?server socket}
cnf=${3:?output .cnf path}
realmd=${4:-classicrealmd}
chars=${5:-classiccharacters}
world=${6:-classicmangos}
user=wowsite

for db in "$realmd" "$chars" "$world"; do
    [[ $db =~ ^[A-Za-z0-9_]+$ ]] || { echo "bad database name: $db" >&2; exit 1; }
done

pw=$(head -c 24 /dev/urandom | base64 | tr -d '/+=')

umask 077
mkdir -p "$(dirname "$cnf")"
tmp=$(mktemp "$cnf.XXXXXX")
cat >"$tmp" <<EOF
[client]
user=$user
password=$pw
socket=$socket
EOF

# Only what the site does: read realm/character/item data, add accounts.
# account columns are listed so session keys and tokens stay unreadable.
"$client" --socket="$socket" <<SQL
CREATE USER IF NOT EXISTS '$user'@'localhost';
ALTER USER '$user'@'localhost' IDENTIFIED BY '$pw';
REVOKE ALL PRIVILEGES, GRANT OPTION FROM '$user'@'localhost';
GRANT SELECT (id, username, s, v, gmlevel, locked, joindate),
      INSERT (username, s, v, joindate)
      ON \`$realmd\`.account TO '$user'@'localhost';
GRANT SELECT ON \`$realmd\`.realmlist TO '$user'@'localhost';
GRANT SELECT ON \`$realmd\`.uptime TO '$user'@'localhost';
GRANT SELECT ON \`$realmd\`.account_banned TO '$user'@'localhost';
GRANT INSERT ON \`$realmd\`.realmcharacters TO '$user'@'localhost';
GRANT SELECT ON \`$chars\`.characters TO '$user'@'localhost';
GRANT SELECT ON \`$chars\`.character_inventory TO '$user'@'localhost';
GRANT SELECT ON \`$chars\`.item_instance TO '$user'@'localhost';
GRANT SELECT ON \`$chars\`.guild TO '$user'@'localhost';
GRANT SELECT ON \`$chars\`.guild_member TO '$user'@'localhost';
GRANT SELECT ON \`$world\`.item_template TO '$user'@'localhost';
SQL

mv "$tmp" "$cnf"
echo "user $user ready; credentials in $cnf"
