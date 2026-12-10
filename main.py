import asyncio
from typing import Any

from loguru import logger
from port_ocean.context.event import event
from port_ocean.context.ocean import ocean
from port_ocean.core.ocean_types import ASYNC_GENERATOR_RESYNC_TYPE

from oci_integration.auth import build_signer
from oci_integration.client import OCIClient
from oci_integration.kinds import fetch_kind
from oci_integration.settings import OCISettings

_client: OCIClient | None = None
_client_lock = asyncio.Lock()


async def get_client() -> OCIClient:
    global _client
    async with _client_lock:
        if _client is None:
            settings = OCISettings.from_integration_config(ocean.integration_config)
            # Building the signer may perform the first token exchange: keep it off the event loop.
            signer = await asyncio.to_thread(build_signer, settings)
            _client = OCIClient(settings, signer)
        return _client


@ocean.on_start()
async def on_start() -> None:
    client = await get_client()
    # Fail fast (pod CrashLoop instead of silent empty resyncs) when the
    # federation / credentials / IAM policies are wrong.
    regions = await client.target_regions()
    compartments = await client.scoped_compartments()
    logger.info(
        f"OCI integration ready: tenancy={client.settings.tenancy_ocid} "
        f"auth={client.settings.auth_method.value} regions={regions} "
        f"compartments_in_scope={len(compartments)}"
    )


@ocean.on_resync()
async def on_resync(kind: str) -> ASYNC_GENERATOR_RESYNC_TYPE:
    resource_config: Any = event.resource_config
    selector = resource_config.selector if resource_config else None
    client = await get_client()
    async for batch in fetch_kind(client, kind, selector):
        yield batch
