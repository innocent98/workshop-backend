# SOP: AWS EC2 hosts as code (production + staging)

**What shipped:** `deploy/terraform/`, which builds the two hosts the deploy pipeline expects
(production `t3.medium`, staging `t3.small`, Ubuntu 24.04, each with its own security group, Elastic
IP, encrypted gp3 root volume and deploy key) and prepares them on first boot with cloud-init. Plus
daily EBS snapshots of production (AWS DLM), an optional S3 bucket for `pg_dump` uploads, the owner's
runbook `docs/deployment/AWS_EC2.md`, and an EC2 path in steps 1-3 and 8 of the owner checklist.
**PR:** `chore/aws-ec2-infra` → `main` (number in the PR). **Nothing has been applied:** the owner
runs `terraform plan`/`apply` against the account they choose.

## Why

The owner chose AWS EC2 (2026-12-10). The pipeline (PR #10) assumes a host that already has a
`deploy` user in the docker group, Docker + Compose v2, `/opt/workchop[-staging]` with `secrets/`,
nginx with the repo's snippets, and certbot. Doing that by hand twice is slow and drifts; the two-host
default (from the PR #10 Opus reviews) doubles it. Terraform makes the hosts reproducible and puts the
security choices (open port 22, no sudo for `deploy`, IMDS hop limit) where they can be reviewed.

## How (key decisions)

| Decision | Choice | Alternative rejected |
|---|---|---|
| Hosts | two instances, separate SGs, keys and EIPs | one shared host (docker group = root: staging could read production) |
| Network | default VPC, public subnet, no NAT/ALB | custom VPC + NAT (~$35/month NAT alone, nothing to put behind it) |
| AMI | Canonical owner `099720109477`, `ubuntu-noble-24.04-<arch>-server-*`, most recent; `ignore_changes = [ami, user_data]` | SSM parameter (equally fine); tracking new AMIs (would replace production on a routine apply) |
| Architecture | amd64 (`t3`) | Graviton `t4g`: the CD image is amd64-only today |
| Port 22 | open to `0.0.0.0/0` by default (`admin_ssh_cidrs`) | allow-listing GitHub runner IPs (thousands of changing ranges; beyond SG rule limits) |
| SSH hardening | keys only, no root, `AllowUsers deploy ubuntu`, `MaxAuthTries 4`, fail2ban (sshd, systemd backend) | password auth / no fail2ban |
| `deploy` sudo | **none**: `deploy-stack` runs no sudo; admin work uses `ubuntu` with the owner's own key (EC2 key pair) | the checklist's `NOPASSWD:ALL` (unneeded; hygiene only, since docker group is root-equivalent anyway) |
| Docker | Docker's apt repo, release key fingerprint checked before use | `get.docker.com` script (unpinned, unverifiable) |
| Secrets | none in user_data; `.env` arrives via the pipeline, FCM file via the owner | baking anything into user_data (readable through IMDS) |
| IMDS | v2 only, hop limit 1 (containers cannot reach it) | hop limit 2 (containers could read the instance role) |
| Embedded files | `deploy/nginx/*` and `bootstrap.sh` embedded gz+b64 in cloud-init (≈9 KB of 16 KB) | inline YAML blocks (indentation-fragile, ~15 KB) |
| Production protection | `disable_api_termination`, `prevent_destroy` on instance and EIP, root volume kept on termination | none |
| Snapshots | DLM daily at 03:00 UTC (after the 02:00 `pg_dump`), keep 7, crash-consistent | AWS Backup (more moving parts for one volume) |
| Offsite dumps | optional bucket (off by default): versioned, **Object Lock (governance, `backup_retention_days`)**, public access blocked, TLS-only policy, lifecycle; instance role can put/get/list `backups/*` only, no delete, no lock bypass (added after the automated security review: versioning alone let a compromised host overwrite every dump and wait out the 30-day noncurrent expiry) | always-on bucket; compliance mode (unremovable even by root); a deny-overwrite policy (`s3:if-none-match`, needs a script change); B2/rclone stays documented as the outside-AWS option |
| Cron PATH | `backup_cron.sh` appends `/usr/local/bin:/snap/bin` | relying on cron's `/usr/bin:/bin` (the snap AWS CLI would never be found and uploads would silently skip) |
| State | local, gitignored; `backend.tf.example` for S3 (`use_lockfile`) | committing state / a bucket bootstrapped by this same config |
| Patching | full upgrade on first boot (reboot if required), then unattended **security** updates, no automatic reboot; Docker's repo excluded | auto-reboot (restarts production at random) |

## What's involved

| Area | Files |
|---|---|
| Terraform | `deploy/terraform/{versions,variables,main,backups,outputs}.tf`, `.terraform.lock.hcl` (darwin arm64/amd64, linux amd64), `.gitignore`, `terraform.tfvars.example`, `backend.tf.example`, `README.md` (cost table) |
| First boot | `deploy/terraform/templates/cloud-init.yaml.tftpl`, `templates/bootstrap.sh` (installed as `/usr/local/sbin/workchop-bootstrap`, idempotent) |
| Reused as-is | `deploy/nginx/{workchop-proxy,websocket-upgrade}.conf`, `api.workchop.app.conf`, `staging-api.workchop.app.conf` |
| Script | `scripts/backup_cron.sh` (PATH line only) |
| Docs | `docs/deployment/AWS_EC2.md` (new), `docs/deployment/OWNER-SETUP-CHECKLIST.md` (steps 1-3 EC2 path + Namecheap DNS, step 8 uses the admin user, generic deploy-key install fixed: `ssh-copy-id` cannot log in as a password-less `deploy`) |

Resources (default): 1 key pair, 2 SGs + 8 rules, 2 instances, 2 EIPs, DLM role + attachment + policy
(18). Bucket on: +11 (bucket, public access block, ownership, versioning, Object Lock, SSE, lifecycle,
policy, role, role policy, instance profile).

## Verification

| Check | Result |
|---|---|
| `terraform fmt -check -recursive` | clean |
| `terraform init -backend=false` + `terraform validate` (AWS provider 6.75.0) | valid |
| cloud-init rendered for both hosts in a provider-less scratch config, parsed as YAML, every gz+b64 file decoded and compared byte-for-byte with its repo source | identical; 9064 / 9083 bytes |
| `shellcheck` `templates/bootstrap.sh`, `scripts/backup_cron.sh` | clean (pre-existing SC2012 info in `backup_cron.sh`) |
| CI on the PR | see the PR |
| **Not run:** `cloud-init schema` (not available on macOS), `terraform plan/apply`, first boot, DLM, S3 upload, certbot | no AWS account was touched, by design; the owner's first `plan` and the first staging deploy are the real test |

## Operate / roll back

- Build: `docs/deployment/AWS_EC2.md` section 4 (owner). Then DNS at Namecheap (section 5), then the
  owner checklist from step 4.
- Change size: edit tfvars, `plan`, `apply` (stop/start, EIP and disk kept).
- Re-run first-boot setup on a host: `sudo /usr/local/sbin/workchop-bootstrap`.
- Remove staging: `terraform destroy -target=aws_eip.staging -target=aws_instance.staging` (or
  `-replace` to rebuild). Production removal needs termination protection and `prevent_destroy`
  switched off first, on purpose.
- Revert the PR: no runtime effect (nothing deployed reads `deploy/terraform/`); the `backup_cron.sh`
  PATH line is harmless on any host.

## Follow-ups

- CI does not check `deploy/terraform/` yet (no `terraform fmt/validate` job), and the docs-only
  classifier counts it as code, so infra-only PRs run the full suite. A small `terraform` job plus
  classifying `deploy/terraform/**` as non-app would fix both.
- Close port 22: a self-hosted runner in the VPC or SSM-based deploys (pipeline change).
- Multi-arch image in `cd-staging.yml` would allow `t4g` (~20 % cheaper).
- SSM Session Manager for admin access (instance profile + `AmazonSSMManagedInstanceCore`) would
  remove the need for the admin SSH key.
- CloudWatch alarms (status check failed, disk) are not built; an uptime monitor on `/api/v1/health`
  is in the owner checklist.
