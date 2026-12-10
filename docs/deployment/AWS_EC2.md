# Hosting on AWS EC2 (Terraform)

This is the EC2 path for steps 1 to 3 of `docs/deployment/OWNER-SETUP-CHECKLIST.md` (hosts, DNS,
SSH). `deploy/terraform/` builds the **two hosts** the pipeline expects (production and a separate,
smaller staging host) and leaves each one ready for the first deploy. **You run `terraform plan`
and `terraform apply` yourself**, against the AWS account you choose. Nothing in this repo has
created any AWS resource.

When you finish this page, go back to the checklist at **step 4** (GitHub branches).

## 1. What gets built

| Resource | Production | Staging |
|---|---|---|
| EC2 instance | `t3.medium` (2 vCPU / 4 GB), x86 | `t3.small` (2 vCPU / 2 GB) + 2 GB swap |
| OS | Ubuntu 24.04 LTS (Canonical AMI, latest at first apply) | same |
| Root disk | 40 GB gp3, encrypted, **kept if the instance is terminated** | 20 GB gp3, encrypted |
| Public IP | Elastic IP (`prevent_destroy`) | Elastic IP |
| Firewall | own security group: 22, 80, 443 in; all out | own security group, same rules |
| Protection | API termination protection + Terraform `prevent_destroy` | none |
| Backups | daily EBS snapshot (AWS DLM, keep 7) + optional S3 bucket for `pg_dump` | none (staging data is disposable) |

Both hosts use the account's **default VPC** (public subnets, internet gateway). No NAT gateway, no
load balancer, no RDS: the database and Redis run in the compose stack, as on any VPS.

On first boot, cloud-init (`deploy/terraform/templates/cloud-init.yaml.tftpl` +
`templates/bootstrap.sh`) does everything the generic checklist does by hand:

| On the host | Value |
|---|---|
| `deploy` user | your per-environment deploy key, in the `docker` group, **no sudo** (the pipeline never uses it) |
| `ubuntu` user | the admin: your own key (EC2 key pair), passwordless sudo; use it for certbot and the FCM file |
| Docker | Engine + Compose v2 from Docker's apt repository (key fingerprint checked) |
| Deploy directory | `/opt/workchop` (production) or `/opt/workchop-staging` (staging) + `secrets/`, owned by `deploy` |
| Staging FCM file | `secrets/fcm-service-account.json` = `{}` (UID 1000, mode 600), so staging never needs the production service account |
| nginx | installed; `deploy/nginx/` files written to `/etc/nginx/snippets/`, `/etc/nginx/conf.d/` and `sites-available/`, site enabled, default site removed (HTTP only until you run certbot) |
| certbot | `certbot` + `python3-certbot-nginx` installed (you run it once DNS resolves) |
| SSH | keys only, no root login, `AllowUsers deploy ubuntu`, fail2ban on `sshd` (5 failures in 10 min → 1 h ban) |
| Patching | full upgrade on first boot (reboots once if the kernel changed), then nightly unattended **security** updates, no automatic reboot |
| Other | swap 2 GB (`vm.swappiness=10`), timezone UTC, journald capped at 500 MB / 1 month |

No secret is in the instance's user data (anything on the host that can reach the metadata service
can read it). Secrets reach the host only through the pipeline (`.env`) and through you (FCM file).

## 2. Decide before `terraform apply`

These are yours to make. Everything else has a default.

| Decision | Default | Notes |
|---|---|---|
| **AWS account and profile** | none | Use the account Workchop should be billed to, through a named profile for that account only (`aws_profile`). Run `aws sts get-caller-identity --profile <p>` and read the account ID before every plan: a wrong profile builds the hosts in someone else's account. |
| **Region** | `eu-west-1` (Ireland) | Enabled everywhere, ~100 ms to Lagos. `af-south-1` (Cape Town) is closer but is an **opt-in** region (Account → AWS Regions → Enable, takes minutes) and costs roughly 15-25 % more. `eu-west-2` (London) is a fine alternative. |
| **Instance sizes** | prod `t3.medium`, staging `t3.small` | The compose memory limits add up to ~3.1 GB, so production needs 4 GB. Keep x86 (`t3`): the pipeline builds an amd64-only image, so Graviton (`t4g`, ~20 % cheaper) fails to pull until the image is multi-arch. |
| **Admin SSH CIDRs** | `0.0.0.0/0` | See section 6. Narrowing it breaks CD with GitHub-hosted runners. |
| **Offsite pg_dump bucket** | off | `enable_offsite_backup_bucket = true` creates a private S3 bucket with Object Lock in the same account and an instance role allowed only to put/get/list `backups/` (no delete, no lock bypass). Alternative: Backblaze B2 via rclone (`docs/deployment/BACKUPS_GUIDE.md`), which keeps backups outside AWS entirely. |

## 3. Approximate monthly cost

On-demand, `eu-west-1`, 730 hours/month, default sizes. **Approximate, from AWS's public price list
as of 2026-12-10; confirm in the AWS Pricing Calculator before you rely on it.** Prices exclude VAT.

