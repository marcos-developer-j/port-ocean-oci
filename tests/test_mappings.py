"""Static + runtime validation of .port/resources against the blueprints and the OCI SDK.

* every mapping targets an existing blueprint, property and relation
* every kind in the mapping / spec has a fetcher (and vice versa)
* every JQ expression compiles and, applied to a realistic SDK model serialized
  exactly like the integration does, yields a value of the blueprint's type
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import jq
import oci
import pytest
import yaml

from oci_integration.kinds import COMPARTMENT_SCOPED, ObjectKind
from oci_integration.utils import enrich, to_plain

ROOT = Path(__file__).resolve().parents[1]
BLUEPRINTS = {
    b["identifier"]: b
    for b in json.loads((ROOT / ".port/resources/blueprints.json").read_text("utf-8"))
}
APP_CONFIG = yaml.safe_load((ROOT / ".port/resources/port-app-config.yml").read_text("utf-8"))
SPEC = json.loads((ROOT / ".port/spec.json").read_text("utf-8"))
RESOURCES = APP_CONFIG["resources"]

OCID = "ocid1.{}.oc1.iad.aaaaexample"
CID = "ocid1.compartment.oc1..aaaaexample"
TS = "2024-05-01T10:00:00+00:00"
TAGS = {"freeform_tags": {"team": "platform"}, "defined_tags": {"ns": {"k": "v"}}}

m = oci  # brevity


def sample(kind: str) -> Any:
    """A realistic SDK model for each kind (what the list/get calls return)."""
    ce, core = m.container_engine.models, m.core.models
    samples: dict[str, Any] = {
        ObjectKind.REGION: m.identity.models.RegionSubscription(
            region_key="IAD", region_name="us-ashburn-1", status="READY", is_home_region=True
        ),
        ObjectKind.COMPARTMENT: m.identity.models.Compartment(
            id=CID, compartment_id="ocid1.tenancy.oc1..aaaa", name="prod", description="Prod",
            lifecycle_state="ACTIVE", time_created=TS, **TAGS,
        ),
        ObjectKind.COMPUTE_INSTANCE: core.Instance(
            id=OCID.format("instance"), compartment_id=CID, display_name="vm-1", lifecycle_state="RUNNING",
            shape="VM.Standard.E4.Flex", availability_domain="AD-1", fault_domain="FAULT-DOMAIN-1",
            image_id=OCID.format("image"), time_created=TS, region="iad",
            shape_config=core.InstanceShapeConfig(ocpus=2.0, memory_in_gbs=16.0), **TAGS,
        ),
        ObjectKind.OKE_CLUSTER: ce.ClusterSummary(
            id=OCID.format("cluster"), name="oke-prod", compartment_id=CID, vcn_id=OCID.format("vcn"),
            kubernetes_version="v1.30.1", lifecycle_state="ACTIVE", type="ENHANCED_CLUSTER",
            available_kubernetes_upgrades=["v1.31.1"],
            endpoints=ce.ClusterEndpoints(public_endpoint="1.2.3.4:6443", private_endpoint="10.0.0.5:6443"),
            metadata=ce.ClusterMetadata(time_created=TS), **TAGS,
        ),
        ObjectKind.OKE_NODE_POOL: ce.NodePool(
            id=OCID.format("nodepool"), cluster_id=OCID.format("cluster"), compartment_id=CID, name="np-1",
            lifecycle_state="ACTIVE", kubernetes_version="v1.30.1", node_shape="VM.Standard.E4.Flex",
            node_image_name="Oracle-Linux-8", node_shape_config=ce.NodeShapeConfig(ocpus=2.0, memory_in_gbs=32.0),
            node_config_details=ce.NodePoolNodeConfigDetails(size=3),
            nodes=[ce.Node(id=OCID.format("instance")), ce.Node(id=OCID.format("instance") + "2")], **TAGS,
        ),
        ObjectKind.OKE_VIRTUAL_NODE_POOL: ce.VirtualNodePoolSummary(
            id=OCID.format("virtualnodepool"), cluster_id=OCID.format("cluster"), compartment_id=CID,
            display_name="vnp", kubernetes_version="v1.30.1", size=2, lifecycle_state="ACTIVE",
            pod_configuration=ce.PodConfiguration(shape="Pod.Standard.E4.Flex"), time_created=TS, **TAGS,
        ),
        ObjectKind.CONTAINER_INSTANCE: m.container_instances.models.ContainerInstanceSummary(
            id=OCID.format("computecontainerinstance"), display_name="ci", compartment_id=CID,
            lifecycle_state="ACTIVE", shape="CI.Standard.E4.Flex", container_count=2, availability_domain="AD-1",
            container_restart_policy="ALWAYS", time_created=TS,
            shape_config=m.container_instances.models.ContainerInstanceShapeConfig(ocpus=1.0, memory_in_gbs=4.0),
            **TAGS,
        ),
        ObjectKind.CONTAINER_REPOSITORY: m.artifacts.models.ContainerRepositorySummary(
            id=OCID.format("containerrepo"), compartment_id=CID, display_name="team/app", is_public=False,
            image_count=12, layers_size_in_bytes=123456, lifecycle_state="AVAILABLE", time_created=TS, **TAGS,
        ),
        ObjectKind.FUNCTIONS_APPLICATION: m.functions.models.ApplicationSummary(
            id=OCID.format("fnapp"), compartment_id=CID, display_name="app", lifecycle_state="ACTIVE",
            subnet_ids=[OCID.format("subnet")], shape="GENERIC_X86", time_created=TS, **TAGS,
        ),
        ObjectKind.FUNCTION: m.functions.models.FunctionSummary(
            id=OCID.format("fnfunc"), application_id=OCID.format("fnapp"), compartment_id=CID,
            display_name="fn", lifecycle_state="ACTIVE", memory_in_mbs=256, timeout_in_seconds=30,
            invoke_endpoint="https://x.functions.oci", time_created=TS,
            source_details=m.functions.models.ContainerImageFunctionSourceDetails(
                image="iad.ocir.io/ns/fn:1.0", image_digest="sha256:abc"
            ),
            **TAGS,
        ),
        ObjectKind.VCN: core.Vcn(
            id=OCID.format("vcn"), compartment_id=CID, display_name="vcn", lifecycle_state="AVAILABLE",
            cidr_blocks=["10.0.0.0/16"], dns_label="vcn", time_created=TS, **TAGS,
        ),
        ObjectKind.SUBNET: core.Subnet(
            id=OCID.format("subnet"), vcn_id=OCID.format("vcn"), compartment_id=CID, display_name="sn",
            lifecycle_state="AVAILABLE", cidr_block="10.0.1.0/24", prohibit_public_ip_on_vnic=True,
            dns_label="sn", time_created=TS, **TAGS,
        ),
        ObjectKind.LOAD_BALANCER: m.load_balancer.models.LoadBalancer(
            id=OCID.format("loadbalancer"), compartment_id=CID, display_name="lb", lifecycle_state="ACTIVE",
            shape_name="flexible", is_private=False, subnet_ids=[OCID.format("subnet")], time_created=TS,
            ip_addresses=[m.load_balancer.models.IpAddress(ip_address="1.2.3.4", is_public=True)], **TAGS,
        ),
        ObjectKind.NETWORK_LOAD_BALANCER: m.network_load_balancer.models.NetworkLoadBalancerSummary(
            id=OCID.format("networkloadbalancer"), compartment_id=CID, display_name="nlb",
            lifecycle_state="ACTIVE", is_private=True, subnet_id=OCID.format("subnet"), time_created=TS,
            ip_addresses=[m.network_load_balancer.models.IpAddress(ip_address="10.0.1.9", is_public=False)],
            **TAGS,
        ),
        ObjectKind.BUCKET: m.object_storage.models.Bucket(
            id=OCID.format("bucket"), namespace="ns", name="logs", compartment_id=CID, created_by="ocid1.user..x",
            public_access_type="NoPublicAccess", storage_tier="Standard", versioning="Enabled",
            auto_tiering="Disabled", time_created=TS, **TAGS,
        ),
        ObjectKind.BLOCK_VOLUME: core.Volume(
            id=OCID.format("volume"), compartment_id=CID, display_name="vol", lifecycle_state="AVAILABLE",
            size_in_gbs=50, vpus_per_gb=10, availability_domain="AD-1", is_hydrated=True, time_created=TS, **TAGS,
        ),
        ObjectKind.AUTONOMOUS_DATABASE: m.database.models.AutonomousDatabaseSummary(
            id=OCID.format("autonomousdatabase"), compartment_id=CID, display_name="adb", db_name="ADB1",
            lifecycle_state="AVAILABLE", db_workload="OLTP", db_version="19c", compute_model="ECPU",
            compute_count=2.0, data_storage_size_in_tbs=1, is_free_tier=False, is_dedicated=False,
            license_model="LICENSE_INCLUDED", subnet_id=OCID.format("subnet"), time_created=TS, **TAGS,
        ),
        ObjectKind.DB_SYSTEM: m.database.models.DbSystemSummary(
            id=OCID.format("dbsystem"), compartment_id=CID, display_name="dbs", lifecycle_state="AVAILABLE",
            shape="VM.Standard2.2", database_edition="ENTERPRISE_EDITION", version="19.0.0.0", cpu_core_count=2,
            node_count=1, data_storage_size_in_gbs=256, license_model="LICENSE_INCLUDED", hostname="db",
            availability_domain="AD-1", subnet_id=OCID.format("subnet"), time_created=TS, **TAGS,
        ),
        ObjectKind.MYSQL_DB_SYSTEM: m.mysql.models.DbSystemSummary(
            id=OCID.format("mysqldbsystem"), compartment_id=CID, display_name="mysql", lifecycle_state="ACTIVE",
            shape_name="MySQL.2", mysql_version="8.4.0", is_highly_available=True,
            is_heat_wave_cluster_attached=False, availability_domain="AD-1", time_created=TS, **TAGS,
        ),
    }
    return samples[kind]


def raw_item(kind: str) -> dict[str, Any]:
    item = to_plain(sample(kind))
    if kind == ObjectKind.COMPARTMENT:
        item["__isRoot"] = False
    region = None if kind == ObjectKind.REGION else "us-ashburn-1"
    return enrich(kind, item, region)


TYPE_CHECKS = {
    "string": lambda v: isinstance(v, str),
    "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
    "boolean": lambda v: isinstance(v, bool),
    "object": lambda v: isinstance(v, dict),
    "array": lambda v: isinstance(v, list),
}


def test_every_kind_is_mapped_declared_and_implemented() -> None:
    mapped = {r["kind"] for r in RESOURCES}
    declared = {r["kind"] for r in SPEC["features"][0]["resources"]}
    implemented = set(COMPARTMENT_SCOPED) | {ObjectKind.REGION, ObjectKind.COMPARTMENT}
    assert mapped == declared == {k.value for k in implemented}


@pytest.mark.parametrize("resource", RESOURCES, ids=lambda r: r["kind"])
def test_mapping_matches_blueprint_schema(resource: dict) -> None:
    mappings = resource["port"]["entity"]["mappings"]
    blueprint_id = json.loads(mappings["blueprint"])
    assert blueprint_id in BLUEPRINTS, f"unknown blueprint {blueprint_id}"
    bp = BLUEPRINTS[blueprint_id]
    unknown_props = set(mappings.get("properties", {})) - set(bp["schema"]["properties"])
    unknown_rels = set(mappings.get("relations", {})) - set(bp["relations"])
    assert not unknown_props, f"properties not in {blueprint_id}: {unknown_props}"
    assert not unknown_rels, f"relations not in {blueprint_id}: {unknown_rels}"


@pytest.mark.parametrize("resource", RESOURCES, ids=lambda r: r["kind"])
def test_jq_mappings_produce_valid_entities(resource: dict) -> None:
    kind = resource["kind"]
    mappings = resource["port"]["entity"]["mappings"]
    bp = BLUEPRINTS[json.loads(mappings["blueprint"])]
    item = raw_item(kind)

    def run(expr: str) -> Any:
        return jq.compile(expr).input_value(item).first()

    identifier = run(mappings["identifier"])
    assert isinstance(identifier, str) and identifier, "identifier must be a non-empty string"
    assert isinstance(run(mappings["title"]), str)

    for name, expr in mappings.get("properties", {}).items():
        value = run(expr)
        schema = bp["schema"]["properties"][name]
        if value is None:
            continue
        assert TYPE_CHECKS[schema["type"]](value), f"{kind}.{name}={value!r} is not {schema['type']}"
        if "enum" in schema:
            assert value in schema["enum"], f"{kind}.{name}={value!r} not in enum"

    for name, expr in mappings.get("relations", {}).items():
        value = run(expr)
        many = bp["relations"][name]["many"]
        if many:
            assert isinstance(value, list) and all(isinstance(v, str) for v in value), (name, value)
        else:
            assert value is None or isinstance(value, str), (name, value)


def test_node_pool_mapping_tolerates_missing_nodes() -> None:
    item = raw_item(ObjectKind.OKE_NODE_POOL)
    item["nodes"] = None  # includeNodes: false -> NodePoolSummary has no nodes
    assert jq.compile("[.nodes[]?.id]").input_value(item).first() == []


def test_enums_contain_sdk_unknown_sentinel() -> None:
    """The SDK maps values it does not know to UNKNOWN_ENUM_VALUE; Port must accept it."""
    for bp in BLUEPRINTS.values():
        for name, schema in bp["schema"]["properties"].items():
            if "enum" in schema and name not in ("type",):
                assert "UNKNOWN_ENUM_VALUE" in schema["enum"], f"{bp['identifier']}.{name}"
