from fastapi import FastAPI, Security, HTTPException, Depends, status, requests, Request
from fastapi.responses import JSONResponse, PlainTextResponse, HTMLResponse
from fastapi.security import APIKeyHeader
from fastapi.openapi.docs import get_swagger_ui_html, get_swagger_ui_oauth2_redirect_html
from typing import Optional, Dict, List
from pydantic import BaseModel, Field
from contextlib import asynccontextmanager
import os, glueops.setup_logging, traceback, base64, yaml, tempfile, json
from schemas.schemas import Message, AwsCredentialsRequest, CustomerAwsEnvRequest, StorageBucketsRequest, AwsNukeAccountRequest, CaptainDomainNukeDataAndBackupsRequest, K3dLbNodesRequest, K3dLbNodesDeleteRequest, ResetGitHubOrganizationRequest, IncidentioAlertsManifestRequest, CaptainManifestsRequest, KubeApiserverManifestRequest, KubeRbacManifestRequest, GitHubWorkflowRunStatusRequest, VersionResponse
from util import storage, aws_setup_test_account_credentials, github, k3d_lb, incidentio, captain_manifests, kube_apiserver, kube_rbac
from fastapi.responses import RedirectResponse


# Configure logging
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO")
logger = glueops.setup_logging.configure(level=LOG_LEVEL)

# Build metadata, injected as build args by the container image workflow. Read once here so
# the docs page and the /version endpoint cannot drift apart.
VERSION = os.getenv("VERSION", "UNKNOWN")
COMMIT_SHA = os.getenv("COMMIT_SHA", "UNKNOWN")
SHORT_SHA = os.getenv("SHORT_SHA", "UNKNOWN")
BUILD_TIMESTAMP = os.getenv("BUILD_TIMESTAMP", "UNKNOWN")
GIT_REF = os.getenv("GIT_REF", "UNKNOWN")


def _build_line():
    """One-line build identity for the top of the docs page.

    Outside a built image (e.g. `fastapi dev`) these are all UNKNOWN, so the commit is
    rendered as plain text rather than a link that would 404 on GitHub.
    """
    commit = (
        f"[`{SHORT_SHA}`](https://github.com/GlueOps/tools-api/commit/{COMMIT_SHA})"
        if COMMIT_SHA != "UNKNOWN"
        else f"`{SHORT_SHA}`"
    )
    return f"**`{VERSION}`** · commit {commit} · ref `{GIT_REF}` · built {BUILD_TIMESTAMP}\n"


API_DESCRIPTION = _build_line() + """
Internal APIs for GlueOps platform engineers: stand up dev/test infrastructure,
generate cluster manifests, and tear it all down when you are done.

### Conventions

* Most endpoints are keyed on a **`captain_domain`** (e.g. `nonprod.foobar.onglueops.rocks`).
  The first label (`nonprod`) is typically the tenant namespace.
* Manifest endpoints return **plain-text YAML** that you commit to a deployment-configurations
  repository — they do not apply anything to a cluster.
* Every example value in this page is a real, working example. Click **Try it out** on any
  endpoint to fire the request straight from here.

### ⚠️ Destructive endpoints

Operations marked **(destructive)** delete real infrastructure, repositories, or backups.
Double-check the `captain_domain` / account name before running them.

### Other views

[ReDoc](/redoc) · [OpenAPI spec](/openapi.json) ·
the [`tools` CLI](https://github.com/GlueOps/tools-api) wraps every endpoint below for headless machines.
"""

app = FastAPI(
    title="Tools API",
    description=API_DESCRIPTION,
    version=VERSION,
    # Swagger UI is served by the custom /docs route below so the CSS can be injected.
    docs_url=None,
    swagger_ui_parameters={
        # Hide the bottom "Schemas" dump; models are shown inline per endpoint.
        "defaultModelsExpandDepth": -1,
        # "list" shows every operation on load, each one collapsed. "none" would hide them
        # behind a collapsed section header, which is the whole thing we are avoiding.
        "docExpansion": "list",
        "tryItOutEnabled": True,
        "displayRequestDuration": True,
        "persistAuthorization": True,
        "syntaxHighlight.theme": "obsidian",
    },
)