| Item | Unit price (approx.) | Monthly |
|---|---|---|
| Production `t3.medium` | $0.0456/h | ~$33.30 |
| Staging `t3.small` | $0.0228/h | ~$16.60 |
| EBS gp3 40 GB + 20 GB | $0.088/GB-month | ~$5.30 |
| 2 public IPv4 addresses (Elastic IPs; charged even when attached) | $0.005/h each | ~$7.30 |
| EBS snapshots (7 daily, incremental; mostly the changed blocks) | $0.05/GB-month | ~$0.50-2.00 |
| Data transfer out | first 100 GB/month free, then ~$0.09/GB | ~$0 at launch |
| S3 offsite bucket (if enabled; small gzip dumps) | ~$0.023/GB-month | < $0.50 |
| DLM, security groups, key pair | free | $0 |
| **Total** | | **~$63-65/month** |

Ways to lower it: a 1-year Compute Savings Plan (about 30-40 % off the instances), or stop staging
when it is idle (its EBS and IP are still billed, ~$5.50/month). Production runs CPU credits in
`unlimited` mode: a sustained spike above the 20 % baseline is billed (~$0.05 per vCPU-hour) instead
of throttled; set `production_cpu_credits = "standard"` to cap the bill instead.

## 4. Build the hosts (you run these)

Prerequisites on your Mac: Terraform 1.6+ (`brew install terraform`), AWS CLI v2.

1. **Keys.** The admin key is your own (an existing `~/.ssh/id_ed25519.pub` is fine). The deploy keys
   are new, one per environment (the same keys as checklist step 3):
   ```bash
   ssh-keygen -t ed25519 -f ~/.ssh/workchop_deploy_staging -C "gha-workchop-staging" -N ""
   ssh-keygen -t ed25519 -f ~/.ssh/workchop_deploy_prod    -C "gha-workchop-prod"    -N ""
   ```
2. **Log in to the right account.**
   ```bash
   aws configure sso --profile <workchop-profile>     # once, if the profile does not exist yet
   aws sso login --profile <workchop-profile>
   aws sts get-caller-identity --profile <workchop-profile>   # read the Account ID: is it Workchop's?
   ```
3. **Variables.**
   ```bash
   cd deploy/terraform
   cp terraform.tfvars.example terraform.tfvars     # gitignored
   $EDITOR terraform.tfvars
   ```
   Paste the **public** key lines (`cat ~/.ssh/workchop_deploy_prod.pub` and so on). Never a private key.
4. **Plan, read, apply.**
   ```bash
   terraform init
   terraform plan -out tfplan
   terraform apply tfplan
   ```
   The plan should **add about 18 resources** and change or destroy nothing (2 instances, 2 Elastic
   IPs, 2 security groups with 8 rules, the key pair, the DLM role and policy; the bucket adds 11
   more). If it wants to destroy anything on a later run, stop and read why.
5. **Outputs.**
   ```bash
   terraform output elastic_ips
   terraform output namecheap_a_records
   terraform output github_environment_values
   ```
6. **Wait for first boot** (5-10 minutes, plus one reboot if the kernel was upgraded):
   ```bash
   ssh -i ~/.ssh/<admin key> ubuntu@<STAGING IP> 'cloud-init status --wait --long; cat /var/lib/workchop/bootstrap.done'
   ssh -i ~/.ssh/workchop_deploy_staging deploy@<STAGING IP> 'docker compose version && ls -la /opt/workchop-staging && echo ok'
   ssh -i ~/.ssh/workchop_deploy_prod    deploy@<PROD IP>    'docker compose version && ls -la /opt/workchop && echo ok'
   ```
   If `cloud-init status` says `error`, read `/var/log/cloud-init-output.log` (lines start with
   `[workchop-bootstrap]`). The script is idempotent: fix the cause, then
   `sudo /usr/local/sbin/workchop-bootstrap`.
7. **Back up the state.** `deploy/terraform/terraform.tfstate` is the only record of what Terraform
   manages. It is gitignored; keep a copy in private storage, or move it to S3 (`backend.tf.example`).

## 5. DNS at Namecheap

`workchop.app` is registered and served at Namecheap. The landing site's records (on Vercel) stay as
they are; you only **add** two A records.

