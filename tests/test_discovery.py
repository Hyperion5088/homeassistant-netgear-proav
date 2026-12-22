"""MAC matching, port filtering, freshness and existing-device association."""

from dataclasses import fields
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from homeassistant.config_entries import ConfigEntries, ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import frame

from custom_components.netgear_proav.api import NetgearProAvError
from custom_components.netgear_proav.config_flow import (
    _flatten_section_options,
    _options_schema,
)
from custom_components.netgear_proav.const import DOMAIN
from custom_components.netgear_proav.coordinator import (
    NetgearProAvCoordinator,
    NetgearProAvData,
)
from custom_components.netgear_proav.discovery import (
    async_setup_discovery,
    infrastructure_macs,
    match_observation,
    observations,
)

MAC = "aa:bb:cc:dd:ee:ff"


def entry(domain):
    return ConfigEntry(
        version=1,
        minor_version=1,
        domain=domain,
        title="Netgear Office",
        data={},
        options={},
        source="user",
        unique_id=None,
        discovery_keys={},
        subentries_data=None,
    )


def snapshot(rows=None):
    data = NetgearProAvData(**{field.name: {} for field in fields(NetgearProAvData)})
    data.neighbors = rows if rows is not None else [row()]
    data.neighbors_available = True
    data.fdb_available = True
    data.fdb_status = "available"
    data.fdb_entries = [
        {
            "mac": item.get("hostMacAddress"),
            "interface": item.get("portNum"),
            "vlanId": item.get("vlanId"),
            "entryType": 1,
        }
        for item in data.neighbors
        if item.get("source") != "lldp"
    ]
    data.discovery_lags = []
    data.device_info = {"name": "Office"}
    data.ports = {
        1: {"portNum": 1, "portName": "0/1", "linkState": 0},
        24: {"portNum": 24, "portName": "0/24", "linkState": 0},
    }
    return data


def row(port=1, **extra):
    return {
        "hostMacAddress": MAC,
        "portNum": port,
        "source": "mac",
        "vlanId": 10,
        **extra,
    }


def test_formats_and_ambiguous_interfaces():
    data = snapshot([row(hostMacAddress="AABB.CCDD.EEFF")])
    records = observations(data, {})
    assert records[MAC]["port"] == "0/1"
    assert match_observation({("mac", "AA-BB-CC-DD-EE-FF")}, records)["port_id"] == 1
    assert match_observation({("bluetooth", MAC)}, records) is None
    assert observations(snapshot([row(1), row(24)]), {}) == {}


@pytest.mark.parametrize(
    "options,expected",
    [
        ({}, True),
        ({"ignored_discovery_ports": "0/1"}, False),
        ({"ignored_discovery_ports": "1"}, False),
        ({"client_discovery": False}, False),
    ],
)
def test_explicit_port_exclusions(options, expected):
    assert bool(observations(snapshot(), options)) is expected


def test_infrastructure_and_lag_uplinks():
    data = snapshot(
        [
            row(24),
            row(
                24,
                hostMacAddress="00:11:22:33:44:55",
                source="lldp",
                systemDescription="NETGEAR M4250 Switch",
            ),
        ]
    )
    assert observations(data, {}) == {}
    assert MAC in observations(data, {"ignore_uplink_ports": False})
    hidden_name = snapshot(
        [row(24), row(24, hostMacAddress="00:11:22:33:44:55", source="lldp")]
    )
    assert observations(hidden_name, {}, {"00:11:22:33:44:55"}) == {}
    assert (
        observations(
            data, {"ignore_uplink_ports": False, "ignored_discovery_ports": "0/24"}
        )
        == {}
    )
    data = snapshot()
    data.discovery_lags = [{"groupId": 1, "members": ["0/1", "24"]}]
    assert observations(data, {}) == {}
    data.discovery_lags = []
    data.lag_configs = {1: {"portNum": 1}}
    assert observations(data, {}) == {}


def test_down_and_failed_data_do_not_produce_discovery():
    data = snapshot()
    data.neighbors_available = False
    assert observations(data, {}) == {}
    data.neighbors_available = True
    data.ports[1]["linkState"] = 1  # AVUI: 0 up, 1 down.
    assert observations(data, {}) == {}
    assert observations(snapshot([row(port=99)]), {}) == {}


def test_options_flattening_and_schema():
    submitted = {
        "client_discovery_settings": {
            "client_discovery": True,
            "ignore_uplink_ports": False,
            "ignored_discovery_ports": "0/1,24",
        }
    }
    assert _flatten_section_options(submitted)["ignored_discovery_ports"] == "0/1,24"
    schema = _options_schema({}, entry(DOMAIN))
    validated = schema({"connection_settings": {}, **submitted})
    assert not validated["client_discovery_settings"]["ignore_uplink_ports"]


