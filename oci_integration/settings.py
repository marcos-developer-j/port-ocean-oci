"""Typed view over ``ocean.integration_config``.

Ocean exposes the integration configuration (declared in ``.port/spec.json``)
as a plain dict whose keys are the *snake_case* version of the spec names,
e.g. ``tenancyOcid`` -> ``tenancy_ocid``. In Kubernetes these values come
from ``OCEAN__INTEGRATION__CONFIG__<UPPER_SNAKE_NAME>`` environment variables
rendered by the ``port-ocean`` Helm chart.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any


class AuthMethod(StrEnum):
    # GKE (or any OIDC-capable Kubernetes) -> OCI IAM token exchange. No OCI keys stored.
    WORKLOAD_IDENTITY_FEDERATION = "workload_identity_federation"
    # Classic OCI API signing key of a (service) user. Useful for local development.
    API_KEY = "api_key"
    # Only when the integration itself runs on an OCI compute instance.
    INSTANCE_PRINCIPAL = "instance_principal"


DEFAULT_TOKEN_FILE = "/var/run/secrets/oci/token"


class ConfigurationError(ValueError):
    pass


def _as_list(value: Any) -> list[str]:
    if value is None or value == "":
        return []
    if isinstance(value, str):
        return [v.strip() for v in value.split(",") if v.strip()]
    return [str(v).strip() for v in value if str(v).strip()]


@dataclass(frozen=True)
class OCISettings:
    tenancy_ocid: str
    home_region: str
    auth_method: AuthMethod
    regions: list[str] = field(default_factory=list)
    compartment_ids: list[str] = field(default_factory=list)
    exclude_compartment_ids: list[str] = field(default_factory=list)
    include_subcompartments: bool = True
    max_concurrency: int = 10
    # Workload identity federation
    domain_url: str | None = None
    client_id: str | None = None
    client_secret: str | None = None
    token_file_path: str = DEFAULT_TOKEN_FILE
    # API key
    user_ocid: str | None = None
    fingerprint: str | None = None
    private_key: str | None = None
    private_key_passphrase: str | None = None

    @classmethod
    def from_integration_config(cls, cfg: dict[str, Any]) -> "OCISettings":
        def get(name: str, default: Any = None) -> Any:
            value = cfg.get(name)
            return default if value in (None, "") else value

        try:
            auth_method = AuthMethod(
                get("auth_method", AuthMethod.WORKLOAD_IDENTITY_FEDERATION)
            )
        except ValueError as exc:
            allowed = ", ".join(m.value for m in AuthMethod)
            raise ConfigurationError(
                f"authMethod must be one of: {allowed}"
            ) from exc

        private_key = get("private_key")
        if private_key:
            # Helm/env values frequently carry literal "\n" instead of newlines.
            private_key = private_key.replace("\\n", "\n")

        settings = cls(
            tenancy_ocid=get("tenancy_ocid", ""),
            home_region=get("home_region", ""),
            auth_method=auth_method,
            regions=_as_list(get("regions")),
            compartment_ids=_as_list(get("compartment_ids")),
            exclude_compartment_ids=_as_list(get("exclude_compartment_ids")),
            include_subcompartments=bool(get("include_subcompartments", True)),
            max_concurrency=max(1, int(get("max_concurrency", 10))),
            domain_url=(get("domain_url") or "").rstrip("/") or None,
            client_id=get("client_id"),
            client_secret=get("client_secret"),
            token_file_path=get("token_file_path", DEFAULT_TOKEN_FILE),
            user_ocid=get("user_ocid"),
            fingerprint=get("fingerprint"),
            private_key=private_key,
            private_key_passphrase=get("private_key_passphrase"),
        )
        settings.validate()
        return settings

    def validate(self) -> None:
        missing: list[str] = []
        if not self.tenancy_ocid:
            missing.append("tenancyOcid")
        if not self.home_region:
            missing.append("homeRegion")
        if self.auth_method is AuthMethod.WORKLOAD_IDENTITY_FEDERATION:
            for key, value in (
                ("domainUrl", self.domain_url),
                ("clientId", self.client_id),
                ("clientSecret", self.client_secret),
            ):
                if not value:
                    missing.append(key)
        elif self.auth_method is AuthMethod.API_KEY:
            for key, value in (
                ("userOcid", self.user_ocid),
                ("fingerprint", self.fingerprint),
                ("privateKey", self.private_key),
            ):
                if not value:
                    missing.append(key)
        if missing:
            raise ConfigurationError(
                f"Missing required OCI integration configuration for authMethod="
                f"'{self.auth_method.value}': {', '.join(missing)}"
            )
        if not self.tenancy_ocid.startswith("ocid1.tenancy."):
            raise ConfigurationError("tenancyOcid must be a tenancy OCID (ocid1.tenancy...)")
