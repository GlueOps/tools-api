# AGENTS.md

This file provides guidance to AI coding assistants when working with code in this repository.

## Project Overview

tools-api is a FastAPI service providing internal REST APIs for GlueOps platform engineers. It manages AWS accounts, cloud storage (RustFS), Proxmox infrastructure (Chisel load balancer nodes), GitHub organization setup, Kubernetes/ArgoCD manifest generation, and alerting integrations (incident.io).

A companion Go CLI (`cli/`) allows engineers to interact with the API from headless Linux machines. See [`cli/.ai/AGENTS.md`](../cli/.ai/AGENTS.md) for CLI-specific guidance.

## Development Setup

```bash
# Enter development shell (launches pipenv shell via devbox)
devbox run dev

# Install dependencies
pipenv install

# Run dev server (hot reload)
fastapi dev

# Run production server
fastapi run
```

Required environment variables: `AWS_GLUEOPS_ROCKS_ORG_ACCESS_KEY`, `AWS_GLUEOPS_ROCKS_ORG_SECRET_KEY`, `AWS_HUB_ACCOUNT_ID`, `AWS_HUB_SSO_START_URL`, `AWS_HUB_SSO_REGION`, `GITHUB_TOKEN`, `RUSTFS_ENDPOINT`, `RUSTFS_ACCESS_KEY_ID`, `RUSTFS_SECRET_KEY` (RustFS admin credentials — `storage.py` creates one IAM user per bucket and hands those scoped keys out in the generated config, never the admin keys; on re-create, previous buckets for the captain domain are deleted only if empty, otherwise they get a 1-day expiration lifecycle rule and are deleted by a later call; optional: `RUSTFS_REGION`, default `us-east-1`; `RUSTFS_USE_SSL`, default `true`).

## Build

```bash
docker build -t tools-api .
```

The Dockerfile uses `python:3.14-slim` as base, installs dependencies via pipenv (`--system`), and accepts build args: `VERSION`, `COMMIT_SHA`, `SHORT_SHA`, `BUILD_TIMESTAMP`, `GIT_REF`. Devbox is used for local development only (Python 3.13 via nixpkgs), not in container builds.

Unit tests run in Docker, and in CI before the image is pushed:

```bash
docker build --target test .
```

## Architecture

- **`app/main.py`** — FastAPI app entry point. Defines all API routes, global exception handler, and the health/version endpoints. Both `/health` and `/version` are served but kept out of the OpenAPI schema (`include_in_schema=False`) — `/version` must stay because the CLI self-updater polls it on every command (`cli/internal/updater/updater.go`); its build metadata is shown at the top of the docs page instead. Routes redirect `/` to `/docs`, which is served by a custom route so Swagger UI CSS can be injected.
- **`app/schemas/schemas.py`** — Pydantic request/response models for all endpoints (including `VersionResponse` for the unpublished `/version` route). Examples and descriptions defined here are the single source of truth — the CLI reads them from the embedded OpenAPI spec at compile time.
- **`app/util/`** — Business logic modules, one per domain: `storage.py` (RustFS, via the `minio` client), `github.py`, `aws_setup_test_account_credentials.py`, `chisel.py`, `k3d_lb.py`, `captain_manifests.py`, `incidentio.py`. The alerting module (`incidentio.py`) is the template for this pattern: a single `create_<x>alerts_manifest(request)` function returning an ArgoCD Application YAML as a plain f-string template. New alerting integrations should follow the same shape.
- **`app/templates/captain_manifests/`** — Jinja2 templates (`.yaml.j2`) for generating Kubernetes manifests (Namespace, AppProject, ApplicationSet).
- **`cli/`** — Go CLI binary. See [`cli/.ai/AGENTS.md`](../cli/.ai/AGENTS.md).

All routes are defined directly in `main.py` (no router separation). Each route delegates to a corresponding util module.

GitHub workflow endpoints (`github.py`) dispatch workflows via the GitHub API and poll for the resulting run ID. They return JSON with `status_code`, `all_jobs_url`, `run_id`, and `run_url`. A separate `/v1/github/workflow-run-status` endpoint accepts any GitHub Actions run URL and returns its current status. All GitHub API calls use a centralized `_get_headers()` with the `X-GitHub-Api-Version` header.

The `/v1/k3d-lb-nodes` endpoints (`k3d_lb.py`) provision Chisel exit nodes on Proxmox. Flow: Waggle (placement oracle) is consulted first — a pool named `k3d-lb-<captain_domain>` is created against a pre-existing datacenter and slot, which yields placements (one hypervisor per VM). The VMs are then created via the Proxmox REST API: cached debian-13 qcow2 import, cloud-init NoCloud ISO (docker + chisel server), guest-agent-based IP discovery, and each Proxmox `vmid` is backfilled onto its Waggle placement. The API clients (`ProxmoxClient`, `WaggleClient`) live in the shared `glueops-helpers` library (v0.7.0+); `k3d_lb.py` constructs them from env vars and keeps only the orchestration, tag constants, and pool naming. VMs are tagged `tools-api;glueops-k3d-lb;<captain_domain>` in Proxmox (captain_domain is lowercased at the entry points because Proxmox lowercases tags); deletion is driven by those tags (all three required) plus removal of the Waggle pool, and also sweeps orphaned cloud-init ISOs. The create endpoint reuses `chisel.py` for credentials/suffixes/manifest generation; delete is tag/pool-driven. Requires Proxmox VE 8.4+ (qcow2 via the `import` content type of download-url). See README for the `WAGGLE_*` / `PROXMOX_*` env vars.

The `/v1/setup-aws-account-credentials` endpoint (`aws_setup_test_account_credentials.py`) gives engineers access to a dev sub-account without IAM users or keys. It uses the management account's `OrganizationAccountAccessRole` to create `glueops-captain-role`, which trusts only the dev hub account with an external ID, and returns a block to paste that replaces the .env file in the cluster repository. Sourcing that file logs in and sets up two profiles: `hub` for OpenTofu and `captain` for the AWS CLI and kubectl on EKS. It leaves kubectl alone, because GlueKube clusters set it up with `gluekube-ssh`. Only `glueops-captain-*` accounts are accepted; they are assumed to be freshly nuked, so any other trust on the role is replaced. The external ID is derived from the account ID, so it stays the same after a nuke. Customer accounts use random IDs and `setup-role.sh` from GlueOps/aws-customer-access instead; `/v1/customer-aws-env` turns the values it prints into the same `.env`, without contacting AWS. Both build the file with `_env_block`, which puts its arguments into shell text, so validate them first.

## Key Dependencies

- **`glueops-helpers`** — Internal library (installed from GitHub) providing `setup_logging`, `ProxmoxClient`, `WaggleClient`, and shared utilities.
- **`minio`** — S3-compatible storage client (used to talk to RustFS).
- **`boto3`** — AWS SDK (account credential management via STS/Organizations).
- **`httpx`** — Async HTTP client (also used by the glueops-helpers Proxmox/Waggle clients).

## CI/CD

- **`.github/workflows/container_image.yaml`** — Builds and pushes Docker images to GHCR on any push.
- CLI release automation was removed: the old `cli_release.yaml` workflow (release per push, tagged with `github.ref_name`) is disabled repo-wide and its stray `main` tag deleted. CLI binaries are currently built manually via `cli/Makefile` (`make build-all`); releases contain no CLI assets.
