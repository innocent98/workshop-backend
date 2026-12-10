# Backups, in two layers beside the app's own nightly pg_dump (scripts/backup_cron.sh,
# installed by the production deploy at 02:00, 30 days kept on the host disk):
#
#   1. Always: AWS DLM takes a daily EBS snapshot of the production root volume and keeps
#      var.ebs_snapshot_retain_count of them. Crash-consistent (Postgres recovers from it
#      like from a power cut), and it survives the instance and the volume being lost.
#   2. Optional (var.enable_offsite_backup_bucket): a private, versioned S3 bucket that
#      backup_cron.sh uploads each dump to (CLOUD_PROVIDER=s3), through an instance role
#      that can put/get/list under backups/ but never delete; Object Lock (governance)
#      keeps every version for backup_retention_days even if the host overwrites it.

# ---------------------------------------------------------------------------
# 1. Daily EBS snapshots (DLM)
# ---------------------------------------------------------------------------

data "aws_iam_policy_document" "dlm_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["dlm.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "dlm" {
  name               = "${var.name_prefix}-dlm-snapshots"
  description        = "Lets AWS Data Lifecycle Manager snapshot the Workchop production root volume"
  assume_role_policy = data.aws_iam_policy_document.dlm_assume.json
}

resource "aws_iam_role_policy_attachment" "dlm" {
  role       = aws_iam_role.dlm.name
  policy_arn = "arn:${data.aws_partition.current.partition}:iam::aws:policy/service-role/AWSDataLifecycleManagerServiceRole"
}

resource "aws_dlm_lifecycle_policy" "production_root" {
  description        = "${var.name_prefix} production root volume, daily, keep ${var.ebs_snapshot_retain_count}"
  execution_role_arn = aws_iam_role.dlm.arn
  state              = "ENABLED"

  policy_details {
    resource_types = ["VOLUME"]
    target_tags    = local.prod_snapshot_tag

    schedule {
      name = "daily"

      create_rule {
        interval      = 24
        interval_unit = "HOURS"
        times         = [var.ebs_snapshot_time_utc]
      }

      retain_rule {
        count = var.ebs_snapshot_retain_count
      }

      copy_tags = true

      tags_to_add = {
        SnapshotCreator = "dlm"
      }
    }
  }

  depends_on = [aws_iam_role_policy_attachment.dlm]
}

# ---------------------------------------------------------------------------
# 2. Optional offsite bucket for pg_dump uploads
# ---------------------------------------------------------------------------

locals {
  backup_bucket_name = coalesce(
    var.backup_bucket_name,
    "${var.name_prefix}-db-backups-${data.aws_caller_identity.current.account_id}",
  )
  # backup_cron.sh writes s3://<bucket>/backups/YYYY/MM/workchop_backup_*.sql.gz
  backup_prefix = "backups/"
}

resource "aws_s3_bucket" "backups" {
  count = var.enable_offsite_backup_bucket ? 1 : 0

  bucket = local.backup_bucket_name
  # Object Lock (below) makes every dump version undeletable for backup_retention_days.
  object_lock_enabled = true

  tags = {
    Name        = local.backup_bucket_name
    Environment = "production"
  }

  lifecycle {
    prevent_destroy = true
  }
}

resource "aws_s3_bucket_public_access_block" "backups" {
  count = var.enable_offsite_backup_bucket ? 1 : 0

  bucket                  = aws_s3_bucket.backups[0].id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_ownership_controls" "backups" {
  count = var.enable_offsite_backup_bucket ? 1 : 0

  bucket = aws_s3_bucket.backups[0].id
  rule {
    object_ownership = "BucketOwnerEnforced"
  }
}

resource "aws_s3_bucket_versioning" "backups" {
  count = var.enable_offsite_backup_bucket ? 1 : 0

  bucket = aws_s3_bucket.backups[0].id
  versioning_configuration {
    status = "Enabled"
  }
}