# Every operation's documented responses are FastAPI boilerplate: an identical 422
# HTTPValidationError, and a 200 whose schema is a bare string or an empty object. Hiding
# the block keeps the useful half of each operation (parameters, examples) on screen. The
# live "Server response" from Try it out lives in the same wrapper, so it is left visible.
SWAGGER_UI_CSS = """
<style>
  .swagger-ui .responses-wrapper > .opblock-section-header { display: none; }
  .swagger-ui table.responses-table:not(.live-responses-table) { display: none; }

  /* Request bodies here are 3-6 lines of JSON, against a stock 280px minimum sized for
     far larger payloads, so most of the box is empty. Matched on .body-param__text so the
     curl box rendered after Execute keeps its own (deliberately smaller) height. */
  .swagger-ui textarea.body-param__text { min-height: 140px; }
  /* 50px of chrome for a one-line "Parameters" / "Request body" label, twice per operation. */
  .swagger-ui .opblock .opblock-section-header { min-height: 36px; }
  .swagger-ui .highlight-code > .microlight { min-height: auto; }

  /* Operations are ungrouped, so the single "default" section heading labels nothing. */
  .swagger-ui .opblock-tag { display: none; }
</style>
"""


@app.get("/", include_in_schema=False)
async def root():
    return RedirectResponse(url="/docs")


# Replacing FastAPI's built-in docs route means re-doing what it did for us: prefixing
# root_path so the page still finds the spec behind a path-prefix proxy, answering HEAD
# alongside GET, and registering the oauth2-redirect route (setup() only does that when
# docs_url is set, which it no longer is).
@app.api_route("/docs", methods=["GET", "HEAD"], include_in_schema=False)
async def swagger_ui(request: Request):
    root_path = request.scope.get("root_path", "").rstrip("/")
    html = get_swagger_ui_html(
        openapi_url=root_path + app.openapi_url,
        title=f"{app.title} - Swagger UI",
        oauth2_redirect_url=root_path + app.swagger_ui_oauth2_redirect_url,
        # FastAPI only applies these to its own built-in docs route, which we replaced.
        swagger_ui_parameters=app.swagger_ui_parameters,
    )
    return HTMLResponse(html.body.decode().replace("</head>", SWAGGER_UI_CSS + "</head>"))


@app.api_route(app.swagger_ui_oauth2_redirect_url, methods=["GET", "HEAD"], include_in_schema=False)
async def swagger_ui_redirect():
    return get_swagger_ui_oauth2_redirect_html()

@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    # Extract the full stack trace
    stack_trace = traceback.format_exc()

    logger.error(f"Exception: {str(exc)} STACK_TRACE: {stack_trace}")
    
    # Return the full stack trace in the response
    return JSONResponse(
        status_code=500,
        content={
            "detail": "An internal server error occurred.",
            "error": str(exc),
            "traceback": stack_trace,  # Include the full stack trace
        },
    )


@app.post("/v1/storage-buckets", response_class=PlainTextResponse, summary="Recreate monitoring storage buckets (destructive)")
async def hello(request: StorageBucketsRequest):
    """
        Create/re-create the storage buckets used by V2 of our monitoring stack (the Otel based one).

        Note: this can be a DESTRUCTIVE operation.
        For the provided captain_domain, this will retire the existing storage buckets and then create new/empty ones for loki, tempo, and thanos.
        Retired buckets lose their credentials immediately. Empty ones are DELETED right away; the others get a lifecycle rule that
        expires their data after 1 day, and are deleted the next time this is called once they are empty.
    """
    return storage.create_all_buckets(request.captain_domain)


@app.post("/v1/setup-aws-account-credentials", response_class=PlainTextResponse, summary="Set up access to an AWS sub-account")
def create_credentials_for_aws_captain_account(request: AwsCredentialsRequest):
    """
    If you are testing in AWS/EKS you will need an AWS account to test with. This sets up admin access to the sub account you specify, through SSO and the GlueOps dev hub account.
    Paste the result into a terminal in the cluster's repository. It replaces the .env file there and loads it. From then on, `source .env` logs you in and sets up OpenTofu and the AWS CLI. For kubectl on EKS, the file has the command to run. The file also has the values for the cluster's module block.
    There are no access keys in it. It is safe to run again, and the values stay the same after a nuke.
    """
    return aws_setup_test_account_credentials.set_up_captain_account_access(request.aws_sub_account_name)


