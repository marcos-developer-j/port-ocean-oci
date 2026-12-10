from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace
from typing import Any

import oci
import pytest

from oci_integration import auth
from oci_integration.client import Compartment, OCIClient, select_compartments
from oci_integration.kinds import ObjectKind, fetch_kind
from oci_integration.settings import AuthMethod, ConfigurationError, OCISettings
from oci_integration.utils import console_link

TENANCY = "ocid1.tenancy.oc1..root"


def base_cfg(**extra: Any) -> dict[str, Any]:
    cfg = {
        "tenancy_ocid": TENANCY,
        "home_region": "us-ashburn-1",
        "domain_url": "https://idcs-123.identity.oraclecloud.com/",
        "client_id": "cid",
        "client_secret": "secret",
    }
    cfg.update(extra)
    return cfg


# ----------------------------------------------------------------- settings
def test_settings_defaults_to_workload_identity_federation() -> None:
    s = OCISettings.from_integration_config(base_cfg())
    assert s.auth_method is AuthMethod.WORKLOAD_IDENTITY_FEDERATION
    assert s.domain_url == "https://idcs-123.identity.oraclecloud.com"
    assert s.token_file_path == "/var/run/secrets/oci/token"
    assert s.max_concurrency == 10 and s.include_subcompartments is True


def test_settings_accepts_csv_and_json_lists() -> None:
    s = OCISettings.from_integration_config(base_cfg(regions="us-ashburn-1, sa-bogota-1", compartment_ids=["a"]))
    assert s.regions == ["us-ashburn-1", "sa-bogota-1"]
    assert s.compartment_ids == ["a"]


@pytest.mark.parametrize(
    "cfg, missing",
    [
        ({"tenancy_ocid": TENANCY, "home_region": "x"}, "domainUrl, clientId, clientSecret"),
        ({"tenancy_ocid": TENANCY, "home_region": "x", "auth_method": "api_key"}, "userOcid, fingerprint, privateKey"),
        ({"home_region": "x", "auth_method": "instance_principal"}, "tenancyOcid"),
    ],
)
def test_settings_reports_missing_values(cfg: dict, missing: str) -> None:
    with pytest.raises(ConfigurationError, match=missing):
        OCISettings.from_integration_config(cfg)


def test_settings_rejects_unknown_auth_method() -> None:
    with pytest.raises(ConfigurationError, match="authMethod"):
        OCISettings.from_integration_config(base_cfg(auth_method="password"))


def test_api_key_newlines_are_restored() -> None:
    s = OCISettings.from_integration_config(
        base_cfg(auth_method="api_key", user_ocid="u", fingerprint="f", private_key="-----BEGIN\\nabc\\n-----END")
    )
    assert s.private_key == "-----BEGIN\nabc\n-----END"


# ----------------------------------------------------------------- auth
def test_wif_signer_reads_fresh_token_from_file(tmp_path, monkeypatch) -> None:
    token = tmp_path / "token"
    token.write_text("jwt-1\n")
    captured: dict[str, Any] = {}

    class FakeSigner:
        def __init__(self, jwt_or_func, domain, client_id, client_secret, region=None):
            captured.update(fn=jwt_or_func, domain=domain, client_id=client_id, region=region)

    monkeypatch.setattr(oci.auth.signers, "TokenExchangeSigner", FakeSigner)
    s = OCISettings.from_integration_config(base_cfg(token_file_path=str(token)))
    auth.build_signer(s)
    assert captured["domain"] == "https://idcs-123.identity.oraclecloud.com"
    assert captured["fn"]() == "jwt-1"
    token.write_text("jwt-2")  # kubelet rotation
    assert captured["fn"]() == "jwt-2"


def test_wif_exchange_failure_is_actionable(tmp_path, monkeypatch) -> None:
    token = tmp_path / "token"
    token.write_text("jwt")

    def boom(*args, **kwargs):  # noqa: ANN002, ANN003
        raise RuntimeError("401 invalid_client")

    monkeypatch.setattr(oci.auth.signers, "TokenExchangeSigner", boom)
    s = OCISettings.from_integration_config(base_cfg(token_file_path=str(token)))
    with pytest.raises(ConfigurationError, match="token exchange failed.*401 invalid_client"):
        auth.build_signer(s)


def test_wif_missing_token_file_is_explicit(tmp_path) -> None:
    read = auth._jwt_from_file(str(tmp_path / "nope"))
    with pytest.raises(ConfigurationError, match="Projected ServiceAccount token not found"):
        read()


# ----------------------------------------------------------------- compartments
def _tree() -> list[Compartment]:
    def c(id_: str, parent: str | None) -> Compartment:
        return Compartment(id=id_, name=id_, parent_id=parent, raw={"id": id_})

    return [c(TENANCY, None), c("a", TENANCY), c("a1", "a"), c("a1x", "a1"), c("b", TENANCY)]


