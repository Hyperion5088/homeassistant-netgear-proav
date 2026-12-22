"""MAC-matched wired observations; never import ordinary client devices."""

from __future__ import annotations

import re

from homeassistant.components.sensor import SensorEntity
from homeassistant.core import callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.entity import DeviceInfo, EntityCategory
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import (
    CONF_CLIENT_DISCOVERY,
    CONF_IGNORE_UPLINK_PORTS,
    CONF_IGNORED_PORTS,
    DOMAIN,
)
from .helpers import is_lag_port, lag_member_ports, link_up, port_label, switch_name

NETWORK_MARKERS = (
    "switch",
    "router",
    "gateway",
    "bridge",
    "m4250",
    "m4300",
    "m4350",
    "m4500",
    "access point",
    "ubiquiti",
    "unifi",
)


def valid_identifiers(identifiers):
    """Read only string pairs, tolerating malformed external registry records."""
    return {
        tuple(identifier)
        for identifier in identifiers
        if isinstance(identifier, (tuple, list))
        and len(identifier) == 2
        and all(isinstance(value, str) for value in identifier)
    }


def infrastructure_macs(hass):
    """Known switch/router/AP identities from the existing HA registry."""
    if dr.DATA_REGISTRY not in hass.data:
        return set()
    registry = dr.async_get(hass)
    devices = (
        list(registry.devices)
        if hasattr(registry, "async_get_devices")
        else list(registry.devices.values())
    )
    return {
        mac
        for device in devices
        if any(
            domain in {"netgear_proav", "unifi_network_infrastructure"}
            for domain, _ in valid_identifiers(device.identifiers)
        )
        for kind, value in device.connections
        if kind == "mac" and (mac := normalize_mac(value)) is not None
    }


def normalize_mac(value):
    if not isinstance(value, str):
        return None
    compact = re.sub(r"[:.\-]", "", value).lower()
    if re.fullmatch(r"[0-9a-f]{12}", compact) is None:
        return None
    return ":".join(compact[index : index + 2] for index in range(0, 12, 2))


def observations(data, options, known_infrastructure=frozenset()):
    """Match learned FDB entries, using neighbors only to identify uplinks."""
    if not options.get(CONF_CLIENT_DISCOVERY, True) or not data.fdb_available:
        return {}
    if options.get(CONF_IGNORE_UPLINK_PORTS, True) and not data.neighbors_available:
        return {}
    manual = {
        part.strip().lower()
        for part in options.get(CONF_IGNORED_PORTS, "").split(",")
        if part.strip()
    }
    uplinks = set()
    for config in data.discovery_lags:
        uplinks.update(str(member).lower() for member in lag_member_ports(config))
    for row in data.neighbors:
        description = " ".join(
            str(row.get(key, "")) for key in ("hostName", "systemDescription")
        ).lower()
        if (
            any(marker in description for marker in NETWORK_MARKERS)
            or normalize_mac(row.get("hostMacAddress")) in known_infrastructure
        ):
            uplinks.add(str(row.get("portNum")))
    result, conflicts = {}, set()
    for row in data.fdb_entries:
        if row.get("entryType") != 1:
            continue
        mac = normalize_mac(row.get("mac"))
        raw_port = row.get("interface")
        if mac is None or not str(raw_port).isdigit() or int(raw_port) <= 0:
            continue
        port_id = int(raw_port)
        port = data.ports.get(port_id)
        if port is None:
            continue  # Do not guess physical ports from an unmapped index.
        label = port_label(port, port_id)
        if str(port_id) in manual or label.lower() in manual:
            continue
        # LAG membership is not a physical attachment. Ignore aggregates too.
        config = data.port_configs.get(port_id, {})
        lag = config.get("lagId") or port.get("lagId")
        if options.get(CONF_IGNORE_UPLINK_PORTS, True) and (
            str(port_id) in uplinks
            or label.lower() in uplinks
            or lag not in (None, 0, "0", "", "none")
            or is_lag_port(port, port_id, data.lag_configs)
        ):
            continue
        state = data.port_states.get(port_id, {}).get(
            "linkState", port.get("linkState")
        )
        if link_up(state) is False:
            continue
        detail = {
            "mac": mac,
            "port": label,
            "port_id": port_id,
            "vlan": row.get("vlanId"),
            "source": "ConfigAgent fdbs",
        }
        if mac in result and result[mac]["port_id"] != port_id:
            conflicts.add(mac)
        if mac in result and result[mac]["vlan"] != detail["vlan"]:
            detail["vlan"] = None  # Port remains known; VLAN is ambiguous.
        result[mac] = detail
    return {mac: value for mac, value in result.items() if mac not in conflicts}


