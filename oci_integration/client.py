"""Thin, thread-safe execution layer over the (synchronous) OCI Python SDK.

* Every SDK call runs in a bounded thread pool so the Ocean event loop is never
  blocked and the number of concurrent OCI requests is capped (``maxConcurrency``).
* SDK clients are cached per thread, per (client class, region): OCI SDK clients
  hold a ``requests`` session and are not meant to be shared across threads.
* The signer is shared (all OCI signers are thread-safe / lock-protected).
* All calls use ``oci.retry.DEFAULT_RETRY_STRATEGY`` (exponential back-off with
  jitter on 429/5xx/timeouts).
"""

from __future__ import annotations

import asyncio
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Callable, TypeVar

import oci
from loguru import logger

from oci_integration.settings import OCISettings
from oci_integration.utils import to_plain

T = TypeVar("T")

# Status codes that mean "this principal cannot see this compartment/region/service".
# OCI deliberately answers 404 NotAuthorizedOrNotFound instead of 403 in many APIs.
SKIPPABLE_STATUS = {401, 403, 404}

COMPARTMENT_CACHE_TTL_SECONDS = 15 * 60


@dataclass(frozen=True)
class Compartment:
    id: str
    name: str
    parent_id: str | None
    raw: dict[str, Any]


class OCIClient:
    def __init__(self, settings: OCISettings, signer: Any) -> None:
        self.settings = settings
        self.signer = signer
        self._executor = ThreadPoolExecutor(
            max_workers=settings.max_concurrency, thread_name_prefix="oci-sdk"
        )
        self._local = threading.local()
        self._cache_lock = asyncio.Lock()
        self._compartments: list[Compartment] | None = None
        self._compartments_at = 0.0
        self._regions: list[dict[str, Any]] | None = None
        self._regions_at = 0.0
        self._namespace: str | None = None

    # ------------------------------------------------------------------ low level
    def sdk_client(self, client_cls: type[T], region: str) -> T:
        cache: dict[tuple[type, str], Any] = getattr(self._local, "clients", None) or {}
        self._local.clients = cache
        key = (client_cls, region)
        if key not in cache:
            cache[key] = client_cls(
                config={"region": region},
                signer=self.signer,
                retry_strategy=oci.retry.DEFAULT_RETRY_STRATEGY,
            )
        return cache[key]

    def list_all(
        self, client_cls: type, region: str, method: str, *args: Any, **kwargs: Any
    ) -> list[dict[str, Any]]:
        """Blocking: calls a paginated ``list_*`` operation and returns plain dicts."""
        operation = getattr(self.sdk_client(client_cls, region), method)
        response = oci.pagination.list_call_get_all_results(operation, *args, **kwargs)
        return [to_plain(item) for item in response.data]

    def get(
        self, client_cls: type, region: str, method: str, *args: Any, **kwargs: Any
    ) -> Any:
        """Blocking: calls a single ``get_*`` operation and returns plain data."""
        operation = getattr(self.sdk_client(client_cls, region), method)
        return to_plain(operation(*args, **kwargs).data)

    async def run(self, fn: Callable[..., T], *args: Any) -> T:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._executor, fn, *args)

    async def run_scoped(
        self, description: str, fn: Callable[..., T], *args: Any
    ) -> T | None:
        """Runs ``fn`` and turns "not authorized / not found" into a skipped scope.

        Any other error propagates: Ocean then marks the resync as failed and
        skips the delete phase, so a transient OCI outage never wipes entities
        from the Port catalog.
        """
        try:
            return await self.run(fn, *args)
        except oci.exceptions.ServiceError as exc:
            if exc.status in SKIPPABLE_STATUS:
                logger.warning(
                    f"Skipping {description}: {exc.status} {exc.code} "
                    "(no permission, or the service/resource is not available there)"
                )
                return None
            raise

    def close(self) -> None:
        self._executor.shutdown(wait=False, cancel_futures=True)

    # ------------------------------------------------------------------ tenancy
    async def region_subscriptions(self) -> list[dict[str, Any]]:
        async with self._cache_lock:
            stale = time.monotonic() - self._regions_at >= COMPARTMENT_CACHE_TTL_SECONDS
            if self._regions is None or stale:
                self._regions_at = time.monotonic()
                self._regions = await self.run(
                    lambda: self.get(
                        oci.identity.IdentityClient,
                        self.settings.home_region,
                        "list_region_subscriptions",
                        self.settings.tenancy_ocid,
                    )
                )
            return self._regions

    async def target_regions(self, override: list[str] | None = None) -> list[str]:
        """Regions to scan: selector override > integration config > all READY subscriptions."""
        subscribed = {
            r["region_name"]
            for r in await self.region_subscriptions()
            if r.get("status") == "READY"
        }
        wanted = override or self.settings.regions
        if not wanted:
            return sorted(subscribed)
        unknown = [r for r in wanted if r not in subscribed]
        if unknown:
            logger.warning(f"Ignoring regions the tenancy is not subscribed to: {unknown}")
        return [r for r in wanted if r in subscribed]

    async def object_storage_namespace(self) -> str:
        async with self._cache_lock:
            if self._namespace is None:
                self._namespace = await self.run(
                    lambda: self.get(
                        oci.object_storage.ObjectStorageClient,
                        self.settings.home_region,
                        "get_namespace",
                        compartment_id=self.settings.tenancy_ocid,
                    )
                )
            return self._namespace

    async def all_compartments(self) -> list[Compartment]:
        """Root (tenancy) + every ACTIVE, ACCESSIBLE compartment. Cached for 15 min."""
        async with self._cache_lock:
            fresh = time.monotonic() - self._compartments_at < COMPARTMENT_CACHE_TTL_SECONDS
            if self._compartments is not None and fresh:
                return self._compartments

            settings = self.settings

            def load() -> list[Compartment]:
                identity = oci.identity.IdentityClient
                tenancy = self.get(identity, settings.home_region, "get_tenancy", settings.tenancy_ocid)
                root = Compartment(
                    id=tenancy["id"],
                    name=tenancy["name"],
                    parent_id=None,
                    raw={
                        "id": tenancy["id"],
                        "name": tenancy["name"],
                        "description": tenancy.get("description"),
                        "compartment_id": None,
                        "lifecycle_state": "ACTIVE",
                        "time_created": None,
                        "freeform_tags": tenancy.get("freeform_tags") or {},
                        "defined_tags": tenancy.get("defined_tags") or {},
                        "home_region_key": tenancy.get("home_region_key"),
                        "__isRoot": True,
                    },
                )
                children = self.list_all(
                    identity,
                    settings.home_region,
                    "list_compartments",
                    settings.tenancy_ocid,
                    compartment_id_in_subtree=True,
                    access_level="ACCESSIBLE",
                    lifecycle_state="ACTIVE",
                )
                return [root] + [
                    Compartment(
                        id=c["id"],
                        name=c["name"],
                        parent_id=c.get("compartment_id"),
                        raw={**c, "__isRoot": False},
                    )
                    for c in children
                ]

            self._compartments = await self.run(load)
            self._compartments_at = time.monotonic()
            logger.info(f"Discovered {len(self._compartments)} accessible OCI compartments")
            return self._compartments

    async def scoped_compartments(self) -> list[Compartment]:
        """Compartments selected by compartmentIds / includeSubcompartments / excludeCompartmentIds."""
        compartments = await self.all_compartments()
        return select_compartments(
            compartments,
            roots=self.settings.compartment_ids or [self.settings.tenancy_ocid],
            include_subcompartments=self.settings.include_subcompartments,
            exclude=self.settings.exclude_compartment_ids,
        )


def select_compartments(
    compartments: list[Compartment],
    roots: list[str],
    include_subcompartments: bool,
    exclude: list[str],
) -> list[Compartment]:
    by_id = {c.id: c for c in compartments}
    children: dict[str | None, list[Compartment]] = {}
    for c in compartments:
        children.setdefault(c.parent_id, []).append(c)

    excluded = set(exclude)
    selected: dict[str, Compartment] = {}

    def visit(compartment: Compartment) -> None:
        # Excluding a compartment also excludes its whole subtree.
        if compartment.id in excluded or compartment.id in selected:
            return
        selected[compartment.id] = compartment
        if include_subcompartments:
            for child in children.get(compartment.id, []):
                visit(child)

    for root_id in roots:
        if root_id in by_id:
            visit(by_id[root_id])
        else:
            logger.warning(f"Compartment {root_id} is not accessible or not ACTIVE; ignoring it")
    return list(selected.values())
