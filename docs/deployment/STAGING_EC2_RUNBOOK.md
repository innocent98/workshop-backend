# Staging host runbook: the single EC2 instance

**Current state (2026-12-11): STAGING ONLY.** There is no production host or `production` GitHub Environment yet.
Staging runs on one AWS EC2 instance that we treat as a plain VPS: no Terraform, no AWS-side config from us.

| | |
|---|---|
| Host | `13.50.236.104` (eu-north-1), Ubuntu 24.04.5 LTS, 2 vCPU, 1.9 GB RAM |
| DNS | `staging-api.workchop.app` → `13.50.236.104` (Namecheap A record). `api.workchop.app` points here too for now, but nothing serves it. |
| Admin login | `ubuntu` (sudo) with the owner's EC2 key pair. Password login is off. |
| Deploy login | `deploy` (in the `docker` group, **no sudo**), key `~/.ssh/workchop_staging_deploy` on the lead's Mac; the same private key is the `staging` Environment's `VPS_SSH_KEY` secret |
| Stack dir | `/opt/workchop-staging` (owner `deploy`), FCM placeholder `secrets/fcm-service-account.json` = `{}` (uid 1000, mode 600) |
| Edge | host nginx `sites-available/workchop-api-staging` → `127.0.0.1:8001` (`API_PORT` in `.env.staging`) |

Every step below is **idempotent** (safe to re-run). No secret appears in this file.

## What was run (2026-12-11)

### 1. Disk: 8 GB, kept as is (owner decision 2026-12-11: "make do with the t3.small")
- `lsblk` shows `nvme0n1` = **8 GB** (root partition 7 GB, filesystem 6.8 GB). The disk is not growing for now, so swap is
  1 GB (not 2), journald is capped and the deploy keeps only the current and previous API image (§4, §7).
- Budget (`df -h /`): 4.3 GB free after the packages → 3.2 GB after 1 GB swap → **2.6 GB after pre-pulling
  `postgis/postgis:15-3.4-alpine` (623 MB) and `redis:7-alpine` (59 MB)**. The API image (python:3.11-slim + deps,
  estimated 0.5-0.7 GB) comes with the first deploy; that should leave about 1.9 GB, above the 1.5 GB floor.
  Re-check `df -h /` after the first deploy.
- If the volume is grown later (AWS console → Volumes → Modify; no reboot needed), resize online:
  ```bash
  sudo growpart /dev/nvme0n1 1
  sudo resize2fs /dev/nvme0n1p1
  df -h /
  ```

### 2. Packages, Docker, hardening
Script run as root (`/tmp/01-packages.sh`):
```bash
export DEBIAN_FRONTEND=noninteractive
apt-get update && apt-get -y -o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold upgrade
apt-get install -y ca-certificates curl gnupg unattended-upgrades fail2ban nginx certbot python3-certbot-nginx
printf 'APT::Periodic::Update-Package-Lists "1";\nAPT::Periodic::Unattended-Upgrade "1";\n' > /etc/apt/apt.conf.d/20auto-upgrades
# Docker Engine + compose plugin from Docker's official apt repository (no curl|sh)
install -m 0755 -d /etc/apt/keyrings
curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc && chmod a+r /etc/apt/keyrings/docker.asc
echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu noble stable" > /etc/apt/sources.list.d/docker.list
apt-get update && apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
systemctl enable --now docker fail2ban nginx
```
Result: Docker 29.10.2, Docker Compose v5.8.1 (the `docker compose` plugin), nginx 1.24.0, certbot 2.9.0, fail2ban `sshd` jail active, unattended-upgrades on.

