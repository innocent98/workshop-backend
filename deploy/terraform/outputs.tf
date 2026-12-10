output "elastic_ips" {
  description = "Public IPv4 of each host. Use these for the DNS A records and the VPS_HOST secrets."
  value = {
    production = aws_eip.production.public_ip
    staging    = aws_eip.staging.public_ip
  }
}

output "instance_ids" {
  description = "EC2 instance IDs."
  value = {
    production = aws_instance.production.id
    staging    = aws_instance.staging.id
  }
}

output "ami_id" {
  description = "Ubuntu 24.04 AMI the hosts were launched from (later AMIs are ignored on purpose)."
  value       = data.aws_ami.ubuntu.id
}

output "namecheap_a_records" {
  description = "Namecheap -> Domain List -> Manage -> Advanced DNS -> Add New Record. One A record per host."
  value = {
    for env, ip in {
      production = aws_eip.production.public_ip
      staging    = aws_eip.staging.public_ip
    } :
    env => {
      type  = "A Record"
      host  = local.hosts[env].dns_label
      value = ip
      ttl   = "5 min"
      fqdn  = local.hosts[env].fqdn
    }
  }
}

output "ssh_commands" {
  description = "Admin (ubuntu, sudo, your key) and deploy (GitHub Actions' user, per-environment key) logins."
  value = {
    production_admin  = "ssh -i ~/.ssh/<your admin key> ubuntu@${aws_eip.production.public_ip}"
    production_deploy = "ssh -i ~/.ssh/workchop_deploy_prod deploy@${aws_eip.production.public_ip}"
    staging_admin     = "ssh -i ~/.ssh/<your admin key> ubuntu@${aws_eip.staging.public_ip}"
    staging_deploy    = "ssh -i ~/.ssh/workchop_deploy_staging deploy@${aws_eip.staging.public_ip}"
  }
}

output "github_environment_values" {
  description = "Non-secret values for the GitHub Environment secrets (VPS_SSH_KEY and ENV_ENCRYPTION_KEY come from your machine)."
  value = {
    production = {
      VPS_HOST     = aws_eip.production.public_ip
      VPS_USERNAME = "deploy"
      DEPLOY_PATH  = local.hosts.production.deploy_path
      APP_URL      = "https://${local.hosts.production.fqdn}"
    }
    staging = {
      VPS_HOST     = aws_eip.staging.public_ip
      VPS_USERNAME = "deploy"
      DEPLOY_PATH  = local.hosts.staging.deploy_path
      APP_URL      = "https://${local.hosts.staging.fqdn}"
    }
  }
}

output "backup_bucket_name" {
  description = "Offsite pg_dump bucket (null unless enable_offsite_backup_bucket = true). Put it in AWS_S3_BUCKET in .env.production."
  value       = one(aws_s3_bucket.backups[*].bucket)
}

output "user_data_bytes" {
  description = "Rendered cloud-init size per host (EC2 limit: 16384 bytes)."
  value       = { for env, ud in local.user_data : env => length(ud) }
}