@pytest.mark.asyncio
async def test_current_poll_replaces_moved_or_failed_neighbor_data(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    frame.async_setup(hass)
    client = SimpleNamespace(
        async_neighbors=AsyncMock(
            return_value={"lldpRemoteDevice": {"rows": [row(1)], "total": 1}}
        )
    )
    fdb = SimpleNamespace(
        async_get_entries=AsyncMock(
            return_value=[{"mac": MAC, "interface": 1, "vlanId": 10, "entryType": 1}]
        )
    )
    coordinator = NetgearProAvCoordinator(hass, client, [], 60, fdb_client=fdb)
    data = snapshot()
    await coordinator._async_refresh_neighbors(data)
    await coordinator._async_refresh_fdb(data)
    assert observations(data, {})[MAC]["port_id"] == 1
    client.async_neighbors.return_value = {
        "lldpRemoteDevice": {"rows": [row(24)], "total": 1}
    }
    await coordinator._async_refresh_neighbors(data)
    fdb.async_get_entries.return_value = [
        {"mac": MAC, "interface": 24, "vlanId": 10, "entryType": 1}
    ]
    await coordinator._async_refresh_fdb(data)
    assert observations(data, {})[MAC]["port_id"] == 24
    client.async_neighbors.return_value["lldpRemoteDevice"]["total"] = 100
    await coordinator._async_refresh_neighbors(data)
    assert not data.neighbors_available and observations(data, {}) == {}
    client.async_neighbors.side_effect = NetgearProAvError("unavailable")
    await coordinator._async_refresh_neighbors(data)
    assert not data.neighbors_available
    await hass.async_stop()


@pytest.mark.asyncio
async def test_attaches_only_existing_devices_and_becomes_unavailable(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    frame.async_setup(hass)
    hass.config_entries = ConfigEntries(hass, {})
    hass.config_entries._initialized.set()
    owner, integration = entry("test_owner"), entry(DOMAIN)
    hass.config_entries._entries[owner.entry_id] = owner
    hass.config_entries._entries[integration.entry_id] = integration
    dr.async_setup(hass)
    await dr.async_load(hass, load_empty=True)
    registry = dr.async_get(hass)
    existing = registry.async_get_or_create(
        config_entry_id=owner.entry_id,
        connections={("mac", MAC)},
        manufacturer="Original",
    )
    coordinator = NetgearProAvCoordinator(hass, SimpleNamespace(), [], 60)
    coordinator.async_set_updated_data(snapshot())
    added = []
    async_setup_discovery(hass, integration, coordinator, added.extend)
    assert len(added) == 2 and len(registry.devices) == 1
    assert all(sensor.device_entry.id == existing.id for sensor in added)
    assert {sensor.native_value for sensor in added} == {"Office", "0/1"}
    coordinator.async_set_updated_data(snapshot([]))
    assert not any(sensor.available for sensor in added)
    assert registry.async_get(existing.id).manufacturer == "Original"
    await integration._async_process_on_unload(hass)
    await hass.async_stop()


@pytest.mark.asyncio
async def test_malformed_identifiers_do_not_break_discovery(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    frame.async_setup(hass)
    hass.config_entries = ConfigEntries(hass, {})
    hass.config_entries._initialized.set()
    owner, integration = entry("test_owner"), entry(DOMAIN)
    hass.config_entries._entries[owner.entry_id] = owner
    hass.config_entries._entries[integration.entry_id] = integration
    dr.async_setup(hass)
    await dr.async_load(hass, load_empty=True)
    registry = dr.async_get(hass)
    matched = registry.async_get_or_create(
        config_entry_id=owner.entry_id, connections={("mac", MAC)}
    )
    unrelated = registry.async_get_or_create(
        config_entry_id=owner.entry_id, connections={("mac", "00:11:22:33:44:55")}
    )
    switch_mac = "00:11:22:33:44:66"
    infrastructure = registry.async_get_or_create(
        config_entry_id=integration.entry_id,
        connections={("mac", switch_mac)},
        identifiers={(DOMAIN, "switch")},
    )
    malformed = {("foreign", "value", "extra"), (DOMAIN, 123), "bad", ("short",)}
    # Simulate existing records from another integration without asking HA to
    # validate or repair them. Discovery must leave those records untouched.
    for device in (matched, unrelated, infrastructure):
        device.identifiers.update(malformed)
    before = {device.id: set(device.identifiers) for device in registry.devices}
    assert infrastructure_macs(hass) == {switch_mac}
    coordinator = NetgearProAvCoordinator(hass, SimpleNamespace(), [], 60)
    coordinator.async_set_updated_data(
        snapshot([row(), row(24, hostMacAddress=switch_mac)])
    )
    added = []
    async_setup_discovery(hass, integration, coordinator, added.extend)
    assert len(added) == 2
    assert all(sensor.device_entry.id == matched.id for sensor in added)
    assert {sensor.native_value for sensor in added} == {"Office", "0/1"}
    assert len(registry.devices) == 3
    assert {device.id: set(device.identifiers) for device in registry.devices} == before
    await integration._async_process_on_unload(hass)
    await hass.async_stop()


@pytest.mark.asyncio
async def test_fast_poll_refreshes_discovery_without_full_detail_poll(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    frame.async_setup(hass)
    data = snapshot()
    client = SimpleNamespace(
        async_ports_status=AsyncMock(
            return_value={"switchPortStatus": {"rows": list(data.ports.values())}}
        ),
        async_port_status=AsyncMock(
            return_value={"switchPortStatus": {"physical": []}}
        ),
        async_neighbors=AsyncMock(
            return_value={"lldpRemoteDevice": {"rows": [row(1)]}}
        ),
    )
    fdb = SimpleNamespace(
        async_get_entries=AsyncMock(
            return_value=[{"mac": MAC, "interface": 1, "vlanId": 10, "entryType": 1}]
        )
    )
    coordinator = NetgearProAvCoordinator(hass, client, [], 60, fdb_client=fdb)
    coordinator._async_fetch_full_data = AsyncMock(return_value=data)
    first = await coordinator._async_update_data()
    assert observations(first, {})[MAC]["port_id"] == 1
    client.async_neighbors.return_value = {"lldpRemoteDevice": {"rows": [row(24)]}}
    fdb.async_get_entries.return_value = [
        {"mac": MAC, "interface": 24, "vlanId": 10, "entryType": 1}
    ]
    second = await coordinator._async_update_data()
    assert observations(second, {})[MAC]["port_id"] == 24
    assert coordinator._async_fetch_full_data.await_count == 1
    client.async_neighbors.side_effect = NetgearProAvError("read failed")
    failed = await coordinator._async_update_data()
    assert not failed.neighbors_available and observations(failed, {}) == {}
    assert (
        failed.neighbors == second.neighbors
    )  # Preserve existing control-protection evidence.
    await hass.async_stop()


@pytest.mark.asyncio
async def test_fdb_failure_does_not_disable_infrastructure_or_retain_stale_mac(
    tmp_path,
):
    from custom_components.netgear_proav.fdb import NetgearFDBError

    hass = HomeAssistant(str(tmp_path))
    frame.async_setup(hass)
    fdb = SimpleNamespace(
        async_get_entries=AsyncMock(side_effect=NetgearFDBError("unavailable"))
    )
    coordinator = NetgearProAvCoordinator(
        hass, SimpleNamespace(), [], 60, fdb_client=fdb
    )
    data = snapshot()
    await coordinator._async_refresh_fdb(data)
    assert not data.fdb_available and data.fdb_status == "read_failed"
    assert data.fdb_entries == [] and observations(data, {}) == {}
    assert data.ports and data.neighbors_available
    coordinator.client_discovery_enabled = False
    fdb.async_get_entries.reset_mock()
    await coordinator._async_refresh_fdb(data)
    fdb.async_get_entries.assert_not_awaited()
    assert data.fdb_status == "disabled"
    await hass.async_stop()


def test_only_learned_fdb_drives_discovery_and_fresh_topology_is_required():
    data = snapshot()
    data.neighbors = []  # Ordinary clients need not advertise LLDP.
    assert observations(data, {})[MAC]["source"] == "ConfigAgent fdbs"
    data.fdb_entries[0]["entryType"] = 2
    assert observations(data, {}) == {}
    data.fdb_entries[0]["entryType"] = 1
    data.neighbors_available = False
    assert observations(data, {}) == {}
    assert MAC in observations(data, {"ignore_uplink_ports": False})


def test_forwarding_transport_options_persist_and_validate():
    import voluptuous as vol
    from custom_components.netgear_proav.config_flow import _fdb_options

    values = {
        "fdb_host": "switch.example.test",
        "fdb_port": 8443,
        "fdb_ca_file": "/config/switch.pem",
        "fdb_certificate_sha256": "AA:" * 31 + "AA",
    }
    schema = _options_schema({}, entry(DOMAIN))
    accepted = schema({"connection_settings": {}, "client_discovery_settings": values})
    stored = _fdb_options(_flatten_section_options(accepted))
    assert stored == {**values, "fdb_certificate_sha256": "aa" * 32}
    with pytest.raises(vol.Invalid):
        schema(
            {
                "connection_settings": {},
                "client_discovery_settings": {
                    "fdb_host": "https://switch.example.test/path"
                },
            }
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("logout_fails", [False, True])
async def test_optional_fdb_logout_cannot_break_unload(logout_fails):
    from unittest.mock import Mock
    from custom_components.netgear_proav import async_unload_entry
    from custom_components.netgear_proav.fdb import NetgearFDBError

    fdb = SimpleNamespace(
        async_logout=AsyncMock(
            side_effect=NetgearFDBError("unreachable") if logout_fails else None
        )
    )
    coordinator = SimpleNamespace(
        client=SimpleNamespace(async_logout=AsyncMock()),
        fdb_client=fdb,
        cancel_auto_protect_timers=Mock(),
        cancel_polling_pause_timer=Mock(),
    )
    integration = entry(DOMAIN)
    hass = SimpleNamespace(
        data={DOMAIN: {integration.entry_id: coordinator}},
        config_entries=SimpleNamespace(
            async_unload_platforms=AsyncMock(return_value=True)
        ),
    )
    assert await async_unload_entry(hass, integration)
    assert hass.data[DOMAIN] == {}
    coordinator.client.async_logout.assert_awaited_once()
    fdb.async_logout.assert_awaited_once()