# GOVERNANCE-mode default retention: no version can be deleted or have its lock shortened
# for backup_retention_days without s3:BypassGovernanceRetention, which the host's role does
# not have. A compromised host that overwrites a dump only adds a new version; the old one
# stays until its lock expires. Your own admin role can still bypass it (COMPLIANCE mode
# would bind even the account root; not chosen, so a mistake stays fixable).
resource "aws_s3_bucket_object_lock_configuration" "backups" {
  count = var.enable_offsite_backup_bucket ? 1 : 0

  bucket = aws_s3_bucket.backups[0].id

  rule {
    default_retention {
      mode = "GOVERNANCE"
      days = var.backup_retention_days
    }
  }

  depends_on = [aws_s3_bucket_versioning.backups]
}

resource "aws_s3_bucket_server_side_encryption_configuration" "backups" {
  count = var.enable_offsite_backup_bucket ? 1 : 0

  bucket = aws_s3_bucket.backups[0].id
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

resource "aws_s3_bucket_lifecycle_configuration" "backups" {
  count = var.enable_offsite_backup_bucket ? 1 : 0

  bucket = aws_s3_bucket.backups[0].id

  rule {
    id     = "expire-old-dumps"
    status = "Enabled"

    filter {
      prefix = local.backup_prefix
    }

    expiration {
      days = var.backup_retention_days
    }

    noncurrent_version_expiration {
      noncurrent_days = 30
    }

    abort_incomplete_multipart_upload {
      days_after_initiation = 7
    }
  }

  depends_on = [aws_s3_bucket_versioning.backups]
}

data "aws_iam_policy_document" "backups_bucket" {
  count = var.enable_offsite_backup_bucket ? 1 : 0

  statement {
    sid     = "DenyInsecureTransport"
    effect  = "Deny"
    actions = ["s3:*"]
    resources = [
      aws_s3_bucket.backups[0].arn,
      "${aws_s3_bucket.backups[0].arn}/*",
    ]
    principals {
      type        = "*"
      identifiers = ["*"]
    }
    condition {
      test     = "Bool"
      variable = "aws:SecureTransport"
      values   = ["false"]
    }
  }
}

resource "aws_s3_bucket_policy" "backups" {
  count = var.enable_offsite_backup_bucket ? 1 : 0

  bucket = aws_s3_bucket.backups[0].id
  policy = data.aws_iam_policy_document.backups_bucket[0].json

  depends_on = [aws_s3_bucket_public_access_block.backups]
}

# Instance role for the production host: only the backups/ prefix of that bucket.
# No s3:DeleteObject and no s3:BypassGovernanceRetention: with Object Lock, a compromised
# host can neither delete a dump nor make an overwrite stick past the retention window.

data "aws_iam_policy_document" "ec2_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["ec2.amazonaws.com"]
    }
  }
}

data "aws_iam_policy_document" "backup_writer" {
  count = var.enable_offsite_backup_bucket ? 1 : 0

  statement {
    sid       = "WriteAndReadDumps"
    actions   = ["s3:PutObject", "s3:GetObject"]
    resources = ["${aws_s3_bucket.backups[0].arn}/${local.backup_prefix}*"]
  }

  statement {
    sid       = "ListDumps"
    actions   = ["s3:ListBucket"]
    resources = [aws_s3_bucket.backups[0].arn]
    condition {
      test     = "StringLike"
      variable = "s3:prefix"
      values   = [local.backup_prefix, "${local.backup_prefix}*"]
    }
  }
}

resource "aws_iam_role" "backup" {
  count = var.enable_offsite_backup_bucket ? 1 : 0

  name               = "${var.name_prefix}-production-backup-writer"
  description        = "Workchop production host: upload pg_dump files to the backups bucket"
  assume_role_policy = data.aws_iam_policy_document.ec2_assume.json
}

resource "aws_iam_role_policy" "backup" {
  count = var.enable_offsite_backup_bucket ? 1 : 0

  name   = "backups-bucket-prefix"
  role   = aws_iam_role.backup[0].id
  policy = data.aws_iam_policy_document.backup_writer[0].json
}

resource "aws_iam_instance_profile" "backup" {
  count = var.enable_offsite_backup_bucket ? 1 : 0

  name = "${var.name_prefix}-production-backup-writer"
  role = aws_iam_role.backup[0].name
}
