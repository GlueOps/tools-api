import configparser
import json
import os
import subprocess
from datetime import datetime, timedelta, timezone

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
    assert f'iam_role_to_assume   = "arn:aws:iam::{accounts[NAME]}:role/glueops-captain-role"' in output
    assert f'iam_role_external_id = "{external_id}"' in output


FAKE_AWS = """#!/bin/sh
echo "$AWS_PROFILE $*" >> "$HOME/calls"
[ -e "$HOME/.aws/cli/cache" ] && exit 0  # saved credentials outlive the login
case "$*" in
  "sts get-caller-identity") [ "$LOGGED_IN" = yes ] ;;
  "sts get-caller-identity --profile captain") [ "$ROLE" = yes ] ;;
  "eks "*) [ "$CLUSTER" = yes ] ;;
  "sso login "*) [ "$FAKE_LOGIN" = yes ] ;;
  *) false ;;
esac
exit $?
"""


@pytest.fixture
def paste(managed_policies, accounts, tmp_path):
    """Pastes the output into a shell, in a repo that already has a .env."""
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin/aws").write_text(FAKE_AWS)
    (tmp_path / "bin/aws").chmod(0o755)
    (tmp_path / ".env").write_text("export AWS_ACCESS_KEY_ID=old\nexport LEFTOVER=old\n")
    output = aws.set_up_captain_account_access(NAME)

    def run(command="", stdin=subprocess.DEVNULL, **env):
        script = f'{output}{command}\necho "[$AWS_PROFILE][$AWS_ACCESS_KEY_ID][$KUBECONFIG]"\n'
        return subprocess.run(
            ["bash", "-euc", script.replace("$AWS_ACCESS_KEY_ID", "${AWS_ACCESS_KEY_ID:-}")],
            cwd=tmp_path, stdin=stdin, capture_output=True, text=True, check=True,
            env={"HOME": str(tmp_path), "PATH": f"{tmp_path}/bin:/usr/bin:/bin", "AWS_ACCESS_KEY_ID": "old", **env},
        ).stdout

    return run


def test_pasting_replaces_env_and_writes_both_profiles(paste, accounts, tmp_path):
    first = paste()
    written = (tmp_path / ".env").read_text()
    assert "LEFTOVER" not in written and "ACCESS_KEY_ID=old" not in written
    assert f"[hub][][{tmp_path}/.kube/glueops/{NAME}-{accounts[NAME]}]" in first

    config = configparser.ConfigParser()
    config.read(tmp_path / ".aws/glueops" / f"{NAME}-{accounts[NAME]}")
    assert {name: dict(config[name]) for name in config.sections()} == {
        "profile hub": {
            "sso_start_url": "https://example.awsapps.com/start",
            "sso_region": "eu-west-1",
            "sso_account_id": accounts["hub"],
            "sso_role_name": "CaptainAccess",
            "region": "us-west-2",
        },
        "profile captain": {
            "source_profile": "hub",
            "role_arn": f"arn:aws:iam::{accounts[NAME]}:role/glueops-captain-role",
            "external_id": aws._external_id(accounts[NAME]),
            "region": "us-west-2",
        },
    }
    assert paste("source .env") == first.replace("[hub]", first.partition("[hub]")[0] + "[hub]")
    assert (tmp_path / ".env").read_text() == written


def test_env_reports_what_is_ready_and_never_waits_for_a_login(paste, accounts, tmp_path):
    assert "Not logged in." in paste()
    (tmp_path / ".aws/cli/cache").mkdir(parents=True)
    ended = paste()
    assert "Not logged in." in ended and "Ready" not in ended
    assert "Run the account setup again." in paste(LOGGED_IN="yes")
    assert f"Ready: AWS for {NAME} ({accounts[NAME]}). No captain-cluster is ready in us-west-2" in paste(LOGGED_IN="yes", ROLE="yes")
    assert f"Ready: AWS and kubectl for {NAME} ({accounts[NAME]})." in paste(LOGGED_IN="yes", ROLE="yes", CLUSTER="yes")
    calls = (tmp_path / "calls").read_text()
    assert "sso login" not in calls
    assert "hub eks update-kubeconfig --name captain-cluster --profile captain" in calls


