import hashlib
import json
import os
import re
import uuid

import boto3
import glueops.setup_logging
from botocore.exceptions import ClientError
from fastapi import HTTPException

logger = glueops.setup_logging.configure(level=os.getenv("LOG_LEVEL", "INFO"))

ROLE_NAME = "glueops-captain-role"
ADMIN_POLICY_ARN = "arn:aws:iam::aws:policy/AdministratorAccess"
HUB_PERMISSION_SET = "CaptainAccess"
# Changing this changes every dev account's external ID, which breaks the clusters configured with it.
EXTERNAL_ID_NAMESPACE = uuid.UUID("6f18b939-d767-4114-a070-bc30dbbbdd8b")


def _required_env(name, pattern):
    value = os.getenv(name, "")
    if not re.fullmatch(pattern, value):
        raise HTTPException(status_code=500, detail=f"tools-api is misconfigured: {name} is missing or invalid.")
    return value


def _external_id(account_id):
    """Derived from the account ID, so it survives a nuke and cluster configs never need changing."""
    return str(uuid.uuid5(EXTERNAL_ID_NAMESPACE, account_id))


def _find_account_id(session, account_name, hub_account_id):
    pages = session.client("organizations").get_paginator("list_accounts").paginate()
    accounts = [account for page in pages for account in page["Accounts"] if account["State"] == "ACTIVE"]
    if hub_account_id not in {account["Id"] for account in accounts}:
        raise HTTPException(status_code=500, detail="tools-api is misconfigured: AWS_HUB_ACCOUNT_ID is not in this AWS organization.")

    matches = [account["Id"] for account in accounts if account["Name"] == account_name]
    if not matches:
        raise HTTPException(status_code=404, detail=f"No active AWS account is named {account_name}.")
    if len(matches) > 1:
        raise HTTPException(status_code=409, detail=f"More than one active AWS account is named {account_name}: {', '.join(matches)}.")
    return matches[0]


def _sub_account_iam_client(session, account_id):
    credentials = session.client("sts").assume_role(
        RoleArn=f"arn:aws:iam::{account_id}:role/OrganizationAccountAccessRole",
        RoleSessionName="tools-api",
    )["Credentials"]
    return session.client(
        "iam",
        aws_access_key_id=credentials["AccessKeyId"],
        aws_secret_access_key=credentials["SecretAccessKey"],
        aws_session_token=credentials["SessionToken"],
    )


def _ensure_role(iam, hub_account_id, external_id):
    """Create the role, or reset its trust in place. Never recreate it: EKS cluster admin is tied to it."""
    trust_policy = json.dumps({
        "Version": "2012-10-17",
        "Statement": [{
            "Sid": "GlueOpsAccess",
            "Effect": "Allow",
            "Principal": {"AWS": f"arn:aws:iam::{hub_account_id}:root"},
            "Action": "sts:AssumeRole",
            "Condition": {"StringEquals": {"sts:ExternalId": external_id}},
        }],
    })
    try:
        iam.create_role(RoleName=ROLE_NAME, AssumeRolePolicyDocument=trust_policy)
    except iam.exceptions.EntityAlreadyExistsException:
        iam.update_assume_role_policy(RoleName=ROLE_NAME, PolicyDocument=trust_policy)
    iam.attach_role_policy(RoleName=ROLE_NAME, PolicyArn=ADMIN_POLICY_ARN)