@app.post("/v1/customer-aws-env", response_class=PlainTextResponse, summary="Create the .env file for a customer's AWS account")
def create_customer_aws_env(request: CustomerAwsEnvRequest):
    """
    Turns the values printed by setup-role.sh (GlueOps/aws-customer-access) into the same .env file that dev accounts get. It does not contact AWS or store anything.
    Paste the result into a terminal in the customer's private repository. It replaces the .env file there and loads it. From then on, `source .env` logs you in and sets up OpenTofu and the AWS CLI. For kubectl on EKS, the file has the command to run.
    """
    return aws_setup_test_account_credentials.customer_env(request)


@app.delete("/v1/nuke-aws-captain-account", summary="Nuke an AWS sub-account (destructive)")
async def nuke_aws_captain_account(request: AwsNukeAccountRequest):
    """
     Run this after you are done testing within AWS. This will clean up orphaned resources.

     Submit the AWS account name you want to nuke (e.g. glueops-captain-foobar).

     Note: you may have to run this 2x.
    """
    return github.nuke_aws_account_workflow(request.aws_sub_account_name)

@app.delete("/v1/nuke-captain-domain-data", summary="Delete all backups/data for a captain domain (destructive)")
async def nuke_captain_domain_data(request: CaptainDomainNukeDataAndBackupsRequest):
    """
     Deletes all backups/data for a provided captain_domain. Running this before a cluster creation
     helps ensure a clean environment.

     Submit the captain_domain/tenant you want to nuke (e.g. nonprod.foobar.onglueops.rocks). This will delete all backups and data for the provided captain_domain.
     
     This will remove things like the vault and cert-manager backups.

     Note: this may not delete things like Loki/Thanos/Tempo data as that may be managed outside of AWS.
    """
    return github.nuke_captain_domain_data_and_backups(request.captain_domain)


@app.delete("/v1/reset-github-organization", summary="Reset a tenant GitHub organization (destructive)")
async def reset_github_organization(request: ResetGitHubOrganizationRequest):
    """
     Resets the GitHub Organization to make it easier to get a new dev cluster running for Dev.

     Submit the dev captain_domain you want to nuke (e.g. nonprod.foobar.onglueops.rocks). This will reset the GitHub organization so that you can easily get up and running with a new dev cluster.
     
     This will reset your deployment-configurations repository, it'll bring over a working regcred, and application repos with working github actions so that you can quickly work on the GlueOps stack.

     WARNING: By default delete_all_existing_repos = True. Please set it to False or make a manual backup if you are concerned about any data loss within your tenant org (e.g. github.com/development-tenant-*)

    """
    return github.reset_tenant_github_organization(request.captain_domain, request.delete_all_existing_repos, request.custom_domain, request.enable_custom_domain)

@app.post("/v1/github/workflow-run-status", summary="Get the status of a GitHub Actions workflow run")
async def get_workflow_run_status(request: GitHubWorkflowRunStatusRequest):
    """
     Provide a GitHub Actions run URL (e.g. https://github.com/owner/repo/actions/runs/12345678) and get the current status of that workflow run.
     Works for any repo the configured GITHUB_TOKEN has read access to.
    """
    return github.get_workflow_run_status(request.run_url)

@app.post("/v1/k3d-lb-nodes", response_class=PlainTextResponse, summary="Recreate k3d-lb nodes on Proxmox (destructive)")
async def create_k3d_lb_nodes(request: K3dLbNodesRequest):
    """
        Creates Chisel nodes on Proxmox (via Waggle placement) for dev/k3d clusters. This allows us to
        mimic a Cloud Controller for Loadbalancers (e.g. NLBs with EKS).

        If you are testing within k3ds you will need chisel to provide you with load balancers.
        For a provided captain_domain this will delete any existing k3d-lb nodes and provision new ones.
        Placement is decided by Waggle (pool per captain_domain); the VMs are then created on the assigned
        Proxmox hypervisors and their IPs are read back through the QEMU guest agent.
        Note: this will generally result in new IPs being provisioned.
    """
    logger.info(f"Received POST request to create k3d-lb nodes for captain_domain: {request.captain_domain}")
    result = await k3d_lb.create_nodes(request)
    logger.info(f"Successfully completed k3d-lb node creation for captain_domain: {request.captain_domain}")
    return result