SSH hardening: `/etc/ssh/sshd_config.d/00-workchop-hardening.conf` (sshd reads drop-ins in lexical order and the **first** value wins, so `00-` beats cloud-init's `60-cloudimg-settings.conf`):
```
PasswordAuthentication no
KbdInteractiveAuthentication no
PermitRootLogin no
PubkeyAuthentication yes
```
`sshd -t && systemctl reload ssh`, then a **second** key login was tested before closing the first. A password-only attempt is refused (`Permission denied (publickey)`).

Firewall (ufw; Docker-published ports bypass it, which is why compose binds the API to 127.0.0.1 and publishes no DB/Redis port):
```bash
ufw allow 22/tcp && ufw allow 80/tcp && ufw allow 443/tcp
ufw default deny incoming && ufw default allow outgoing && ufw --force enable
```
Then one reboot for the upgraded kernel (`7.0.0-1021-aws`). Docker, nginx, fail2ban and ufw came back enabled.

### 3. Deploy user, stack dir, FCM placeholder
```bash
adduser --disabled-password --gecos "" deploy
usermod -aG docker deploy                     # the deploy action only needs docker
rm -f /etc/sudoers.d/deploy                   # no sudo: nothing in deploy-stack / cd-staging needs it
install -d -m 700 -o deploy -g deploy /home/deploy/.ssh   # + the staging public key in authorized_keys (600)
install -d -m 755 -o deploy -g deploy /opt/workchop-staging /opt/workchop-staging/secrets
echo '{}' > /opt/workchop-staging/secrets/fcm-service-account.json
chown 1000:1000 /opt/workchop-staging/secrets/fcm-service-account.json && chmod 600 $_
```
Why no sudo: `deploy-stack` only runs `docker`/`docker compose`, `curl`, `sed` in the stack dir, and (production only) a **user** crontab. nginx and certbot are run by `ubuntu`.
Note: on this host uid 1000 is `ubuntu`; inside the image uid 1000 is `appuser`, which is the reader that matters.

Proof: `ssh -i ~/.ssh/workchop_staging_deploy deploy@13.50.236.104 docker ps` prints the (empty) table.

### 4. Swap: 1 GB (done 2026-12-11)
1 GB because the disk stays at 8 GB (2 GB if the volume is ever grown):
```bash
fallocate -l 1G /swapfile && chmod 600 /swapfile && mkswap /swapfile && swapon /swapfile
grep -q '^/swapfile ' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
echo 'vm.swappiness=10' > /etc/sysctl.d/99-swap.conf && sysctl -p /etc/sysctl.d/99-swap.conf
```

### 5. nginx + TLS
```bash
install -m 644 deploy/nginx/workchop-proxy.conf     /etc/nginx/snippets/workchop-proxy.conf
install -m 644 deploy/nginx/websocket-upgrade.conf  /etc/nginx/conf.d/websocket-upgrade.conf
install -m 644 deploy/nginx/staging-api.workchop.app.conf /etc/nginx/sites-available/workchop-api-staging
ln -sf /etc/nginx/sites-available/workchop-api-staging /etc/nginx/sites-enabled/workchop-api-staging
rm -f /etc/nginx/sites-enabled/default
nginx -t && systemctl reload nginx
```
(The site file is only re-copied while it has no `listen 443`, so a re-run never overwrites certbot's edits.)
Evidence: `curl -I http://staging-api.workchop.app` from outside → `HTTP/1.1 502 Bad Gateway` from nginx (expected: no API yet).
So **port 80 is open** in the security group. Port 443 answers `Connection refused` (not a timeout), so it is not dropped by the security group either; nothing listens there until certbot runs.

**TLS: done 2026-12-11** (the owner accepted Let's Encrypt's terms; the lead session ran it as `ubuntu`):
```bash
sudo certbot --nginx -d staging-api.workchop.app --redirect --agree-tos --register-unsafely-without-email
sudo certbot renew --dry-run
```
- Only `staging-api.workchop.app` (not `api.`). **No e-mail is registered**, so Let's Encrypt sends no expiry warnings.
  Renewal is automatic through the `certbot.timer` systemd timer installed by the package (twice a day; it renews
  within 30 days of expiry). Check it with `systemctl list-timers certbot.timer` and `sudo certbot certificates`.
  To add an address later: `sudo certbot update_account -m <email>`.
- Checked from the Mac: `curl -I http://staging-api.workchop.app` → `301` to `https://staging-api.workchop.app/`;
  `curl -I https://staging-api.workchop.app` → `502` from nginx (expected before the app runs). Certificate:
  issuer Let's Encrypt `YE1`, SAN `staging-api.workchop.app` only, `notAfter` 2027-03-11.
- `certbot renew --dry-run`: **passed** ("all simulated renewals succeeded" for `/etc/letsencrypt/live/staging-api.workchop.app/fullchain.pem`).
- certbot rewrote `/etc/nginx/sites-available/workchop-api-staging` (443 block, certificate paths, redirect). The
  install step above re-copies the repo file only while it has no `listen 443`, so it will not undo this.

### 6. Memory sizing for a 2 GB host
The production defaults in `docker-compose.prod.yml` add up to ~3.1 GB of container limits (api 768M, worker 768M + concurrency 2, beat 256M, db 1G, redis 320M).
They are now env-overridable, **with the production values as defaults**. `.env.staging` sets:

| Var | Staging | Default (prod) |
|---|---|---|
| `API_MEM_LIMIT` | 512M | 768M |
| `WORKER_MEM_LIMIT` | 512M | 768M |
| `CELERY_WORKER_CONCURRENCY` | 1 | 2 |
| `DB_MEM_LIMIT` | 512M | 1G |
| `POSTGRES_SHARED_BUFFERS` | 128MB | 256MB |
| `POSTGRES_EFFECTIVE_CACHE_SIZE` | 384MB | 768MB |
| `REDIS_MEM_LIMIT` | 128M | 320M |
| `REDIS_MAXMEMORY` | 96mb | 256mb |

Staging limits total ~1.9 GB, with 1 GB swap as a cushion for the one-off `alembic` container during a deploy. The API runs a single uvicorn process (no gunicorn workers to tune).

### 7. Disk hygiene (done 2026-12-11)
- journald capped: `/etc/systemd/journald.conf.d/99-workchop-size.conf` = `[Journal] SystemMaxUse=200M`, then `systemctl restart systemd-journald` (35.8 MB used).
- Container logs: no daemon change needed. Every service in `docker-compose.prod.yml` (and the one-off `compose run` containers, which inherit the service) logs `json-file` with `max-size: 10m`, `max-file: 3`.
- `apt-get clean` after installs.
- Images: pre-pulled `postgis/postgis:15-3.4-alpine` and `redis:7-alpine` as `deploy`. The deploy action used to prune Workchop API images older than 72 h only, which keeps one image per deploy. On this disk that could fill up on a busy day, so it now keeps **only the running image and the one it replaced** (PR `fix/deploy-image-prune`). Manual rollbacks pull from GHCR, so they don't depend on a local copy.

## GitHub (done 2026-12-11)
- Environment `staging`, deployment branches = custom policy `develop` only. **No `production` Environment.**
- Secrets: `VPS_HOST`, `VPS_USERNAME` (`deploy`), `VPS_SSH_KEY`, `DEPLOY_PATH` (`/opt/workchop-staging`), `ENV_ENCRYPTION_KEY`. Variable: `APP_URL` = `https://staging-api.workchop.app`.
- `develop` **created 2026-12-11** from `main` `1d293c1` (after #14 merged and TLS was in place). That push started the first CD (staging) run, `48798779353`.
- Still to set: branch protections (`main`: linear history; `develop`: PR + `CI gate`, strict).

## Staging env file
- `.env.staging.enc` is committed. The plaintext `.env.staging` and the key `.env.staging.key` (both gitignored, mode 600) live only in the lead's main checkout on the Mac.
- Fresh `SECRET_KEY`, `POSTGRES_PASSWORD` and `FIRST_SUPERUSER_PASSWORD` (`admin@workchop.app`); `FCM_ENABLED=false`; `BACKEND_CORS_ORIGINS='[]'` (no web client yet).
- Paystack, Dojah, Cloudinary and SMTP values are **empty** until the owner adds his own. What that means on staging:

| Empty | Effect |
|---|---|
| SMTP (`SMTP_HOST/USER/PASSWORD`) | the OTP e-mail is not sent; on `ENVIRONMENT=staging` the send returns a failure, so **registration / password reset cannot complete** |
| Paystack | payments cannot start; every Paystack webhook is rejected (no secret to verify with) |
| Dojah | artisan NIN + selfie verification does not work; Dojah webhooks are rejected |
| Cloudinary | uploads fall back to local storage inside the API container (lost on every redeploy) |

The app still boots (all of those settings are optional; `EMAILS_FROM_EMAIL` is set to `noreply@workchop.app` because an empty value fails e-mail validation at start-up), and the live smoke suite needs none of them.

To add keys later (main checkout on the Mac):
```bash
$EDITOR .env.staging                       # fill the empty provider values
./scripts/env.sh encrypt staging && ./scripts/env.sh verify staging
git checkout -b chore/staging-env-keys && git add .env.staging.enc && git commit -m "chore: staging provider keys (encrypted)"
```
Open a PR into `develop`; its merge redeploys staging.
