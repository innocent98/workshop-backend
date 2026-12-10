terraform {
  # 1.6+ for the syntax used here. The optional S3 backend with `use_lockfile`
  # (backend.tf.example) needs 1.10+.
  required_version = ">= 1.6"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0"
    }
  }
}

provider "aws" {
  region = var.aws_region
  # null = the standard AWS credential chain (AWS_PROFILE, env vars, SSO cache).
  profile = var.aws_profile

  default_tags {
    tags = merge(
      {
        Project   = var.name_prefix
        ManagedBy = "terraform"
        Repo      = "workshop-backend/deploy/terraform"
      },
      var.tags,
    )
  }
}
