"""Builds the OCI request signer for the configured authentication method.

Workload identity federation (the default, designed for GKE):

    GKE pod ──(projected Kubernetes ServiceAccount token, audience=<your aud>)──►
    OCI IAM Identity Domain  /oauth2/v1/token  (RFC 8693 token exchange)
        validates the JWT against the Identity Propagation Trust
        (issuer = GKE cluster OIDC issuer, keys = cluster JWKS),
        maps it to an OCI *service user* (impersonation rule on ``sub``)
    ◄── UPST (60 min, bound to an ephemeral RSA key generated in-process)

``oci.auth.signers.TokenExchangeSigner`` performs the exchange, keeps the
ephemeral key pair in memory and refreshes the UPST before it expires. The
JWT is re-read from disk on every exchange because the kubelet rotates the
projected token file.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

import oci
from loguru import logger

from oci_integration.settings import AuthMethod, ConfigurationError, OCISettings


def _jwt_from_file(path: str) -> Callable[[], str]:
    token_path = Path(path)

    def read_jwt() -> str:
        try:
            token = token_path.read_text(encoding="utf-8").strip()
        except FileNotFoundError as exc:
            raise ConfigurationError(
                f"Projected ServiceAccount token not found at '{path}'. "
                "Check the serviceAccountToken projected volume in the Helm values."
            ) from exc
        if not token:
            raise ConfigurationError(f"Projected ServiceAccount token at '{path}' is empty")
        return token

    return read_jwt


def build_signer(settings: OCISettings) -> Any:
    method = settings.auth_method

    if method is AuthMethod.WORKLOAD_IDENTITY_FEDERATION:
        logger.info(
            "OCI auth: workload identity federation "
            f"(domain={settings.domain_url}, token={settings.token_file_path})"
        )
        read_jwt = _jwt_from_file(settings.token_file_path)
        read_jwt()  # fail with a clear message if the projected token is missing
        try:
            # NOTE: the constructor performs the first token exchange (network call).
            return oci.auth.signers.TokenExchangeSigner(
                read_jwt,
                settings.domain_url,
                settings.client_id,
                settings.client_secret,
                region=settings.home_region,
            )
        except Exception as exc:
            raise ConfigurationError(
                "OCI token exchange failed. Check: (1) domainUrl is the Identity Domain URL, "
                "(2) clientId/clientSecret belong to an ACTIVE confidential app listed in the "
                "trust's oauthClients, (3) the Identity Propagation Trust issuer equals the GKE "
                "cluster issuer and its JWKS endpoint is reachable, (4) the impersonation rule "
                "matches the token 'sub' (system:serviceaccount:<namespace>:<sa>). "
                f"Cause: {type(exc).__name__}: {exc}"
            ) from exc

    if method is AuthMethod.API_KEY:
        logger.info(f"OCI auth: API key of user {settings.user_ocid}")
        return oci.signer.Signer(
            tenancy=settings.tenancy_ocid,
            user=settings.user_ocid,
            fingerprint=settings.fingerprint,
            private_key_file_location=None,
            pass_phrase=settings.private_key_passphrase,
            private_key_content=settings.private_key,
        )

    if method is AuthMethod.INSTANCE_PRINCIPAL:
        logger.info("OCI auth: instance principal")
        return oci.auth.signers.InstancePrincipalsSecurityTokenSigner()

    raise ConfigurationError(f"Unsupported authMethod: {method}")
