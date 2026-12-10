"""One fetcher per OCI kind exported to Port.

Compartment-scoped kinds share a single driver that fans out over
(region x compartment) pairs through the bounded SDK thread pool and yields a
batch to Ocean as soon as each pair completes.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, AsyncIterator, Callable

import oci
from loguru import logger

from oci_integration.client import OCIClient
from oci_integration.utils import enrich


class ObjectKind(StrEnum):
    REGION = "region"
    COMPARTMENT = "compartment"
    COMPUTE_INSTANCE = "compute-instance"
    OKE_CLUSTER = "oke-cluster"
    OKE_NODE_POOL = "oke-node-pool"
    OKE_VIRTUAL_NODE_POOL = "oke-virtual-node-pool"
    CONTAINER_INSTANCE = "container-instance"
    CONTAINER_REPOSITORY = "container-repository"
    FUNCTIONS_APPLICATION = "functions-application"
    FUNCTION = "function"
    VCN = "vcn"
    SUBNET = "subnet"
    LOAD_BALANCER = "load-balancer"
    NETWORK_LOAD_BALANCER = "network-load-balancer"
    BUCKET = "bucket"
    BLOCK_VOLUME = "block-volume"
    AUTONOMOUS_DATABASE = "autonomous-database"
    DB_SYSTEM = "db-system"
    MYSQL_DB_SYSTEM = "mysql-db-system"


# Terminal states: resources that no longer exist but OCI still lists for a while.
INACTIVE_STATES = {"TERMINATED", "DELETED"}

@dataclass(frozen=True)
class FetchOptions:
    """Per-resync options handed to the blocking fetchers."""

    include_nodes: bool = True
    namespace: str | None = None  # Object Storage namespace (buckets only)


Fetcher = Callable[[OCIClient, str, str, FetchOptions], list[dict[str, Any]]]


# --------------------------------------------------------------------------- fetchers
# Signature: (api, region, compartment_id, selector) -> list of plain dicts.
# They run inside a worker thread, so they may call the blocking SDK directly.


def _compute_instances(api: OCIClient, region: str, cid: str, _: Any) -> list[dict]:
    return api.list_all(oci.core.ComputeClient, region, "list_instances", cid)


def _oke_clusters(api: OCIClient, region: str, cid: str, _: Any) -> list[dict]:
    return api.list_all(
        oci.container_engine.ContainerEngineClient, region, "list_clusters", cid
    )


def _oke_node_pools(api: OCIClient, region: str, cid: str, opts: FetchOptions) -> list[dict]:
    ce = oci.container_engine.ContainerEngineClient
    pools = api.list_all(ce, region, "list_node_pools", cid)
    if not opts.include_nodes:
        return pools
    detailed: list[dict] = []
    for pool in pools:
        try:
            # get_node_pool adds `nodes` (each node id is the backing compute instance OCID).
            detailed.append(api.get(ce, region, "get_node_pool", pool["id"]))
        except oci.exceptions.ServiceError as exc:
            if exc.status != 404:
                raise
            logger.debug(f"Node pool {pool['id']} disappeared while listing; skipping")
    return detailed


def _oke_virtual_node_pools(api: OCIClient, region: str, cid: str, _: Any) -> list[dict]:
    return api.list_all(
        oci.container_engine.ContainerEngineClient, region, "list_virtual_node_pools", cid
    )


def _container_instances(api: OCIClient, region: str, cid: str, _: Any) -> list[dict]:
    return api.list_all(
        oci.container_instances.ContainerInstanceClient, region, "list_container_instances", cid
    )


def _container_repositories(api: OCIClient, region: str, cid: str, _: Any) -> list[dict]:
    return api.list_all(
        oci.artifacts.ArtifactsClient, region, "list_container_repositories", cid
    )


def _functions_applications(api: OCIClient, region: str, cid: str, _: Any) -> list[dict]:
    return api.list_all(
        oci.functions.FunctionsManagementClient, region, "list_applications", cid
    )


def _functions(api: OCIClient, region: str, cid: str, _: Any) -> list[dict]:
    fm = oci.functions.FunctionsManagementClient
    functions: list[dict] = []
    for app in api.list_all(fm, region, "list_applications", cid):
        if app.get("lifecycle_state") in INACTIVE_STATES:
            continue
        functions.extend(api.list_all(fm, region, "list_functions", app["id"]))
    return functions


def _vcns(api: OCIClient, region: str, cid: str, _: Any) -> list[dict]:
    return api.list_all(oci.core.VirtualNetworkClient, region, "list_vcns", cid)


def _subnets(api: OCIClient, region: str, cid: str, _: Any) -> list[dict]:
    return api.list_all(oci.core.VirtualNetworkClient, region, "list_subnets", cid)


def _load_balancers(api: OCIClient, region: str, cid: str, _: Any) -> list[dict]:
    return api.list_all(
        oci.load_balancer.LoadBalancerClient, region, "list_load_balancers", cid
    )


def _network_load_balancers(api: OCIClient, region: str, cid: str, _: Any) -> list[dict]:
    return api.list_all(
        oci.network_load_balancer.NetworkLoadBalancerClient,
        region,
        "list_network_load_balancers",
        cid,
    )


def _buckets(api: OCIClient, region: str, cid: str, opts: FetchOptions) -> list[dict]:
    namespace = opts.namespace
    os_client = oci.object_storage.ObjectStorageClient
    buckets: list[dict] = []
    for summary in api.list_all(os_client, region, "list_buckets", namespace, cid):
        try:
            # The summary has no OCID nor public-access info: fetch the full bucket.
            buckets.append(api.get(os_client, region, "get_bucket", namespace, summary["name"]))
        except oci.exceptions.ServiceError as exc:
            if exc.status != 404:
                raise
            logger.debug(f"Bucket {summary['name']} disappeared while listing; skipping")
    return buckets


def _block_volumes(api: OCIClient, region: str, cid: str, _: Any) -> list[dict]:
    return api.list_all(
        oci.core.BlockstorageClient, region, "list_volumes", compartment_id=cid
    )


def _autonomous_databases(api: OCIClient, region: str, cid: str, _: Any) -> list[dict]:
    return api.list_all(
        oci.database.DatabaseClient, region, "list_autonomous_databases", cid
    )


def _db_systems(api: OCIClient, region: str, cid: str, _: Any) -> list[dict]:
    return api.list_all(oci.database.DatabaseClient, region, "list_db_systems", cid)


def _mysql_db_systems(api: OCIClient, region: str, cid: str, _: Any) -> list[dict]:
    return api.list_all(oci.mysql.DbSystemClient, region, "list_db_systems", cid)


COMPARTMENT_SCOPED: dict[str, Fetcher] = {
    ObjectKind.COMPUTE_INSTANCE: _compute_instances,
    ObjectKind.OKE_CLUSTER: _oke_clusters,
    ObjectKind.OKE_NODE_POOL: _oke_node_pools,
    ObjectKind.OKE_VIRTUAL_NODE_POOL: _oke_virtual_node_pools,
    ObjectKind.CONTAINER_INSTANCE: _container_instances,
    ObjectKind.CONTAINER_REPOSITORY: _container_repositories,
    ObjectKind.FUNCTIONS_APPLICATION: _functions_applications,
    ObjectKind.FUNCTION: _functions,
    ObjectKind.VCN: _vcns,
    ObjectKind.SUBNET: _subnets,
    ObjectKind.LOAD_BALANCER: _load_balancers,
    ObjectKind.NETWORK_LOAD_BALANCER: _network_load_balancers,
    ObjectKind.BUCKET: _buckets,
    ObjectKind.BLOCK_VOLUME: _block_volumes,
    ObjectKind.AUTONOMOUS_DATABASE: _autonomous_databases,
    ObjectKind.DB_SYSTEM: _db_systems,
    ObjectKind.MYSQL_DB_SYSTEM: _mysql_db_systems,
}


# --------------------------------------------------------------------------- drivers


def _keep(item: dict[str, Any], include_inactive: bool) -> bool:
    return include_inactive or item.get("lifecycle_state") not in INACTIVE_STATES


async def fetch_regions(api: OCIClient, selector: Any) -> AsyncIterator[list[dict]]:
    wanted = set(await api.target_regions(getattr(selector, "regions", None)))
    regions = [
        enrich(ObjectKind.REGION, dict(r), None)
        for r in await api.region_subscriptions()
        if r["region_name"] in wanted
    ]
    yield regions


async def fetch_compartments(api: OCIClient, selector: Any) -> AsyncIterator[list[dict]]:
    home = api.settings.home_region
    yield [
        enrich(ObjectKind.COMPARTMENT, dict(c.raw), home)
        for c in await api.scoped_compartments()
    ]


async def fetch_compartment_scoped(
    api: OCIClient, kind: str, selector: Any, opts: FetchOptions
) -> AsyncIterator[list[dict]]:
    fetcher = COMPARTMENT_SCOPED[kind]
    include_inactive = bool(getattr(selector, "include_inactive", False))
    regions = await api.target_regions(getattr(selector, "regions", None))
    compartments = await api.scoped_compartments()
    logger.info(
        f"[{kind}] scanning {len(compartments)} compartments x {len(regions)} regions"
    )

    async def scan(region: str, compartment_id: str, compartment_name: str) -> list[dict]:
        items = await api.run_scoped(
            f"{kind} in compartment '{compartment_name}' ({region})",
            fetcher,
            api,
            region,
            compartment_id,
            opts,
        )
        return [
            enrich(kind, item, region)
            for item in (items or [])
            if _keep(item, include_inactive)
        ]

    tasks = [
        asyncio.ensure_future(scan(region, c.id, c.name))
        for region in regions
        for c in compartments
    ]
    total = 0
    try:
        for next_done in asyncio.as_completed(tasks):
            batch = await next_done
            if batch:
                total += len(batch)
                yield batch
    finally:
        for task in tasks:
            task.cancel()
    logger.info(f"[{kind}] exported {total} items")


async def fetch_kind(api: OCIClient, kind: str, selector: Any) -> AsyncIterator[list[dict]]:
    if kind == ObjectKind.REGION:
        async for batch in fetch_regions(api, selector):
            yield batch
        return
    if kind == ObjectKind.COMPARTMENT:
        async for batch in fetch_compartments(api, selector):
            yield batch
        return
    if kind not in COMPARTMENT_SCOPED:
        logger.warning(f"Unknown OCI kind '{kind}', nothing to export")
        return
    opts = FetchOptions(
        include_nodes=bool(getattr(selector, "include_nodes", True)),
        # Resolve once per resync instead of once per (region, compartment).
        namespace=await api.object_storage_namespace() if kind == ObjectKind.BUCKET else None,
    )
    async for batch in fetch_compartment_scoped(api, kind, selector, opts):
        yield batch