def match_observation(connections, records):
    macs = {
        normalize_mac(value)
        for kind, value in connections
        if kind == dr.CONNECTION_NETWORK_MAC
    }
    matches = macs & records.keys()
    return records[next(iter(matches))] if len(matches) == 1 else None


@callback
def async_setup_discovery(hass, entry, coordinator, async_add_entities):
    """Add observed switch and port entities to existing HA devices only."""
    registry = dr.async_get(hass)
    known = set()

    @callback
    def discover(event=None):
        if event is not None and event.data.get("action") == "remove":
            known.discard(event.data["device_id"])
        records = observations(
            coordinator.data, entry.options, infrastructure_macs(hass)
        )
        devices = (
            registry.async_get_devices(connections={("mac", mac) for mac in records})
            if hasattr(registry, "async_get_devices")
            else list(registry.devices.values())
        )
        entities = []
        for device in devices:
            if device.id in known or device.disabled_by is not None:
                continue
            if any(
                domain == DOMAIN
                for domain, _ in valid_identifiers(device.identifiers)
            ):
                continue
            if match_observation(device.connections, records) is None:
                continue
            known.add(device.id)
            entities.extend(
                NetgearClientSensor(coordinator, entry, device, key)
                for key in ("switch", "port")
            )
        if entities:
            async_add_entities(entities)

    discover()
    entry.async_on_unload(coordinator.async_add_listener(discover))
    entry.async_on_unload(
        hass.bus.async_listen(dr.EVENT_DEVICE_REGISTRY_UPDATED, discover)
    )


class NetgearClientSensor(CoordinatorEntity, SensorEntity):
    """A source-specific wired observation, not a claim of direct attachment."""

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:ethernet"

    def __init__(self, coordinator, entry, device, key):
        super().__init__(coordinator)
        self.entry, self.device_id, self.key = entry, device.id, key
        self.device_entry = device
        self._attr_name = f"Observed {key} ({entry.title})"
        self._attr_unique_id = f"{entry.entry_id}_{device.id}_client_{key}"
        self._attr_device_info = (
            None
            if hasattr(dr.async_get(coordinator.hass), "async_get_devices")
            else DeviceInfo(
                identifiers=valid_identifiers(device.identifiers),
                connections=device.connections,
            )
        )

    @property
    def observation(self):
        device = dr.async_get(self.coordinator.hass).async_get(self.device_id)
        if device is None or device.disabled_by is not None:
            return None
        return match_observation(
            device.connections,
            observations(
                self.coordinator.data,
                self.entry.options,
                infrastructure_macs(self.coordinator.hass),
            ),
        )

    @property
    def available(self):
        return (
            super().available
            and not self.coordinator.polling_paused
            and self.observation is not None
        )

    @property
    def native_value(self):
        if (record := self.observation) is None:
            return None
        return (
            (switch_name(self.coordinator.data.device_info) or self.entry.title)
            if self.key == "switch"
            else record["port"]
        )

    @property
    def extra_state_attributes(self):
        return {
            **(self.observation or {}),
            "attachment": "observed path",
            "switch_entry_id": self.entry.entry_id,
        }
