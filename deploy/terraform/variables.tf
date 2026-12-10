# ---------------------------------------------------------------------------
# Account and region
# ---------------------------------------------------------------------------

variable "aws_region" {
  description = <<-EOT
    AWS region for both hosts. Default eu-west-1 (Ireland): enabled on every account, cheap,
    ~100 ms from Lagos. af-south-1 (Cape Town) is closer to Nigeria but is an opt-in region
    (enable it first under Account -> AWS Regions) and costs roughly 15-25% more.
  EOT
  type        = string
  default     = "eu-west-1"
}

variable "aws_profile" {
  description = "Named AWS CLI profile (e.g. an SSO profile). null = the standard credential chain (AWS_PROFILE / env vars)."
  type        = string
  default     = null
}

variable "name_prefix" {
  description = "Prefix for every resource name and the Project tag."
  type        = string
  default     = "workchop"

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{1,20}$", var.name_prefix))
    error_message = "name_prefix must be 2-21 characters: lowercase letters, digits and hyphens, starting with a letter."
  }
}

variable "tags" {
  description = "Extra tags merged into every resource (e.g. { Owner = \"...\", CostCenter = \"...\" })."
  type        = map(string)
  default     = {}
}

# ---------------------------------------------------------------------------
# Instances
# ---------------------------------------------------------------------------

variable "cpu_architecture" {
  description = <<-EOT
    CPU architecture of the hosts and of the Ubuntu AMI. Keep "amd64": the CD pipeline builds a
    linux/amd64-only image today. Switch to "arm64" (and t4g.* instance types, ~20% cheaper) only
    after cd-staging.yml builds a multi-arch image; otherwise `docker pull` fails on the host.
  EOT
  type        = string
  default     = "amd64"

  validation {
    condition     = contains(["amd64", "arm64"], var.cpu_architecture)
    error_message = "cpu_architecture must be amd64 or arm64."
  }
}

variable "production_instance_type" {
  description = "Production instance type. t3.medium = 2 vCPU / 4 GB; the compose memory limits add up to about 3.1 GB."
  type        = string
  default     = "t3.medium"
}

variable "staging_instance_type" {
  description = "Staging instance type. t3.small = 2 vCPU / 2 GB, plus the 2 GB swap file; enough for smoke tests."
  type        = string
  default     = "t3.small"
}

variable "production_cpu_credits" {
  description = "T-family CPU credit mode for production. \"unlimited\" never throttles (a sustained spike is billed per vCPU-hour); \"standard\" throttles to baseline instead."
  type        = string
  default     = "unlimited"

  validation {
    condition     = contains(["standard", "unlimited"], var.production_cpu_credits)
    error_message = "production_cpu_credits must be standard or unlimited."
  }
}

variable "staging_cpu_credits" {
  description = "T-family CPU credit mode for staging. \"standard\" caps the bill; staging may run slower under load."
  type        = string
  default     = "standard"

  validation {
    condition     = contains(["standard", "unlimited"], var.staging_cpu_credits)
    error_message = "staging_cpu_credits must be standard or unlimited."
  }
}

variable "production_root_volume_gb" {
  description = "Production root volume (gp3, encrypted). Holds Docker images, the Postgres volume and local pg_dump backups (30 days)."
  type        = number
  default     = 40

  validation {
    condition     = var.production_root_volume_gb >= 30
    error_message = "production_root_volume_gb must be at least 30."
  }
}

variable "staging_root_volume_gb" {
  description = "Staging root volume (gp3, encrypted)."
  type        = number
  default     = 20

  validation {
    condition     = var.staging_root_volume_gb >= 16
    error_message = "staging_root_volume_gb must be at least 16."
  }
}

variable "production_swap_gb" {
  description = "Swap file size on production, in GB."
  type        = number
  default     = 2
}

variable "staging_swap_gb" {
  description = "Swap file size on staging, in GB."
  type        = number
  default     = 2
}

# ---------------------------------------------------------------------------
# Access
# ---------------------------------------------------------------------------