1. Namecheap → **Domain List** → **Manage** next to `workchop.app` → **Advanced DNS**.
2. Under **Host Records** → **Add New Record**, twice (values from `terraform output namecheap_a_records`):

   | Type | Host | Value | TTL |
   |---|---|---|---|
   | A Record | `api` | `<PROD IP>` | 5 min |
   | A Record | `staging-api` | `<STAGING IP>` | 5 min |

   Save each row with the green tick. If the domain's nameservers are not "Namecheap BasicDNS"
   (for example Vercel's), add the records where those nameservers are managed instead.
3. Check (usually a few minutes):
   ```bash
   dig +short api.workchop.app
   dig +short staging-api.workchop.app
   ```
   Both must print the Elastic IPs before you run certbot (checklist step 8).

## 6. Security model

- **Port 22 is open to the internet, on purpose.** The CD workflows SSH from GitHub-hosted runners,
  whose addresses come from thousands of changing ranges (more than a security group can hold, and
  they change weekly). Protection on that port instead: public-key authentication only (no
  passwords, no keyboard-interactive), no root login, `AllowUsers deploy ubuntu`, `MaxAuthTries 4`,
  fail2ban, and nightly security updates. To close it later: a self-hosted runner inside the VPC,
  or deploys over AWS Systems Manager instead of SSH (both change the pipeline).
- **`deploy` has no sudo but is root-equivalent anyway** through the docker group. Keeping sudo off
  is hygiene (the pipeline never needs it; admin work happens with *your* key as `ubuntu`), not a
  security boundary. This is why staging and production are separate hosts with separate keys.
- **Metadata service:** IMDSv2 only, hop limit 1, so containers on the Docker bridge network cannot
  reach it or the production instance role.
- **No database or Redis port is open** (security group, and the compose file publishes none; the API
  binds `127.0.0.1`). There is no host firewall (`ufw`): the security group is the firewall.
- Root volumes are encrypted with the account's default EBS key.

## 7. Backups on EC2

| Layer | What | Where | Kept |
|---|---|---|---|
| App (always) | `pg_dump` at 02:00, installed by the production deploy | `/opt/workchop/backups/` on the root volume | 30 days |
| EBS snapshot (always) | whole production root volume, daily at 03:00 UTC (AWS DLM) | EBS snapshots in the region | 7 |
| Offsite (optional) | each `pg_dump`, uploaded by `scripts/backup_cron.sh` | S3 `s3://<bucket>/backups/YYYY/MM/` | `backup_retention_days` (90) |

To turn on the S3 copy: set `enable_offsite_backup_bucket = true`, `terraform apply` (this attaches
an instance role to production, which AWS applies without a restart), install the AWS CLI on the
existing host once (`ssh ubuntu@<PROD IP> 'sudo snap install aws-cli --classic'`; a host built with
the flag already on has it), then add to `.env.production`, re-encrypt and deploy:

```
ENABLE_CLOUD_BACKUP=true
CLOUD_PROVIDER=s3
AWS_S3_BUCKET=<terraform output backup_bucket_name>
```

Next day: `aws s3 ls s3://<bucket>/backups/ --recursive --profile <workchop-profile>` from your Mac.
The bucket has **Object Lock in governance mode**: every uploaded version is locked for
`backup_retention_days`. The instance role can neither delete objects nor bypass the lock, so a
compromised host cannot wipe the offsite copies; overwriting a dump only adds a version, and the
locked original stays. Your own admin role can still bypass governance mode (to clean up a mistake);
compliance mode, which binds even the account root, was not chosen for that reason.

Restore from a snapshot (whole disk): EC2 → Snapshots → the snapshot → Create volume (same AZ) →
stop the instance → detach the old root volume → attach the new one as `/dev/sda1` → start. The
database comes back as after a power cut. For a single bad migration, `scripts/restore_db.sh` with
the pre-migration dump is quicker (`docs/deployment/BACKUPS_GUIDE.md`).

## 8. Operating the hosts

- **Changing the instance type:** edit `terraform.tfvars`, `plan`, `apply`. AWS stops and starts the
  instance (1-2 minutes of downtime; the Elastic IP and the disk stay).
- **New Ubuntu AMI or edited cloud-init:** ignored for existing hosts on purpose
  (`ignore_changes = [ami, user_data]`), so a routine `apply` never replaces production. Patch running
  hosts with apt; reboot in a quiet hour when `/var/run/reboot-required` exists.
- **Rebuilding staging:** `terraform apply -replace=aws_instance.staging` (the EIP moves to the new
  instance; GitHub's `VPS_HOST` and DNS stay valid; the host key changes).
- **Removing production** is deliberately hard: switch off termination protection, remove the
  `prevent_destroy` lines, then destroy. The root volume is kept (`delete_on_termination = false`).
- **Host key:** on first SSH, compare the fingerprint with
  `aws ec2 get-console-output --instance-id <id> --profile <p> --output text | grep -A5 'BEGIN SSH HOST KEY'`.

## 9. What has and has not been verified

| Check | Status |
|---|---|
| `terraform fmt -check -recursive`, `terraform init -backend=false`, `terraform validate` | passed locally (AWS provider 6.x) |
| cloud-init rendered for both hosts, parsed as YAML, every embedded file decoded and compared | passed locally; ~9 KB each (EC2 limit 16 KB) |
| `shellcheck` on `templates/bootstrap.sh` and `scripts/backup_cron.sh` | clean (one pre-existing info note in `backup_cron.sh`) |
| `cloud-init schema` | **not run**: cloud-init is not available on macOS |
| `terraform plan` / `apply`, first boot, DLM snapshots, S3 upload, certbot | **not run**: no AWS account was used. Your first `plan` and the first staging deploy are the real test. |
| Cost figures | **from memory of AWS's price list**, not fetched live; check the Pricing Calculator |
