# deploy/terraform: the two Workchop EC2 hosts

Builds a **production** and a separate **staging** EC2 host, each ready for the CD pipeline
(`.github/actions/deploy-stack/action.yml`) on first boot. The owner's step-by-step guide, the
decisions to make first and the security model are in **`docs/deployment/AWS_EC2.md`**.

> Run `plan`/`apply` yourself, against the AWS account you chose, with a profile for that account
> only. This directory contains no account IDs, IPs or keys, and nothing here has been applied.

| File | What |
|---|---|
| `versions.tf` | Terraform >= 1.6, AWS provider `~> 6.0`, default tags |
| `variables.tf` | every input, with defaults and validation |
| `main.tf` | Ubuntu 24.04 AMI, security groups, the two instances, Elastic IPs, admin key pair |
| `backups.tf` | daily EBS snapshots of the production root volume (DLM); optional S3 bucket + instance role for `pg_dump` uploads |
| `outputs.tf` | Elastic IPs, instance IDs, Namecheap A records, SSH commands, GitHub Environment values |
| `templates/cloud-init.yaml.tftpl` | first-boot config (users, packages, sshd, fail2ban, journald, nginx files) |
| `templates/bootstrap.sh` | first-boot script (swap, Docker, deploy dirs, nginx site, services); idempotent |
| `terraform.tfvars.example` | copy to `terraform.tfvars` (gitignored) |
| `backend.tf.example` | optional S3 remote state |
| `.terraform.lock.hcl` | provider checksums (darwin arm64/amd64, linux amd64); committed |

```bash
cd deploy/terraform
cp terraform.tfvars.example terraform.tfvars && $EDITOR terraform.tfvars
aws sso login --profile <workchop-profile> && aws sts get-caller-identity --profile <workchop-profile>
terraform init
terraform plan -out tfplan      # expect ~18 to add, 0 to change, 0 to destroy
terraform apply tfplan
terraform output namecheap_a_records
```

The nginx site files are read from `../nginx/`; edit them there (hostnames, `API_PORT`) and they
apply to hosts built afterwards. Existing hosts ignore user-data changes on purpose.

## Approximate monthly cost

On-demand `eu-west-1`, 730 h/month, default sizes. **Approximate, as of 2026-12-10, from AWS's
public price list (not fetched live): check the AWS Pricing Calculator.** Excludes VAT.

| Item | Monthly |
|---|---|
| Production `t3.medium` ($0.0456/h) | ~$33.30 |
| Staging `t3.small` ($0.0228/h) | ~$16.60 |
| EBS gp3, 40 + 20 GB ($0.088/GB-month) | ~$5.30 |
| 2 public IPv4 / Elastic IPs ($0.005/h each, charged while attached) | ~$7.30 |
| EBS snapshots, 7 daily incremental ($0.05/GB-month) | ~$0.50-2.00 |
| Data transfer out (first 100 GB/month free) | ~$0 |
| Optional S3 backups bucket | < $0.50 |
| **Total** | **~$63-65** |

`af-south-1` (Cape Town, opt-in region) is roughly 15-25 % more. A 1-year Compute Savings Plan
takes about 30-40 % off the instance lines.

## Local checks

```bash
terraform fmt -check -recursive
terraform init -backend=false && terraform validate
shellcheck templates/bootstrap.sh
```
