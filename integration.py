from typing import Literal

from pydantic.v1 import Field
from port_ocean.core.handlers.port_app_config.api import APIPortAppConfig
from port_ocean.core.handlers.port_app_config.models import (
    PortAppConfig,
    ResourceConfig,
    Selector,
)
from port_ocean.core.integrations.base import BaseIntegration


class OCISelector(Selector):
    regions: list[str] | None = Field(
        default=None,
        title="Regions",
        description=(
            "Restrict this kind to these OCI regions (e.g. ['us-ashburn-1']). "
            "Defaults to the integration-level `regions`, or every subscribed region."
        ),
    )
    include_inactive: bool = Field(
        alias="includeInactive",
        default=False,
        title="Include inactive",
        description="Also export resources in TERMINATED / DELETED lifecycle states.",
    )


class OKENodePoolSelector(OCISelector):
    include_nodes: bool = Field(
        alias="includeNodes",
        default=True,
        title="Include nodes",
        description=(
            "Fetch each node pool's nodes (one extra API call per pool) so the pool "
            "can be related to its compute instances."
        ),
    )


class OKENodePoolResourceConfig(ResourceConfig):
    kind: Literal["oke-node-pool"] = Field(title="OKE Node Pool")
    selector: OKENodePoolSelector = Field(title="Selector")


class OCIResourceConfig(ResourceConfig):
    kind: Literal[
        "region",
        "compartment",
        "compute-instance",
        "oke-cluster",
        "oke-virtual-node-pool",
        "container-instance",
        "container-repository",
        "functions-application",
        "function",
        "vcn",
        "subnet",
        "load-balancer",
        "network-load-balancer",
        "bucket",
        "block-volume",
        "autonomous-database",
        "db-system",
        "mysql-db-system",
    ] = Field(title="OCI Resource Kind")
    selector: OCISelector = Field(title="Selector")


class OCIPortAppConfig(PortAppConfig):
    resources: list[OKENodePoolResourceConfig | OCIResourceConfig] = Field(  # type: ignore[assignment]
        default_factory=list,
        title="Resources",
        description="OCI resources to export to Port",
    )


class OCIIntegration(BaseIntegration):
    class AppConfigHandlerClass(APIPortAppConfig):
        CONFIG_CLASS = OCIPortAppConfig