def test_select_whole_tenancy() -> None:
    ids = {c.id for c in select_compartments(_tree(), [TENANCY], True, [])}
    assert ids == {TENANCY, "a", "a1", "a1x", "b"}


def test_exclude_prunes_subtree() -> None:
    ids = {c.id for c in select_compartments(_tree(), [TENANCY], True, ["a1"])}
    assert ids == {TENANCY, "a", "b"}


def test_roots_without_subcompartments() -> None:
    ids = {c.id for c in select_compartments(_tree(), ["a", "unknown"], False, [])}
    assert ids == {"a"}


# ----------------------------------------------------------------- console links
def test_console_links() -> None:
    assert console_link("compute-instance", {"id": "ocid1.instance.x"}, "us-ashburn-1") == (
        "https://cloud.oracle.com/compute/instances/ocid1.instance.x?region=us-ashburn-1"
    )
    assert console_link("subnet", {"id": "s"}, "r") is None  # vcn_id missing -> no broken link
    assert console_link("region", {}, None) is None


# ----------------------------------------------------------------- driver
class FakeClient(OCIClient):
    """OCIClient with the SDK replaced by an in-memory table."""

    def __init__(self, settings: OCISettings, table: dict, errors: dict | None = None) -> None:
        super().__init__(settings, signer=None)
        self.table, self.errors, self.calls = table, errors or {}, []
        self.lock = threading.Lock()

    def list_all(self, client_cls, region, method, *args, **kwargs):  # noqa: ANN001
        key = (method, region, args[0] if args else kwargs.get("compartment_id"))
        with self.lock:
            self.calls.append(key)
        if key in self.errors:
            raise self.errors[key]
        return [dict(x) for x in self.table.get(key, [])]

    def get(self, client_cls, region, method, *args, **kwargs):  # noqa: ANN001
        if method == "list_region_subscriptions":
            return [
                {"region_name": "us-ashburn-1", "region_key": "IAD", "status": "READY", "is_home_region": True},
                {"region_name": "sa-bogota-1", "region_key": "BOG", "status": "READY", "is_home_region": False},
                {"region_name": "eu-x-1", "region_key": "X", "status": "IN_PROGRESS", "is_home_region": False},
            ]
        if method == "get_tenancy":
            return {"id": TENANCY, "name": "acme", "freeform_tags": {}, "defined_tags": {}}
        if method == "get_namespace":
            return "ns"
        if method == "get_node_pool":
            return {"id": args[0], "lifecycle_state": "ACTIVE", "nodes": [{"id": "i1"}]}
        if method == "get_bucket":
            return {"id": f"bucket-{args[1]}", "name": args[1], "namespace": args[0]}
        raise AssertionError(method)


def _service_error(status: int) -> oci.exceptions.ServiceError:
    return oci.exceptions.ServiceError(status, "NotAuthorizedOrNotFound", {}, "nope")


def _collect(client: FakeClient, kind: str, selector: Any = None) -> list[dict]:
    async def go() -> list[dict]:
        out: list[dict] = []
        async for batch in fetch_kind(client, kind, selector):
            out.extend(batch)
        return out

    return asyncio.run(go())


def _client(table: dict, errors: dict | None = None, **cfg: Any) -> FakeClient:
    settings = OCISettings.from_integration_config(base_cfg(**cfg))
    return FakeClient(settings, table, errors)


def _with_compartments(table: dict) -> dict:
    table[("list_compartments", "us-ashburn-1", TENANCY)] = [
        {"id": "a", "name": "a", "compartment_id": TENANCY, "lifecycle_state": "ACTIVE"}
    ]
    return table


def test_instances_fan_out_filters_terminated_and_enriches() -> None:
    table = _with_compartments({
        ("list_instances", "us-ashburn-1", "a"): [
            {"id": "i1", "lifecycle_state": "RUNNING", "compartment_id": "a"},
            {"id": "i2", "lifecycle_state": "TERMINATED", "compartment_id": "a"},
        ],
        ("list_instances", "sa-bogota-1", TENANCY): [{"id": "i3", "lifecycle_state": "STOPPED"}],
    })
    items = _collect(_client(table), "compute-instance")
    assert {i["id"]: i["__region"] for i in items} == {"i1": "us-ashburn-1", "i3": "sa-bogota-1"}
    assert items[0]["__link"].startswith("https://cloud.oracle.com/compute/instances/")
    selector = SimpleNamespace(include_inactive=True, regions=None)
    assert len(_collect(_client(table), "compute-instance", selector)) == 3


