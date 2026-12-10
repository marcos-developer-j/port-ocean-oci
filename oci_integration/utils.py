from __future__ import annotations

from typing import Any
from urllib.parse import quote

import oci

CONSOLE = "https://cloud.oracle.com"

# Kind -> OCI Console path template. Values are formatted with the raw item.
# Only well-known routes are listed; kinds without a route get no link.
_CONSOLE_ROUTES: dict[str, str] = {
    "compartment": "/identity/compartments/{id}",
    "compute-instance": "/compute/instances/{id}",
    "oke-cluster": "/containers/clusters/{id}",
    "oke-node-pool": "/containers/clusters/{cluster_id}/node-pools/{id}",
    "oke-virtual-node-pool": "/containers/clusters/{cluster_id}/virtual-node-pools/{id}",
    "container-instance": "/compute/container-instances/{id}",
    "container-repository": "/containers/repositories/{id}",
    "functions-application": "/functions/apps/{id}",
    "function": "/functions/apps/{application_id}/fn/{id}",
    "vcn": "/networking/vcns/{id}",
    "subnet": "/networking/vcns/{vcn_id}/subnets/{id}",
    "load-balancer": "/networking/load-balancers/{id}",
    "network-load-balancer": "/networking/load-balancers/network-load-balancer/{id}",
    "bucket": "/object-storage/buckets/{namespace}/{name}/objects",
    "block-volume": "/block-storage/volumes/{id}",
    "autonomous-database": "/db/adbs/{id}",
    "db-system": "/dbaas/dbsystems/{id}",
    "mysql-db-system": "/mysqlaas/db-systems/{id}",
}


def to_plain(value: Any) -> Any:
    """OCI SDK model(s) -> JSON-friendly dicts (snake_case keys, ISO-8601 datetimes)."""
    return oci.util.to_dict(value)


def console_link(kind: str, item: dict[str, Any], region: str | None) -> str | None:
    route = _CONSOLE_ROUTES.get(kind)
    if not route:
        return None
    try:
        path = route.format(**{k: quote(str(v), safe="") for k, v in item.items() if v is not None})
    except KeyError:
        return None
    return f"{CONSOLE}{path}" + (f"?region={region}" if region else "")


def enrich(kind: str, item: dict[str, Any], region: str | None) -> dict[str, Any]:
    """Adds integration metadata. Keys starting with ``__`` never collide with OCI fields."""
    item["__kind"] = kind
    item["__region"] = region
    item["__link"] = console_link(kind, item, region)
    return item
