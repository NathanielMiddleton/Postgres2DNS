# dns-from-postgres

Ansible that turns a Linux box into an authoritative DNS server whose records
**are** the contents of a remote PostgreSQL database. You query rows with `dig`.

```
dig @your-dns-server TXT username.1.users.db.example.com   ->  "alice"
dig @your-dns-server TXT _row.1.users.db.example.com       ->  "id=1" "username=alice" ...
dig @your-dns-server TXT _tables.db.example.com            ->  "users" "products" ...
```

## How it works

1. A Python generator (`pg_to_dns.py`) connects to the remote database (libpq,
   read-only), walks every table via `information_schema`, and writes a
   BIND-format zone file of **TXT records**.
2. **CoreDNS** serves that zone file and auto-reloads it whenever it changes
   (its `auto` plugin watches the directory).
3. A **systemd timer** reruns the generator on a schedule (default: every 15
   minutes), so the DNS view tracks the database.

Nothing modifies the source database — it is opened in a read-only session.

### Record scheme (zone = `db.example.com`)

| Query name | Meaning |
|---|---|
| `<column>.<pk>.<table>.db.example.com` | one cell value |
| `_row.<pk>.<table>.db.example.com` | the whole row as `col=val` strings |
| `_columns.<table>.db.example.com` | column names |
| `_pkcol.<table>.db.example.com` | primary-key column |
| `_count.<table>.db.example.com` | row count |
| `_tables.db.example.com` | all tables |

DNS labels are limited to 63 bytes and a narrow charset; TXT strings to 255
bytes. Keys that don't fit a label are hashed (so lookups by raw key can be
lossy), and long values are split across multiple 255-byte TXT strings. The
`_row.*` records carry the authoritative, unhashed `column=value` view.

## Prerequisites

- An Ansible control machine with `ansible` and the `community.general`
  collection: `ansible-galaxy collection install community.general`
- One or more target Linux hosts (Debian/Ubuntu or RHEL/Fedora) reachable by
  SSH with sudo.
- Network reachability from the target host to the PostgreSQL server, and a
  read-only DB role.

## Configure

1. Edit `inventory.ini` — point `ansible_host`/`ansible_user` at your box.
2. Edit `group_vars/all.yml` — set `pg_host`, `pg_database`, `pg_user`,
   `dns_zone`, etc.
3. Store the DB password encrypted instead of in plaintext:
   ```bash
   ansible-vault create group_vars/vault.yml
   # add:  vault_pg_password: "your-real-password"
   ```
   (`all.yml` already references `vault_pg_password`.)

## Run

```bash
ansible-playbook playbook.yml --ask-become-pass --ask-vault-pass
```

The play finishes with a smoke test that digs `_tables.<zone>` against the new
server and prints the result.

## Verify by hand

```bash
dig @<server> -p 53 +short TXT _tables.db.example.com
dig @<server> -p 53 +short TXT _row.1.users.db.example.com
```

Force a refresh and watch logs:

```bash
sudo systemctl start pg-dns-refresh.service
journalctl -u pg-dns-refresh.service -n 30
journalctl -u coredns.service -f
```

## Notes & caveats

- **Port 53** needs privilege; the service grabs `CAP_NET_BIND_SERVICE` only.
  For a quick rootless test set `dns_listen_port: 5353` in `group_vars/all.yml`
  and dig with `-p 5353`.
- `MAX_ROWS_PER_TABLE` (default 5000) caps how much each table contributes, so a
  huge table can't blow up the zone. Raise it deliberately.
- This publishes database contents over DNS in clear text. Treat the zone as
  public to anyone who can reach the server; don't point it at sensitive data,
  and firewall the server to trusted clients.
- CoreDNS here is authoritative for your zone only and refuses everything else —
  it is **not** an open resolver.
- Binary/huge columns (`bytea`, large JSON) are stringified and chunked; they
  work but are ungainly. Consider restricting schemas/tables if needed.

## Files

```
ansible.cfg                     # ansible defaults
inventory.ini                   # target host(s)
group_vars/all.yml              # all configuration
playbook.yml                    # the play
files/pg_to_dns.py              # DB -> zone-file generator
templates/Corefile.j2           # CoreDNS config
templates/pg_to_dns.env.j2      # libpq + generator env (0640, has password)
templates/coredns.service.j2    # CoreDNS systemd unit
templates/pg-dns-refresh.service.j2
templates/pg-dns-refresh.timer.j2
```