@app.delete("/v1/k3d-lb-nodes", summary="Delete k3d-lb nodes on Proxmox (destructive)")
async def delete_k3d_lb_nodes(request: K3dLbNodesDeleteRequest):
    """
        Deletes your k3d-lb nodes. Please run this when you are done with development to free up capacity.

        When you are done testing with k3ds this will delete your k3d-lb nodes (Proxmox VMs + Waggle pool) and free up capacity.
    """
    logger.info(f"Received DELETE request to delete k3d-lb nodes for captain_domain: {request.captain_domain}")
    await k3d_lb.delete_nodes(request.captain_domain)
    logger.info(f"Successfully completed k3d-lb node deletion for captain_domain: {request.captain_domain}")
    return JSONResponse(status_code=200, content={"message": "Successfully deleted k3d-lb nodes."})


@app.post("/v1/incidentio", response_class=PlainTextResponse, summary="Generate incident.io alerts manifest")
async def create_incidentioalerts_manifest(request: IncidentioAlertsManifestRequest):
    """
        Create an incident.io/alertmanager configuration. Do this for any clusters you want alerts on.
    """
    return incidentio.create_incidentioalerts_manifest(request)

@app.post("/v1/kube-apiserver", response_class=PlainTextResponse, summary="Generate kube-apiserver exposure manifest")
async def create_kube_apiserver_manifest(request: KubeApiserverManifestRequest):
    """
        Expose the cluster kube-apiserver via Traefik (TLS passthrough + IP allowlist).

        Generate the Namespace + Traefik MiddlewareTCP + IngressRouteTCP manifest that
        exposes the cluster's Kubernetes API server at kube-api.<captain_domain>,
        restricted to the provided IP allowlist, with TLS passthrough.

        Cluster prerequisite: the IngressRouteTCP references the kubernetes Service in the
        default namespace from glueops-core-kube-api, so the platform Traefik must have
        providers.kubernetesCRD.allowCrossNamespace=true or the route is silently dropped.
    """
    return kube_apiserver.create_kube_apiserver_manifest(request)

@app.post("/v1/kube-rbac", response_class=PlainTextResponse, summary="Generate developer-debug RBAC manifest")
async def create_kube_rbac_manifest(request: KubeRbacManifestRequest):
    """
        Developer-debug RBAC (reader/reader-plus/debugger/operator) for a tenant's namespace.

        Generate the ClusterRoles + namespace-scoped RoleBindings that let a tenant's developers
        debug their workloads (Lens/k9s) in their <environment> namespace via the kube-apiserver
        exposed by /v1/kube-apiserver. The namespace is the first label of captain_domain and the
        RoleBinding subjects are oidc:<tenant_github_organization_name>:<captain_domain>-kubectl-<role>.
        Also includes the hardcoded glueops-super-admins -> cluster-admin ClusterRoleBinding.
    """
    return kube_rbac.create_kube_rbac_manifest(request)

@app.post("/v1/captain-manifests", response_class=PlainTextResponse, summary="Generate captain manifests")
async def create_captain_manifests(request: CaptainManifestsRequest):
    """
        Generate YAML manifests for captain deployments based on the provided configuration.
    """
    return captain_manifests.generate_manifests(
        request.captain_domain,
        request.tenant_github_organization_name,
        request.tenant_deployment_configurations_repository_name
    )

@app.get("/health", include_in_schema=False)
async def health():
    """health check

    Returns:
        dict: health status
    """
    return {"status": "healthy"}


# Not in the schema: the build metadata is shown at the top of the docs page instead.
# The route stays because the CLI self-updater polls it on every command
# (cli/internal/updater/updater.go).
@app.get("/version", response_model=VersionResponse, include_in_schema=False)
async def version():
    return VersionResponse(
        version=VERSION,
        commit_sha=COMMIT_SHA,
        short_sha=SHORT_SHA,
        build_timestamp=BUILD_TIMESTAMP,
        git_ref=GIT_REF,
    )