def test_region_override_and_unsubscribed_regions() -> None:
    table = _with_compartments({})
    client = _client(table, regions=["sa-bogota-1", "eu-x-1"])
    _collect(client, "vcn")
    assert {region for (method, region, _) in client.calls if method == "list_vcns"} == {"sa-bogota-1"}
    selector = SimpleNamespace(regions=["us-ashburn-1"], include_inactive=False)
    client = _client(table)
    _collect(client, "vcn", selector)
    assert {region for (method, region, _) in client.calls if method == "list_vcns"} == {"us-ashburn-1"}


def test_not_authorized_compartment_is_skipped_but_others_continue() -> None:
    table = _with_compartments({("list_vcns", "us-ashburn-1", TENANCY): [{"id": "v1"}]})
    errors = {("list_vcns", "us-ashburn-1", "a"): _service_error(404)}
    items = _collect(_client(table, errors, regions=["us-ashburn-1"]), "vcn")
    assert [i["id"] for i in items] == ["v1"]


def test_server_errors_fail_the_resync_to_protect_port_from_deletes() -> None:
    table = _with_compartments({})
    errors = {("list_vcns", "us-ashburn-1", "a"): _service_error(500)}
    with pytest.raises(oci.exceptions.ServiceError):
        _collect(_client(table, errors, regions=["us-ashburn-1"]), "vcn")


def test_node_pools_are_enriched_with_nodes_unless_disabled() -> None:
    table = _with_compartments({("list_node_pools", "us-ashburn-1", "a"): [{"id": "np1", "lifecycle_state": "ACTIVE"}]})
    items = _collect(_client(table, regions=["us-ashburn-1"]), "oke-node-pool")
    assert items[0]["nodes"] == [{"id": "i1"}]
    selector = SimpleNamespace(include_nodes=False, include_inactive=False, regions=None)
    items = _collect(_client(table, regions=["us-ashburn-1"]), "oke-node-pool", selector)
    assert "nodes" not in items[0]


def test_buckets_use_namespace_and_full_bucket() -> None:
    table = _with_compartments({("list_buckets", "us-ashburn-1", "ns"): []})

    class BucketClient(FakeClient):
        def list_all(self, client_cls, region, method, *args, **kwargs):  # noqa: ANN001
            if method == "list_buckets":
                namespace, compartment = args
                assert namespace == "ns"
                return [{"name": f"b-{compartment}"}] if compartment == "a" else []
            return super().list_all(client_cls, region, method, *args, **kwargs)

    settings = OCISettings.from_integration_config(base_cfg(regions=["us-ashburn-1"]))
    items = _collect(BucketClient(settings, table), "bucket")
    assert items == [
        {**items[0], "id": "bucket-b-a", "name": "b-a", "namespace": "ns"}
    ]
    assert items[0]["__link"] == "https://cloud.oracle.com/object-storage/buckets/ns/b-a/objects?region=us-ashburn-1"


def test_functions_iterate_applications() -> None:
    table = _with_compartments({
        ("list_applications", "us-ashburn-1", "a"): [{"id": "app1", "lifecycle_state": "ACTIVE"}],
        ("list_functions", "us-ashburn-1", "app1"): [{"id": "fn1", "application_id": "app1", "lifecycle_state": "ACTIVE"}],
    })
    items = _collect(_client(table, regions=["us-ashburn-1"]), "function")
    assert [i["id"] for i in items] == ["fn1"]


def test_regions_and_compartments_kinds() -> None:
    client = _client(_with_compartments({}), regions=["us-ashburn-1"])
    regions = _collect(client, "region")
    assert [r["region_name"] for r in regions] == ["us-ashburn-1"]
    comps = _collect(client, "compartment")
    assert {c["id"]: c["__isRoot"] for c in comps} == {TENANCY: True, "a": False}


def test_unknown_kind_yields_nothing() -> None:
    assert _collect(_client(_with_compartments({})), "nope") == []


def test_port_app_config_parses_with_custom_selectors() -> None:
    import yaml
    from pathlib import Path

    from integration import OCIPortAppConfig, OKENodePoolSelector, OCISelector

    raw = yaml.safe_load((Path(__file__).resolve().parents[1] / ".port/resources/port-app-config.yml").read_text())
    raw["resources"][0]["selector"]["regions"] = ["us-ashburn-1"]
    config = OCIPortAppConfig.parse_obj(raw)
    by_kind = {r.kind: r for r in config.resources}
    assert isinstance(by_kind["oke-node-pool"].selector, OKENodePoolSelector)
    assert by_kind["oke-node-pool"].selector.include_nodes is True
    assert isinstance(by_kind["vcn"].selector, OCISelector)
    assert by_kind["region"].selector.regions == ["us-ashburn-1"]
    assert len(config.resources) == len(ObjectKind)
