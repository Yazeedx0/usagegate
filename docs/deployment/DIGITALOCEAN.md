# DigitalOcean deployment

A guide for one Droplet that runs the Docker Compose stack. It has not been tested on a real
DigitalOcean account.

## Droplet (recommended for self-hosting)

1. Create an Ubuntu 24.04 Droplet with 2 vCPU / 4 GB RAM and a firewall allowing 22, 80, 443
   (or restrict 8491 to your IP/VPN).
2. Install Docker Engine and the Compose plugin, then clone this repository or download a
   pinned release.
3. Run `./install.sh --dir /opt/usagegate --port 8491 --non-interactive`.
4. Put TLS in front (Caddy/Nginx/Traefik) and set `USAGEGATE_FRONTEND_ORIGINS` to your HTTPS
   origin, then restart the stack.
5. Enable backups (`deploy/backup/usagegate-backup.timer`) and configure PostgreSQL WAL/PITR
   as described in [Backup and restore](BACKUP_RESTORE.md).

## Managed PostgreSQL

Use `compose.external-db.yaml` with `USAGEGATE_DATABASE_URL` pointing to the managed database (SSL
required). Its `migrate` service runs before the others. Run `usagegate-server bootstrap` once with
a privileged admin connection, or set `USAGEGATE_EXTERNAL_ADMIN_DSN` for the first start.
