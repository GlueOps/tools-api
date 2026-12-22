import json

import boto3
import pytest
from botocore.exceptions import ClientError
from fastapi import HTTPException
from fastapi.testclient import TestClient
from moto import mock_aws
from pydantic import ValidationError

from main import app
from schemas.schemas import AwsCredentialsRequest
from util import aws_setup_test_account_credentials as aws

NAME = "glueops-captain-foobar"


@pytest.fixture
def accounts(monkeypatch):
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.setenv("AWS_GLUEOPS_ROCKS_ORG_ACCESS_KEY", "test")
    monkeypatch.setenv("AWS_GLUEOPS_ROCKS_ORG_SECRET_KEY", "test")
    monkeypatch.setenv("AWS_HUB_SSO_START_URL", "https://example.awsapps.com/start")
    monkeypatch.setenv("AWS_HUB_SSO_REGION", "eu-west-1")
    with mock_aws():
        org = boto3.client("organizations")
        org.create_organization(FeatureSet="ALL")

        def create(name):
            status = org.create_account(AccountName=name, Email=f"{name}@example.com")["CreateAccountStatus"]
            return status["AccountId"]

        ids = {"hub": create("hub"), NAME: create(NAME)}
        monkeypatch.setenv("AWS_HUB_ACCOUNT_ID", ids["hub"])
        ids["create"] = create
        ids["org"] = org
        yield ids


@pytest.fixture
def managed_policies(monkeypatch):
    """moto needs these to attach AdministratorAccess. Loading them is slow, so only some tests ask for it."""
    monkeypatch.setenv("MOTO_IAM_LOAD_MANAGED_POLICIES", "true")


def iam_in(account_id):
    return aws._sub_account_iam_client(boto3.Session(), account_id)


def test_creates_role_that_trusts_only_the_hub(managed_policies, accounts):
    output = aws.set_up_captain_account_access(NAME)
    iam = iam_in(accounts[NAME])

    external_id = aws._external_id(accounts[NAME])
    trust = iam.get_role(RoleName=aws.ROLE_NAME)["Role"]["AssumeRolePolicyDocument"]
    assert trust["Statement"] == [{
        "Sid": "GlueOpsAccess",
        "Effect": "Allow",
        "Principal": {"AWS": f"arn:aws:iam::{accounts['hub']}:root"},
        "Action": "sts:AssumeRole",
        "Condition": {"StringEquals": {"sts:ExternalId": external_id}},
    }]
    attached = iam.list_attached_role_policies(RoleName=aws.ROLE_NAME)["AttachedPolicies"]
    assert [policy["PolicyArn"] for policy in attached] == [aws.ADMIN_POLICY_ARN]
    assert iam.list_users()["Users"] == []
    role_arn = f"arn:aws:iam::{accounts[NAME]}:role/glueops-captain-role"
    assert f'iam_role_to_assume   = "{role_arn}"' in output
    assert f'iam_role_external_id = "{external_id}"' in output
    assert [line for line in output.splitlines() if line and not line.startswith("#")] == [
        "aws configure set sso_start_url https://example.awsapps.com/start --profile glueops-dev-hub",
        "aws configure set sso_region eu-west-1 --profile glueops-dev-hub",
        f"aws configure set sso_account_id {accounts['hub']} --profile glueops-dev-hub",
        "aws configure set sso_role_name CaptainAccess --profile glueops-dev-hub",
        f"aws configure set source_profile glueops-dev-hub --profile {NAME}",
        f"aws configure set role_arn {role_arn} --profile {NAME}",
        f"aws configure set external_id {external_id} --profile {NAME}",
        f"aws configure set region us-west-2 --profile {NAME}",
        "unset AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY AWS_SESSION_TOKEN",
        "aws sso login --profile glueops-dev-hub --use-device-code",
        "export AWS_PROFILE=glueops-dev-hub",
        f"aws eks update-kubeconfig --region us-west-2 --name captain-cluster --profile {NAME}",
    ]
    assert "'" not in output, "an apostrophe breaks pasting into zsh"


def test_rerun_keeps_the_role_and_returns_the_same_output(managed_policies, accounts):
    first = aws.set_up_captain_account_access(NAME)
    role_id = iam_in(accounts[NAME]).get_role(RoleName=aws.ROLE_NAME)["Role"]["RoleId"]
    assert aws.set_up_captain_account_access(NAME) == first
    assert iam_in(accounts[NAME]).get_role(RoleName=aws.ROLE_NAME)["Role"]["RoleId"] == role_id