def _env_block(name, role_arn, external_id, hub_account_id, sso_start_url, sso_region, region, fix):
    """A block to paste that replaces the .env in a cluster repository. Callers must validate every value: it goes into a shell."""
    account_id = role_arn.split(":")[4]
    # Where the AWS CLI keeps the login of a profile that has its own sso_start_url.
    token_file = hashlib.sha1(sso_start_url.encode()).hexdigest() + ".json"
    # OpenTofu uses the hub profile, because the EKS module assumes the role itself. kubectl and the AWS CLI use captain.
    return f"""\
cat >| .env <<'ENV'
# AWS access for {name} ({account_id}). No secrets in here.
# Pasting a new one replaces this whole file, so keep other settings elsewhere.
#
# In the module block of the cluster (needs EKS module v0.57.0 or newer):
#   iam_role_to_assume   = "{role_arn}"
#   iam_role_external_id = "{external_id}"

unset AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY AWS_SESSION_TOKEN AWS_REGION AWS_DEFAULT_REGION
export AWS_CONFIG_FILE=~/.aws/glueops/{name}-{account_id}
export KUBECONFIG=~/.kube/glueops/{name}-{account_id}
export AWS_PROFILE=hub

mkdir -p ~/.aws/glueops ~/.kube/glueops
cat >| "$AWS_CONFIG_FILE" <<'EOF'
# For logging in, and OpenTofu.
[profile hub]
sso_start_url = {sso_start_url}
sso_region = {sso_region}
sso_account_id = {hub_account_id}
sso_role_name = {HUB_PERMISSION_SET}
region = {region}

# For kubectl, and the AWS CLI with --profile captain.
[profile captain]
source_profile = hub
role_arn = {role_arn}
external_id = {external_id}
region = {region}
EOF

# The AWS CLI keeps using saved credentials for hours after a login ends, but OpenTofu does not. Clear them, so the checks
# below are right for both. The CLI gets new ones by itself.
rm -rf ~/.aws/cli/cache || true
# Log in, only if needed, and only when someone is there to approve it.
# Only ever approve a code that is showing in your own terminal.
if ! aws sts get-caller-identity > /dev/null 2>&1 && [ -t 0 ]; then
  aws sso login --use-device-code
fi
if ! aws sts get-caller-identity > /dev/null 2>&1; then
  echo "Not logged in. Run: aws sso login --use-device-code"
  echo "If you just did, check the hub account ID, and that you have {HUB_PERMISSION_SET} in it."
else
  # Needs jq. Without it, the time is left out.
  jq -r '.expiresAt | fromdate - now | "Login lasts another \\(. / 3600 | floor)h \\(. % 3600 / 60 | floor)m."' \\
    ~/.aws/sso/cache/{token_file} 2> /dev/null || true
  # Set up kubectl, once the cluster exists.
  if aws eks update-kubeconfig --name captain-cluster --profile captain > /dev/null 2>&1; then
    echo "Ready: AWS and kubectl for {name} ({account_id})."
  elif aws sts get-caller-identity --profile captain > /dev/null 2>&1; then
    echo "Ready: AWS for {name} ({account_id}). No captain-cluster is ready in {region}, so kubectl is not set up."
  else
    echo "Logged in, but the role in {name} ({account_id}) is not usable. {fix}"
  fi
fi
ENV
source .env
"""


def set_up_captain_account_access(account_name):
    hub_account_id = _required_env("AWS_HUB_ACCOUNT_ID", r"\d{12}")
    sso_start_url = _required_env("AWS_HUB_SSO_START_URL", r"https://[\w./#-]+")
    sso_region = _required_env("AWS_HUB_SSO_REGION", r"[a-z0-9-]+")
    session = boto3.Session(
        aws_access_key_id=os.getenv("AWS_GLUEOPS_ROCKS_ORG_ACCESS_KEY"),
        aws_secret_access_key=os.getenv("AWS_GLUEOPS_ROCKS_ORG_SECRET_KEY"),
    )

    try:
        account_id = _find_account_id(session, account_name, hub_account_id)
        external_id = _external_id(account_id)
        _ensure_role(_sub_account_iam_client(session, account_id), hub_account_id, external_id)
    except ClientError as error:
        logger.error(f"AWS access setup failed for {account_name}: {error}")
        raise HTTPException(
            status_code=502,
            detail=f"AWS refused {error.operation_name}: {error.response['Error']['Code']}. It is safe to run this again.",
        ) from error
    logger.info(f"AWS access set up for {account_name} ({account_id})")

    return _env_block(
        account_name,
        f"arn:aws:iam::{account_id}:role/{ROLE_NAME}",
        external_id,
        hub_account_id,
        sso_start_url,
        sso_region,
        region="us-west-2",
        fix="Run the account setup again.",
    )


def customer_env(request):
    return _env_block(
        request.name,
        request.role_arn,
        request.external_id,
        request.hub_account_id,
        request.sso_start_url,
        request.sso_region,
        request.region,
        fix="Check the values in this file, and that the customer has run setup-role.sh.",
    )
