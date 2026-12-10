# Two EC2 hosts for the Workchop compose stack: production and staging, each with its own
# security group, Elastic IP, encrypted gp3 root volume and `deploy` user key. The hosts
# come up ready for the CD pipeline (.github/actions/deploy-stack/action.yml); see
# docs/deployment/AWS_EC2.md for the owner's steps.
#
# Production and staging are written as separate resource blocks on purpose: Terraform's
# `prevent_destroy` must be a literal, and only production gets it (plus API termination
# protection). Everything that can be shared is driven by local.hosts.

data "aws_vpc" "default" {
  # The account's default VPC (public subnets, internet gateway, no NAT). Enough for two
  # single-host stacks; no load balancer or NAT gateway is built.
  default = true
}

data "aws_partition" "current" {}

data "aws_caller_identity" "current" {}

# Ubuntu 24.04 LTS (noble), published by Canonical (owner 099720109477).
data "aws_ami" "ubuntu" {
  most_recent = true
  owners      = ["099720109477"]

  filter {
    name   = "name"
    values = ["ubuntu/images/hvm-ssd-gp3/ubuntu-noble-24.04-${var.cpu_architecture}-server-*"]
  }

  filter {
    name   = "virtualization-type"
    values = ["hvm"]
  }

  filter {
    name   = "root-device-type"
    values = ["ebs"]
  }
}

locals {
  nginx_dir = "${path.module}/../nginx"

  # Paths, ports and file names match the pipeline and docs/deployment/OWNER-SETUP-CHECKLIST.md.
  hosts = {
    production = {
      deploy_path       = "/opt/workchop"
      nginx_site_source = "api.workchop.app.conf"
      nginx_site_name   = "workchop-api"
      swap_gb           = var.production_swap_gb
      install_aws_cli   = var.enable_offsite_backup_bucket
      deploy_public_key = trimspace(var.deploy_public_keys.production)
      fqdn              = "${var.production_host_label}.${var.domain}"
      dns_label         = var.production_host_label
    }
    staging = {
      deploy_path       = "/opt/workchop-staging"
      nginx_site_source = "staging-api.workchop.app.conf"
      nginx_site_name   = "workchop-api-staging"
      swap_gb           = var.staging_swap_gb
      install_aws_cli   = false
      deploy_public_key = trimspace(var.deploy_public_keys.staging)
      fqdn              = "${var.staging_host_label}.${var.domain}"
      dns_label         = var.staging_host_label
    }
  }

  user_data = {
    for env, h in local.hosts : env => templatefile("${path.module}/templates/cloud-init.yaml.tftpl", {
      stack_env         = env
      hostname          = "${var.name_prefix}-${env}"
      deploy_user       = "deploy"
      deploy_public_key = h.deploy_public_key
      nginx_site_name   = h.nginx_site_name
      host_env = join("\n", [
        "STACK_ENV=${env}",
        "DEPLOY_USER=deploy",
        "DEPLOY_PATH=${h.deploy_path}",
        "SWAP_GB=${h.swap_gb}",
        "NGINX_SITE_NAME=${h.nginx_site_name}",
        "INSTALL_AWS_CLI=${h.install_aws_cli}",
        "",
      ])
      bootstrap_gz       = base64gzip(file("${path.module}/templates/bootstrap.sh"))
      nginx_proxy_gz     = base64gzip(file("${local.nginx_dir}/workchop-proxy.conf"))
      nginx_websocket_gz = base64gzip(file("${local.nginx_dir}/websocket-upgrade.conf"))
      nginx_site_gz      = base64gzip(file("${local.nginx_dir}/${h.nginx_site_source}"))
    })
  }

  # IMDSv2 only, and a hop limit of 1 so containers on the Docker bridge network cannot
  # reach the metadata service (and the production instance role, when it exists).
  metadata_options = {
    http_endpoint               = "enabled"
    http_tokens                 = "required"
    http_put_response_hop_limit = 1
    instance_metadata_tags      = "disabled"
  }

  prod_snapshot_tag = { "${var.name_prefix}:dlm" = "daily-production-root" }
}

# ---------------------------------------------------------------------------
# Admin key pair (your own key, for the `ubuntu` user with sudo)
# ---------------------------------------------------------------------------

resource "aws_key_pair" "admin" {
  key_name   = "${var.name_prefix}-admin"
  public_key = trimspace(var.admin_public_key)
}

# ---------------------------------------------------------------------------
# Security groups: one per environment. 80/443 from anywhere, 22 from
# var.admin_ssh_cidrs (default anywhere: see the variable). No database or
# Redis port: the compose stack publishes none, and the API binds 127.0.0.1.
# ---------------------------------------------------------------------------

resource "aws_security_group" "host" {
  for_each = local.hosts

  name        = "${var.name_prefix}-${each.key}"
  description = "Workchop ${each.key}: SSH, HTTP, HTTPS in; all out"
  vpc_id      = data.aws_vpc.default.id

  tags = {
    Name        = "${var.name_prefix}-${each.key}"
    Environment = each.key
  }
}

