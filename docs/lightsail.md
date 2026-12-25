# Host the shared library on Amazon Lightsail

One Ubuntu VM runs the Scholar API and PostgreSQL. Clients use the API over
private HTTPS. Only the server runs migrations and backups. If a library
already exists, [connect to it](library.md#connect-a-workstation) or back it
up before upgrading. The provisioning steps below assume a **new host**.

## Prepare the instance

Use an Ubuntu 24.04 LTS x86-64 instance in Ohio (`us-east-2`). The initial
target is 2 vCPUs, 2 GB RAM and 60 GB SSD. Check the region's Lightsail quota
first. Use a [static IPv4 address](https://docs.aws.amazon.com/lightsail/latest/userguide/lightsail-create-static-ip.html)
if SSH needs a stable public destination.

Restrict SSH to trusted sources. In both [Lightsail firewalls](https://docs.aws.amazon.com/lightsail/latest/userguide/amazon-lightsail-editing-firewall-rules.html),
keep TCP 5432 and 8710 closed to the internet. Tailscale Serve needs no public
HTTP or HTTPS inbound rule. Keep PostgreSQL on localhost and the Unix socket.

## Install on the Ubuntu server

Use the source tree containing [the deployment files](../deploy/lightsail)
and its matching [Linux CI wheel](releases.md#check-a-change). Extract the
wheel artifact into `dist/` in that tree. Run these commands from the root
of the tree on the instance. A prebuilt wheel avoids compiling Rust on the VM.

```sh
sudo apt-get update
sudo apt-get install -y postgresql postgresql-client python3-venv
sudo systemctl enable --now postgresql
sudo useradd --system --user-group --home-dir /nonexistent --shell /usr/sbin/nologin scholar
sudo -u postgres createuser --no-superuser --no-createdb --no-createrole scholar
sudo -u postgres createdb --owner=scholar scholar
sudo -u scholar psql -Xw -h /var/run/postgresql -d scholar -c 'SELECT current_user'

sudo install -d -m 0755 /opt/fridica-scholar
sudo python3 -m venv /opt/fridica-scholar/venv
sudo /opt/fridica-scholar/venv/bin/pip install --no-index --no-deps dist/fridica_scholar-*-manylinux*x86_64.whl
sudo install -m 0644 deploy/lightsail/fridica-scholar.service /etc/systemd/system/
```

The service uses PostgreSQL [peer authentication](https://www.postgresql.org/docs/current/auth-peer.html)
over the Unix socket. The OS and PostgreSQL accounts both use the name
`scholar`. No database password goes to a client. The current text index
works without pgvector. On Ubuntu's PostgreSQL 16, the optional
[pgvector package](https://packages.ubuntu.com/noble/postgresql-16-pgvector)
is needed for [P4 indexing and vector search](p4/storage.md). Configure the separate runtime account and content grants before enabling private PDF ingestion.

Create the server credentials once. The following command refuses to overwrite
an existing file. Keep a protected copy in a secret manager. To disable agent
access, omit the second token. The optional `SCHOLAR_OPENALEX_API_KEY` also
belongs in the server file.

```sh
sudo install -d -m 0700 /etc/fridica-scholar
sudo python3 - <<'PY'
import os
import secrets
os.umask(0o077)
with open("/etc/fridica-scholar/server.env", "x") as env:
    for key in ("SCHOLAR_TOKEN", "SCHOLAR_AGENT_TOKEN"):
        print(key, secrets.token_hex(32), sep="=", file=env)
PY
sudo systemctl daemon-reload
sudo systemctl enable --now fridica-scholar.service
sudo systemctl status fridica-scholar.service
```

Startup applies embedded migrations. Check the listener and confirm that an
anonymous health request returns HTTP 401.

```sh
sudo ss -ltnp | grep -E ':(5432|8710) '
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8710/v1/health
```

## Connect over the private network

Join the server and authorized clients to the same tailnet. Restrict HTTPS
access to the intended users and machines. Enable tailnet HTTPS, then run
[Tailscale Serve](https://tailscale.com/docs/reference/tailscale-cli/serve)
on the server. Leave public Funnel access disabled.

```sh
sudo tailscale serve --bg http://127.0.0.1:8710
tailscale serve status
```

Give clients the printed HTTPS base URL and just their role's token through
a private channel. Follow the [workstation guide](library.md#connect-a-workstation)
for Python, the CLI, Zotero and the SSH tunnel alternative. Verify a paper
UUID from two machines and check that their results survive a service restart.
Leave PDFs and embedding jobs on local hardware.

## Back up to S3

Use a private bucket with [Block Public Access](https://docs.aws.amazon.com/AmazonS3/latest/userguide/access-control-block-public-access.html)
enabled. Set a retention policy and limit the upload identity to writing
`fridica-scholar/*` and aborting failed multipart uploads. Use a separate
identity for restores. Install the [AWS CLI](https://docs.aws.amazon.com/cli/latest/userguide/getting-started-install.html)
system-wide so it is available to systemd. Install the following files from
the same source tree.

```sh
sudo install -Dm 0644 scripts/backup.py /opt/fridica-scholar/scripts/backup.py
sudo install -Dm 0755 deploy/lightsail/backup.sh /opt/fridica-scholar/deploy/lightsail/backup.sh
sudo install -m 0644 deploy/lightsail/fridica-scholar-backup.* /etc/systemd/system/
sudoedit /etc/fridica-scholar/backup.env
sudo chmod 0600 /etc/fridica-scholar/backup.env
```

In `backup.env`, set `SCHOLAR_BACKUP_BUCKET` to the bare bucket name and
`AWS_DEFAULT_REGION` to the bucket region. Configure the AWS CLI credential
provider for this unit using its own environment. The unit has no access
to home directories. Keep AWS credentials out of `server.env` and source control.

```sh
sudo systemctl daemon-reload
sudo systemctl start fridica-scholar-backup.service
sudo journalctl -u fridica-scholar-backup.service -n 15
sudo systemctl enable --now fridica-scholar-backup.timer
systemctl list-timers fridica-scholar-backup.timer
```

The daily timer runs around 03:00 UTC. It checks the archive listing, uploads
a new encrypted object and removes the temporary dump. Monitor failed units
and missing daily objects. A successful upload alone does not verify recovery.

## Test recovery

Download a trusted dump with a separate read identity to a private directory.
On an isolated recovery host with the same PostgreSQL setup and `scholar`
role, create a **fresh** target. Run each command only if the previous one
succeeds. The database admin creates it and the application role restores it.

```sh
sudo -u postgres createdb --owner=scholar --template=template0 scholar_restore &&
sudo -u scholar pg_restore --exit-on-error --single-transaction --no-owner --no-privileges \
  --dbname=scholar_restore < scholar.dump &&
sudo -u scholar psql -Xw -d scholar_restore -c 'SELECT count(*) FROM scholar_papers'
```

Point a separate test process at `scholar_restore` with its own tokens and
loopback port. Verify a known UUID, authorship decisions and event history
before any cutover. Keep the original database intact until validation passes.
