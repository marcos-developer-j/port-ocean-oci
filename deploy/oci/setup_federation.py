#!/usr/bin/env python3
"""One-time, idempotent OCI setup for GKE -> OCI workload identity federation.

Creates (or reuses) in an OCI IAM Identity Domain:
  1. a *service user* the GKE workload will impersonate (no password, no API keys)
  2. a group containing it
  3. a read-only IAM policy for that group (least privilege, no object/secret contents)
  4. a confidential OAuth application used to call the token-exchange endpoint
  5. an Identity Propagation Trust: "JWTs issued by <GKE cluster issuer> whose
     sub == system:serviceaccount:<ns>:<sa> may be exchanged for a UPST of the service user"

Run it with an administrator's OCI CLI profile (~/.oci/config):

    python setup_federation.py \
        --domain-url https://idcs-xxxx.identity.oraclecloud.com \
        --gke-issuer https://container.googleapis.com/v1/projects/P/locations/L/clusters/C \
        --namespace port-ocean --service-account ocean-oracle-oci-sa

Add --dry-run first to print what would be created.
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.request

import oci
from oci.identity_domains import IdentityDomainsClient
from oci.identity_domains import models as idm

USER_SCHEMA = "urn:ietf:params:scim:schemas:core:2.0:User"
GROUP_SCHEMA = "urn:ietf:params:scim:schemas:core:2.0:Group"
APP_SCHEMA = "urn:ietf:params:scim:schemas:oracle:idcs:App"
TRUST_SCHEMA = "urn:ietf:params:scim:schemas:oracle:idcs:IdentityPropagationTrust"

# Read-only, metadata-level access for every kind the integration exports.
# Deliberately NOT "read all-resources": that would include object contents
# ("read objects") and vault secret contents ("read secret-bundles").
POLICY_RESOURCES = [
    ("inspect", "all-resources"),
    ("read", "instance-family"),
    ("read", "cluster-family"),
    ("read", "compute-container-family"),
    ("read", "repos"),
    ("read", "functions-family"),
    ("read", "virtual-network-family"),
    ("read", "load-balancers"),
    ("read", "network-load-balancers"),
    ("read", "buckets"),
    ("read", "volume-family"),
    ("read", "autonomous-database-family"),
    ("read", "database-family"),
    ("read", "mysql-family"),
]


def log(msg: str) -> None:
    print(msg, file=sys.stderr)


def discover_jwks_uri(issuer: str) -> str:
    url = issuer.rstrip("/") + "/.well-known/openid-configuration"
    with urllib.request.urlopen(url, timeout=15) as resp:  # noqa: S310 - https issuer URL
        doc = json.load(resp)
    if doc.get("issuer") != issuer.rstrip("/"):
        raise SystemExit(f"Issuer mismatch: discovery says {doc.get('issuer')!r}, expected {issuer!r}")
    return doc["jwks_uri"]


def first(response) -> object | None:  # noqa: ANN001
    resources = response.data.resources or []
    return resources[0] if resources else None


def ensure_user(client: IdentityDomainsClient, username: str, dry: bool) -> str:
    existing = first(client.list_users(filter=f'userName eq "{username}"'))
    if existing:
        log(f"= service user {username} exists ({existing.id})")
        return existing.id
    log(f"+ creating service user {username}")
    if dry:
        return "<user-id>"
    user = idm.User(
        schemas=[USER_SCHEMA],
        user_name=username,
        display_name="Port Ocean OCI integration (federated)",
        description="Impersonated by the Port Ocean OCI integration running on GKE. No credentials.",
        name=idm.UserName(family_name="Port Ocean", given_name="OCI Integration"),
        urn_ietf_params_scim_schemas_oracle_idcs_extension_user_user=idm.ExtensionUserUser(service_user=True),
    )
    return client.create_user(user=user).data.id


def ensure_group(client: IdentityDomainsClient, name: str, user_id: str, dry: bool) -> str:
    existing = first(client.list_groups(filter=f'displayName eq "{name}"', attributes="members"))
    if existing is None:
        log(f"+ creating group {name} with the service user")
        if dry:
            return "<group-id>"
        group = idm.Group(
            schemas=[GROUP_SCHEMA],
            display_name=name,
            members=[idm.GroupMembers(value=user_id, type="User")],
        )
        return client.create_group(group=group).data.id
    members = {m.value for m in (existing.members or [])}
    if user_id not in members:
        log(f"~ adding service user to existing group {name}")
        if not dry:
            client.patch_group(
                existing.id,
                patch_op=idm.PatchOp(
                    schemas=["urn:ietf:params:scim:api:messages:2.0:PatchOp"],
                    operations=[idm.Operations(op="add", path="members", value=[{"value": user_id, "type": "User"}])],
                ),
            )
    else:
        log(f"= group {name} exists and contains the service user")
    return existing.id


def ensure_app(client: IdentityDomainsClient, name: str, dry: bool) -> tuple[str, str | None]:
    existing = first(client.list_apps(filter=f'displayName eq "{name}"'))
    if existing:
        log(f"= confidential app {name} exists (client id {existing.name}); secret is not re-displayed")
        return existing.name, None
    log(f"+ creating confidential app {name}")
    if dry:
        return "<client-id>", "<client-secret>"
    app = idm.App(
        schemas=[APP_SCHEMA],
        display_name=name,
        description="Token exchange client for the Port Ocean OCI integration (GKE workload identity).",
        based_on_template=idm.AppBasedOnTemplate(value="CustomWebAppTemplateId"),
        is_o_auth_client=True,
        client_type="confidential",
        allowed_grants=["client_credentials"],
        active=True,
    )
    created = client.create_app(app=app).data
    return created.name, created.client_secret


def ensure_trust(
    client: IdentityDomainsClient,
    name: str,
    issuer: str,
    jwks_uri: str,
    client_id: str,
    subject: str,
    user_id: str,
    dry: bool,
) -> None:
    existing = first(client.list_identity_propagation_trusts(filter=f'name eq "{name}"'))
    if existing:
        log(f"= identity propagation trust {name} exists ({existing.id}); verify its values match:")
        log(f"    issuer={issuer} rule='sub eq {subject}'")
        return
    log(f"+ creating identity propagation trust {name}")
    trust = idm.IdentityPropagationTrust(
        schemas=[TRUST_SCHEMA],
        name=name,
        description="GKE ServiceAccount token -> OCI UPST for the Port Ocean OCI integration",
        type="JWT",
        issuer=issuer.rstrip("/"),
        public_key_endpoint=jwks_uri,
        active=True,
        subject_type="User",
        allow_impersonation=True,
        oauth_clients=[client_id],
        impersonation_service_users=[
            idm.IdentityPropagationTrustImpersonationServiceUsers(rule=f"sub eq {subject}", value=user_id)
        ],
    )
    if dry:
        log(json.dumps(oci.util.to_dict(trust), indent=2))
        return
    client.create_identity_propagation_trust(identity_propagation_trust=trust)


def ensure_policy(
    identity: oci.identity.IdentityClient, tenancy: str, name: str, domain_name: str, group: str, dry: bool
) -> None:
    principal = f"group '{domain_name}'/'{group}'"
    statements = [f"Allow {principal} to {verb} {res} in tenancy" for verb, res in POLICY_RESOURCES]
    existing = [
        p for p in oci.pagination.list_call_get_all_results(identity.list_policies, tenancy).data if p.name == name
    ]
    if existing:
        policy = existing[0]
        if sorted(policy.statements) == sorted(statements):
            log(f"= policy {name} is up to date")
            return
        log(f"~ updating policy {name}")
        if not dry:
            identity.update_policy(policy.id, oci.identity.models.UpdatePolicyDetails(statements=statements))
        return
    log(f"+ creating policy {name}:\n    " + "\n    ".join(statements))
    if not dry:
        identity.create_policy(
            oci.identity.models.CreatePolicyDetails(
                compartment_id=tenancy,
                name=name,
                description="Read-only access for the Port Ocean OCI integration",
                statements=statements,
            )
        )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--domain-url", required=True, help="https://idcs-xxxx.identity.oraclecloud.com")
    parser.add_argument("--domain-name", default="Default", help="Identity domain display name (for policies)")
    parser.add_argument("--gke-issuer", required=True, help="GKE cluster OIDC issuer URL")
    parser.add_argument("--namespace", default="port-ocean")
    parser.add_argument("--service-account", default="ocean-oracle-oci-sa")
    parser.add_argument("--prefix", default="port-ocean-oci")
    parser.add_argument("--config-file", default=oci.config.DEFAULT_LOCATION)
    parser.add_argument("--profile", default=oci.config.DEFAULT_PROFILE)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    config = oci.config.from_file(args.config_file, args.profile)
    tenancy = config["tenancy"]
    domains = IdentityDomainsClient(config, args.domain_url.rstrip("/"))
    identity = oci.identity.IdentityClient(config)

    jwks_uri = discover_jwks_uri(args.gke_issuer)
    subject = f"system:serviceaccount:{args.namespace}:{args.service_account}"
    log(f"GKE issuer : {args.gke_issuer}\nJWKS       : {jwks_uri}\nSubject    : {subject}\n")

    user_id = ensure_user(domains, f"{args.prefix}-reader", args.dry_run)
    group = f"{args.prefix}-readers"
    ensure_group(domains, group, user_id, args.dry_run)
    ensure_policy(identity, tenancy, f"{args.prefix}-read-only", args.domain_name, group, args.dry_run)
    client_id, client_secret = ensure_app(domains, f"{args.prefix}-token-exchange", args.dry_run)
    ensure_trust(
        domains, f"{args.prefix}-gke-trust", args.gke_issuer, jwks_uri, client_id, subject, user_id, args.dry_run
    )

    print(json.dumps(
        {
            "tenancyOcid": tenancy,
            "homeRegion": "<your home region, e.g. us-ashburn-1>",
            "domainUrl": args.domain_url.rstrip("/"),
            "clientId": client_id,
            "clientSecret": client_secret or "<unchanged: stored when the app was first created>",
        },
        indent=2,
    ))
    log("\nStore clientSecret in the Kubernetes Secret (see deploy/helm/README). It is printed only on creation.")


if __name__ == "__main__":
    main()