variable "admin_ssh_cidrs" {
  description = <<-EOT
    IPv4 CIDRs allowed to reach port 22. Default 0.0.0.0/0 on purpose: GitHub-hosted runners
    deploy over SSH from thousands of changing IPs (far more than a security group's rule limit),
    so narrowing this breaks CD unless you move to a self-hosted runner or another transport.
    Port 22 is protected by key-only auth (no passwords, no root login), an AllowUsers list
    and fail2ban. See docs/deployment/AWS_EC2.md.
  EOT
  type        = list(string)
  default     = ["0.0.0.0/0"]

  validation {
    condition     = length(var.admin_ssh_cidrs) > 0 && alltrue([for c in var.admin_ssh_cidrs : can(cidrhost(c, 0))])
    error_message = "admin_ssh_cidrs must be a non-empty list of valid IPv4 CIDRs."
  }
}

variable "admin_public_key" {
  description = <<-EOT
    Your OWN SSH public key (contents of ~/.ssh/<key>.pub) for the default `ubuntu` admin user,
    which has sudo. Used for certbot, nginx and the FCM file. Never give this key to GitHub.
  EOT
  type        = string

  validation {
    condition     = can(regex("^(ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp(256|384|521)) ", var.admin_public_key))
    error_message = "admin_public_key must be an OpenSSH public key line (ssh-ed25519 ...)."
  }
}

variable "deploy_public_keys" {
  description = <<-EOT
    The `deploy` user's public key per environment (the private halves go into the GitHub
    Environment secret VPS_SSH_KEY). One key per environment: the staging key must never open
    production. Generate them on your machine (ssh-keygen); Terraform never creates private keys.
  EOT
  type = object({
    production = string
    staging    = string
  })

  validation {
    condition = alltrue([
      for k in [var.deploy_public_keys.production, var.deploy_public_keys.staging] :
      can(regex("^(ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp(256|384|521)) ", k))
    ])
    error_message = "Each deploy_public_keys entry must be an OpenSSH public key line (ssh-ed25519 ...)."
  }

  validation {
    condition     = trimspace(var.deploy_public_keys.production) != trimspace(var.deploy_public_keys.staging)
    error_message = "Use a different deploy key for production and staging."
  }
}

# ---------------------------------------------------------------------------
# DNS (outputs only: DNS lives at Namecheap, not Route 53)
# ---------------------------------------------------------------------------

variable "domain" {
  description = "Apex domain. Only used to print the DNS records to create; the nginx files in deploy/nginx/ carry the hostnames themselves."
  type        = string
  default     = "workchop.app"
}

variable "production_host_label" {
  description = "DNS host label for production (api -> api.<domain>)."
  type        = string
  default     = "api"
}

variable "staging_host_label" {
  description = "DNS host label for staging (staging-api -> staging-api.<domain>)."
  type        = string
  default     = "staging-api"
}

# ---------------------------------------------------------------------------
# Backups
# ---------------------------------------------------------------------------

variable "ebs_snapshot_retain_count" {
  description = "Daily EBS snapshots of the production root volume to keep (AWS DLM)."
  type        = number
  default     = 7

  validation {
    condition     = var.ebs_snapshot_retain_count >= 1 && var.ebs_snapshot_retain_count <= 1000
    error_message = "ebs_snapshot_retain_count must be between 1 and 1000."
  }
}

variable "ebs_snapshot_time_utc" {
  description = "Daily snapshot start time (UTC, HH:MM). After the 02:00 pg_dump cron so the snapshot also holds that dump."
  type        = string
  default     = "03:00"

  validation {
    condition     = can(regex("^([01][0-9]|2[0-3]):[0-5][0-9]$", var.ebs_snapshot_time_utc))
    error_message = "ebs_snapshot_time_utc must be HH:MM (24h)."
  }
}

variable "enable_offsite_backup_bucket" {
  description = <<-EOT
    Create a private, versioned S3 bucket with Object Lock (governance mode) for the production
    pg_dump uploads and give the production host an instance role for it (put/get/list under
    backups/, no delete, no lock bypass). Off by default. When on, set ENABLE_CLOUD_BACKUP=true, CLOUD_PROVIDER=s3 and
    AWS_S3_BUCKET=<output backup_bucket_name> in .env.production.
  EOT
  type        = bool
  default     = false
}

variable "backup_bucket_name" {
  description = "Bucket name when enable_offsite_backup_bucket = true. null = \"<name_prefix>-db-backups-<account id>\" (globally unique)."
  type        = string
  default     = null
}

variable "backup_retention_days" {
  description = "Days each pg_dump version is locked (Object Lock, governance) and kept as the current version. Overwritten versions expire 30 days after they become noncurrent, never before their lock ends."
  type        = number
  default     = 90

  validation {
    condition     = var.backup_retention_days >= 7
    error_message = "backup_retention_days must be at least 7."
  }
}