def test_env_shows_how_long_the_login_lasts(paste, tmp_path):
    def token(url, **left):
        expires = datetime.now(timezone.utc) + timedelta(**left)
        return json.dumps({"startUrl": url, "accessToken": "x", "expiresAt": expires.strftime("%Y-%m-%dT%H:%M:%SZ")})

    assert "Login lasts" not in paste(LOGGED_IN="yes")
    cache = tmp_path / ".aws/sso/cache"
    cache.mkdir(parents=True)
    # The AWS CLI names the file after the start URL. The same portal can have another login under another name.
    (cache / "another-login.json").write_text(token("https://example.awsapps.com/start", hours=7))
    (cache / "e8be5486177c5b5392bd9aa76563515b29358e6e.json").write_text(token("https://example.awsapps.com/start", hours=5, minutes=30, seconds=30))
    assert "Login lasts another 5h 30m." in paste(LOGGED_IN="yes")
    assert "Login lasts" not in paste()


def test_env_asks_for_a_login_only_when_needed(paste, tmp_path):
    controller, terminal = os.openpty()
    paste(stdin=terminal, LOGGED_IN="yes")
    assert "sso login" not in (tmp_path / "calls").read_text()
    paste(stdin=terminal, FAKE_LOGIN="yes")
    assert "hub sso login --use-device-code" in (tmp_path / "calls").read_text()
    assert "Not logged in" not in paste(stdin=terminal, LOGGED_IN="yes", ROLE="yes")
    os.close(terminal)
    os.close(controller)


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


CUSTOMER = {
    "name": "acmecorp",
    "role_arn": "arn:aws:iam::111122223333:role/glueops-captain-role",
    "external_id": "7c1e4f0a-52b3-4d19-9f0e-3a6b8c2d1e47",
    "hub_account_id": "444455556666",
    "sso_start_url": "https://example.awsapps.com/start",
    "sso_region": "eu-west-1",
}


def test_customer_env(tmp_path):
    response = TestClient(app).post("/v1/customer-aws-env", json={**CUSTOMER, "region": "eu-central-1"})
    assert response.status_code == 200
    assert "# AWS access for acmecorp (111122223333)." in response.text
    assert "is ready in eu-central-1" in response.text
    assert "the customer has run setup-role.sh" in response.text
    assert f'iam_role_external_id = "{CUSTOMER["external_id"]}"' in response.text

    subprocess.run(["bash", "-euc", response.text], cwd=tmp_path, stdin=subprocess.DEVNULL, check=True, env={"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"})
    config = configparser.ConfigParser()
    config.read(tmp_path / ".aws/glueops/acmecorp-111122223333")
    assert dict(config["profile hub"]) == {
        "sso_start_url": CUSTOMER["sso_start_url"],
        "sso_region": "eu-west-1",
        "sso_account_id": "444455556666",
        "sso_role_name": "CaptainAccess",
        "region": "eu-central-1",
    }
    assert dict(config["profile captain"]) == {
        "source_profile": "hub",
        "role_arn": CUSTOMER["role_arn"],
        "external_id": CUSTOMER["external_id"],
        "region": "eu-central-1",
    }


def test_customer_env_region_defaults_to_us_west_2():
    assert "region = us-west-2" in TestClient(app).post("/v1/customer-aws-env", json=CUSTOMER).text


@pytest.mark.parametrize("field", [*CUSTOMER, "region"])
@pytest.mark.parametrize("value", ["", "$(id)", "a;id", "a b", "a'b", "a\nENV\nid"])
def test_customer_env_rejects_values_that_could_run_commands(field, value):
    good = {**CUSTOMER, "region": "us-west-2"}[field]
    for bad in {value, good + value} - {good}:
        response = TestClient(app).post("/v1/customer-aws-env", json={**CUSTOMER, field: bad})
        assert response.status_code == 422, (field, bad)


def test_accounts_with_the_same_name_do_not_share_settings():
    def exports(account_id):
        role_arn = CUSTOMER["role_arn"].replace("111122223333", account_id)
        text = TestClient(app).post("/v1/customer-aws-env", json={**CUSTOMER, "role_arn": role_arn}).text
        return {line for line in text.splitlines() if line.startswith("export ")} - {"export AWS_PROFILE=hub"}

    staging, production = exports("111122223333"), exports("999988887777")
    assert len(staging) == len(production) == 2 and not staging & production


def test_customer_env_rejects_a_name_too_long_for_a_file():
    assert TestClient(app).post("/v1/customer-aws-env", json={**CUSTOMER, "name": "a" * 65}).status_code == 422
