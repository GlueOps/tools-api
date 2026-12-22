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
HUB_PROFILE = "glueops-dev-hub"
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

    role_arn = f"arn:aws:iam::{account_id}:role/{ROLE_NAME}"
    # No quotes in the comments: zsh runs pasted "#" lines by default, so an apostrophe swallows the rest.
    return f"""\
# {account_name} ({account_id}) is ready.

# 1. In the module block of the cluster (needs EKS module v0.57.0 or newer):
#      iam_role_to_assume   = "{role_arn}"
#      iam_role_external_id = "{external_id}"

# 2. Set up the AWS profiles. Safe to run again.
aws configure set sso_start_url {sso_start_url} --profile {HUB_PROFILE}
aws configure set sso_region {sso_region} --profile {HUB_PROFILE}
aws configure set sso_account_id {hub_account_id} --profile {HUB_PROFILE}
aws configure set sso_role_name {HUB_PERMISSION_SET} --profile {HUB_PROFILE}
aws configure set source_profile {HUB_PROFILE} --profile {account_name}
aws configure set role_arn {role_arn} --profile {account_name}
aws configure set external_id {external_id} --profile {account_name}
aws configure set region us-west-2 --profile {account_name}

# 3. Log in. Old keys override the profiles, so clear them, and remove them from any .env file.
unset AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY AWS_SESSION_TOKEN
aws sso login --profile {HUB_PROFILE} --use-device-code

# 4. OpenTofu always uses the hub profile:
export AWS_PROFILE={HUB_PROFILE}

# 5. kubectl, once the cluster exists:
aws eks update-kubeconfig --region us-west-2 --name captain-cluster --profile {account_name}
"""
