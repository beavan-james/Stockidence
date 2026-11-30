#!/usr/bin/env bash
# One-time setup of the S3 bucket and the write-only IAM user for the nightly
# warehouse backup (BACKUPS.md, AWS setup). Run it yourself, with your own
# AWS CLI login (a profile that can manage S3 and IAM), from the repo root:
#
#   scripts/aws/setup_backup_bucket.sh <bucket-name> [region]
#
# The region defaults to us-east-1, next to the box in Oracle's Ashburn
# region. Safe to re-run: every step sets the same configuration again. It
# creates no access key: it ends by printing the command that does, so the
# secret only ever appears in your terminal.
set -euo pipefail

BUCKET="${1:?usage: $0 <bucket-name> [region]}"
REGION="${2:-us-east-1}"
USER_NAME="stockidence-backup"
HERE="$(cd "$(dirname "$0")" && pwd)"

if [[ ! "$BUCKET" =~ ^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$ ]]; then
  echo "not a valid S3 bucket name: $BUCKET" >&2
  exit 2
fi

# The policy files name the bucket as __BUCKET__.
render() { sed "s/__BUCKET__/${BUCKET}/g" "$HERE/$1"; }

echo "AWS account $(aws sts get-caller-identity --query Account --output text), region $REGION"

if aws s3api head-bucket --bucket "$BUCKET" 2>/dev/null; then
  echo "bucket $BUCKET already exists: updating its settings"
elif [ "$REGION" = "us-east-1" ]; then
  aws s3api create-bucket --bucket "$BUCKET" --region "$REGION" >/dev/null
else
  aws s3api create-bucket --bucket "$BUCKET" --region "$REGION" \
    --create-bucket-configuration "LocationConstraint=$REGION" >/dev/null
fi

aws s3api put-public-access-block --bucket "$BUCKET" --public-access-block-configuration \
  BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true
aws s3api put-bucket-ownership-controls --bucket "$BUCKET" \
  --ownership-controls 'Rules=[{ObjectOwnership=BucketOwnerEnforced}]'
aws s3api put-bucket-encryption --bucket "$BUCKET" --server-side-encryption-configuration \
  '{"Rules":[{"ApplyServerSideEncryptionByDefault":{"SSEAlgorithm":"AES256"},"BucketKeyEnabled":true}]}'
# Versioning: an overwrite by a compromised box keeps the old version.
aws s3api put-bucket-versioning --bucket "$BUCKET" --versioning-configuration Status=Enabled
aws s3api put-bucket-lifecycle-configuration --bucket "$BUCKET" \
  --lifecycle-configuration "file://$HERE/lifecycle.json"
aws s3api put-bucket-policy --bucket "$BUCKET" --policy "$(render bucket-policy.json)"
echo "bucket $BUCKET: private, encrypted, versioned, lifecycle rules set, TLS only"

aws iam get-user --user-name "$USER_NAME" >/dev/null 2>&1 \
  || aws iam create-user --user-name "$USER_NAME" >/dev/null
aws iam put-user-policy --user-name "$USER_NAME" --policy-name stockidence-backup-s3 \
  --policy-document "$(render backup-user-policy.json)"
echo "user $USER_NAME: read and write under warehouse/, no delete"

cat <<EOF

Next, create the box's key. AWS shows the secret once; it belongs in
~/Stockidence/.env on the box and nowhere else:

  aws iam create-access-key --user-name $USER_NAME

Then add these to that .env:

  STOCKIDENCE_BACKUP_BUCKET=$BUCKET
  AWS_ACCESS_KEY_ID=<AccessKeyId>
  AWS_SECRET_ACCESS_KEY=<SecretAccessKey>
  AWS_DEFAULT_REGION=$REGION
EOF