def test_rerun_repairs_trust_and_admin(managed_policies, accounts):
    aws.set_up_captain_account_access(NAME)
    iam = iam_in(accounts[NAME])
    good_trust = iam.get_role(RoleName=aws.ROLE_NAME)["Role"]["AssumeRolePolicyDocument"]
    iam.detach_role_policy(RoleName=aws.ROLE_NAME, PolicyArn=aws.ADMIN_POLICY_ARN)
    iam.update_assume_role_policy(RoleName=aws.ROLE_NAME, PolicyDocument=json.dumps({
        "Version": "2012-10-17",
        "Statement": [{"Effect": "Allow", "Principal": {"AWS": f"arn:aws:iam::{accounts[NAME]}:root"}, "Action": "sts:AssumeRole"}],
    }))

    aws.set_up_captain_account_access(NAME)
    assert iam.get_role(RoleName=aws.ROLE_NAME)["Role"]["AssumeRolePolicyDocument"] == good_trust
    assert len(iam.list_attached_role_policies(RoleName=aws.ROLE_NAME)["AttachedPolicies"]) == 1


def test_endpoint(managed_policies, accounts):
    client = TestClient(app)
    path = "/v1/setup-aws-account-credentials"
    response = client.post(path, json={"aws_sub_account_name": NAME})
    assert response.status_code == 200 and response.text == aws.set_up_captain_account_access(NAME)
    assert client.post(path, json={"aws_sub_account_name": "shared-dns"}).status_code == 422


def test_external_id_is_stable_and_differs_per_account():
    # Pinned: a change here breaks every dev cluster's configuration.
    assert aws._external_id("111122223333") == "e2595a3b-8530-5e73-9667-ba8a9eb13433"
    assert aws._external_id("111122223333") != aws._external_id("444455556666")


def test_finds_account_on_a_later_page(accounts):
    for number in range(100):  # moto returns up to 100 accounts per page
        accounts["create"](f"glueops-captain-{number}")
    last = accounts["create"]("glueops-captain-last")
    assert aws._find_account_id(boto3.Session(), "glueops-captain-last", accounts["hub"]) == last


def test_unknown_duplicate_and_closed_accounts(accounts):
    with pytest.raises(HTTPException) as error:
        aws.set_up_captain_account_access("glueops-captain-missing")
    assert error.value.status_code == 404

    accounts["create"](NAME)
    with pytest.raises(HTTPException) as error:
        aws.set_up_captain_account_access(NAME)
    assert error.value.status_code == 409

    closed = accounts["create"]("glueops-captain-closed")
    accounts["org"].close_account(AccountId=closed)
    with pytest.raises(HTTPException) as error:
        aws.set_up_captain_account_access("glueops-captain-closed")
    assert error.value.status_code == 404


@pytest.mark.parametrize("name,value", [
    ("AWS_HUB_ACCOUNT_ID", ""),
    ("AWS_HUB_ACCOUNT_ID", "123"),
    ("AWS_HUB_ACCOUNT_ID", "999999999999"),
    ("AWS_HUB_SSO_START_URL", "https://example.com/$(id)"),
    ("AWS_HUB_SSO_REGION", ""),
])
def test_bad_configuration_changes_nothing(accounts, monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    with pytest.raises(HTTPException) as error:
        aws.set_up_captain_account_access(NAME)
    assert error.value.status_code == 500 and name in error.value.detail
    assert aws.ROLE_NAME not in [role["RoleName"] for role in iam_in(accounts[NAME]).list_roles()["Roles"]]


def test_aws_error_is_reported_without_a_traceback(accounts, monkeypatch):
    def denied(*args):
        raise ClientError({"Error": {"Code": "AccessDenied", "Message": "no"}}, "AssumeRole")

    monkeypatch.setattr(aws, "_sub_account_iam_client", denied)
    with pytest.raises(HTTPException) as error:
        aws.set_up_captain_account_access(NAME)
    assert error.value.status_code == 502 and "AssumeRole: AccessDenied" in error.value.detail


@pytest.mark.parametrize("name", ["shared-dns", "foobar.example.com", "glueops-captain-", "glueops-captain-a;id", "x-glueops-captain-a", "glueops-captain-a\n"])
def test_request_rejects_other_accounts(name):
    with pytest.raises(ValidationError):
        AwsCredentialsRequest(aws_sub_account_name=name)