resource "aws_vpc_security_group_ingress_rule" "http" {
  for_each = local.hosts

  security_group_id = aws_security_group.host[each.key].id
  description       = "HTTP (certbot HTTP-01 and the redirect to HTTPS)"
  ip_protocol       = "tcp"
  from_port         = 80
  to_port           = 80
  cidr_ipv4         = "0.0.0.0/0"
}

resource "aws_vpc_security_group_ingress_rule" "https" {
  for_each = local.hosts

  security_group_id = aws_security_group.host[each.key].id
  description       = "HTTPS (API, Paystack and Dojah webhooks)"
  ip_protocol       = "tcp"
  from_port         = 443
  to_port           = 443
  cidr_ipv4         = "0.0.0.0/0"
}

resource "aws_vpc_security_group_ingress_rule" "ssh" {
  for_each = {
    for pair in setproduct(keys(local.hosts), var.admin_ssh_cidrs) :
    "${pair[0]}|${pair[1]}" => { env = pair[0], cidr = pair[1] }
  }

  security_group_id = aws_security_group.host[each.value.env].id
  description       = "SSH: GitHub Actions deploys + admin (key-only, fail2ban)"
  ip_protocol       = "tcp"
  from_port         = 22
  to_port           = 22
  cidr_ipv4         = each.value.cidr
}

resource "aws_vpc_security_group_egress_rule" "all" {
  for_each = local.hosts

  security_group_id = aws_security_group.host[each.key].id
  description       = "All outbound (apt, GHCR, Paystack, Dojah, SMTP, S3)"
  ip_protocol       = "-1"
  cidr_ipv4         = "0.0.0.0/0"
}

# ---------------------------------------------------------------------------
# Production host
# ---------------------------------------------------------------------------

resource "aws_instance" "production" {
  ami                    = data.aws_ami.ubuntu.id
  instance_type          = var.production_instance_type
  key_name               = aws_key_pair.admin.key_name
  vpc_security_group_ids = [aws_security_group.host["production"].id]
  iam_instance_profile   = one(aws_iam_instance_profile.backup[*].name) # null unless the bucket is on
  user_data              = local.user_data.production

  # Termination protection: `terraform destroy` and the console both refuse until it is
  # switched off on purpose.
  disable_api_termination = true
  monitoring              = false

  credit_specification {
    cpu_credits = var.production_cpu_credits
  }

  metadata_options {
    http_endpoint               = local.metadata_options.http_endpoint
    http_tokens                 = local.metadata_options.http_tokens
    http_put_response_hop_limit = local.metadata_options.http_put_response_hop_limit
    instance_metadata_tags      = local.metadata_options.instance_metadata_tags
  }

  root_block_device {
    volume_type = "gp3"
    volume_size = var.production_root_volume_gb
    encrypted   = true
    # The database lives on this volume: keep it if the instance is ever terminated.
    delete_on_termination = false
    tags = merge(
      {
        Name        = "${var.name_prefix}-production-root"
        Environment = "production"
      },
      local.prod_snapshot_tag,
    )
  }

  tags = {
    Name        = "${var.name_prefix}-production"
    Environment = "production"
  }

  lifecycle {
    prevent_destroy = true
    # A newer Ubuntu AMI or an edited cloud-init must never replace (or stop/start) the
    # live host: cloud-init only runs on first boot anyway. Patch the running host instead.
    ignore_changes = [ami, user_data]
  }
}

resource "aws_eip" "production" {
  domain   = "vpc"
  instance = aws_instance.production.id

  tags = {
    Name        = "${var.name_prefix}-production"
    Environment = "production"
  }

  lifecycle {
    # Losing this address means changing the api A record and waiting for DNS.
    prevent_destroy = true
  }
}

# ---------------------------------------------------------------------------
# Staging host
# ---------------------------------------------------------------------------

resource "aws_instance" "staging" {
  ami                    = data.aws_ami.ubuntu.id
  instance_type          = var.staging_instance_type
  key_name               = aws_key_pair.admin.key_name
  vpc_security_group_ids = [aws_security_group.host["staging"].id]
  user_data              = local.user_data.staging
  monitoring             = false

  credit_specification {
    cpu_credits = var.staging_cpu_credits
  }

  metadata_options {
    http_endpoint               = local.metadata_options.http_endpoint
    http_tokens                 = local.metadata_options.http_tokens
    http_put_response_hop_limit = local.metadata_options.http_put_response_hop_limit
    instance_metadata_tags      = local.metadata_options.instance_metadata_tags
  }

  root_block_device {
    volume_type           = "gp3"
    volume_size           = var.staging_root_volume_gb
    encrypted             = true
    delete_on_termination = true
    tags = {
      Name        = "${var.name_prefix}-staging-root"
      Environment = "staging"
    }
  }

  tags = {
    Name        = "${var.name_prefix}-staging"
    Environment = "staging"
  }

  lifecycle {
    ignore_changes = [ami, user_data]
  }
}

resource "aws_eip" "staging" {
  domain   = "vpc"
  instance = aws_instance.staging.id

  tags = {
    Name        = "${var.name_prefix}-staging"
    Environment = "staging"
  }
}
