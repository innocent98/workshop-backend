# SOP: Staging host on one EC2 instance + staging env and GitHub Environment

**What shipped (2026-12-11):** the staging host prepared by hand (`13.50.236.104`), the `staging` GitHub Environment
with its secrets, the encrypted staging env file, compose memory knobs for a 2 GB host, and a fix to
`scripts/env.sh verify`. **PR:** `chore/staging-env` → `main` (number in the PR). Server steps are logged in
`docs/deployment/STAGING_EC2_RUNBOOK.md`.

## Why
Owner decisions 2026-12-10/11: staging only for now, on one plain EC2 instance (no Terraform, no AWS-side work from us).
The pipeline from PR #10 needs a host with a `deploy` user, a GitHub Environment with exact secret names, and
`.env.staging.enc` on the branch before `develop` exists (creating `develop` is the first deploy).

## How (key decisions)

| Decision | Choice | Rejected |
|---|---|---|
| Docker install | Docker's official apt repo (signed keyring) | `curl get.docker.com \| sh` (unpinned script as root) |
| `deploy` sudo | none: docker group only (the deploy action never needs sudo; nginx/certbot run as `ubuntu`) | checklist's `NOPASSWD:ALL` (root via sudo on top of root-equivalent docker) |
| SSH hardening | drop-in `00-workchop-hardening.conf` (first value wins over cloud-init's `60-`) | editing `sshd_config` (cloud-init drop-in overrides it) |
| Memory | env-overridable limits with **production values as defaults**; staging sets ~1.9 GB total, Celery concurrency 1 | lowering the defaults (would shrink production) |
| Provider keys | left empty; owner fills his own | placeholders (would look configured and fail at runtime) |
| `EMAILS_FROM_EMAIL` | `noreply@workchop.app` | empty (`Optional[EmailStr]` fails validation on `""`, so the app would not boot) |
| `env.sh verify` | needs ≥3 `KEY=value` lines (same rule as the deploy action), decrypted into a variable | the old "first line contains `=`" check: it passed the template by accident (`# ====`) and failed a real file that starts with a comment |

## What's involved

| Area | Files / places |
|---|---|
| Compose | `docker-compose.prod.yml`: `API_MEM_LIMIT`, `WORKER_MEM_LIMIT`, `CELERY_WORKER_CONCURRENCY`, `DB_MEM_LIMIT`, `POSTGRES_SHARED_BUFFERS`, `POSTGRES_EFFECTIVE_CACHE_SIZE`, `REDIS_MEM_LIMIT`, `REDIS_MAXMEMORY` |
| Env | `.env.staging.example` (memory block), `.env.staging.enc` (new, committed); plaintext + key only on the lead's Mac (gitignored) |
| Script | `scripts/env.sh` (`cmd_verify`) |
| Docs | `docs/deployment/STAGING_EC2_RUNBOOK.md` (new), `docs/deployment/OWNER-SETUP-CHECKLIST.md` (state banner) |
| Host | `deploy` user, `/opt/workchop-staging`, nginx `workchop-api-staging`, ufw, fail2ban, sshd drop-in |
| GitHub | Environment `staging` (branch policy `develop`), secrets `VPS_HOST`, `VPS_USERNAME`, `VPS_SSH_KEY`, `DEPLOY_PATH`, `ENV_ENCRYPTION_KEY`, variable `APP_URL` |

## Verification

| Check | Result |
|---|---|
| `docker compose config` with both example env files | staging renders the small values; production renders 768M/1G/320M and concurrency 2 (unchanged) |
| `env.sh verify staging` | passes with the right key (68 variables), fails with a random key; CI-style `openssl … -pass fd:3` decrypt is byte-identical to the plaintext |
| `bash -n` / `shellcheck scripts/env.sh` | clean except SC2034 at the `diff` loop, which was already on `main` (CI does not run shellcheck) |
| Host | `nginx -t` ok; external `curl -I http://staging-api.workchop.app` → 502 from nginx (no API yet); `ssh deploy@… docker ps` ok; password SSH refused; services back after reboot |
| GitHub | `gh secret list --env staging` shows the five names; `APP_URL` set; policy `develop (branch)` |

Not verified at #14: any container on the host, TLS, the first CD run. TLS was checked on 2026-12-11 (301 → https, Let's Encrypt certificate); the first CD run is the lead's to confirm.

## Operate / roll back
- Compose change: deleting the memory lines from `.env.staging` restores production values; nothing to roll back for production.
- Host: re-running the runbook steps is safe; to undo the SSH drop-in, `rm /etc/ssh/sshd_config.d/00-workchop-hardening.conf && systemctl reload ssh`.

## Follow-ups (owner)
1. ~~Grow the EBS volume~~: the owner keeps the 8 GB disk (2026-12-11). Done instead: 1 GB swap, journald cap, db/redis pre-pulled (2.6 GB free), and the deploy keeps only the current and previous API image (PR `fix/deploy-image-prune`; runbook §1, §4, §7).
2. ~~Let's Encrypt~~: done 2026-12-11. The certificate covers `staging-api.workchop.app` only, no e-mail is registered and `certbot.timer` renews it (runbook §5). The `renew --dry-run` result is still to be confirmed.
3. ~~Merge #14 → create `develop`~~: done 2026-12-11 (`develop` from `1d293c1`, first CD run `48798779353`). Still open: branch protections (`main` linear history; `develop` PR + `CI gate`, strict).
4. Test keys for Paystack, Dojah, Cloudinary, SMTP into `.env.staging` → re-encrypt → PR into `develop`.
