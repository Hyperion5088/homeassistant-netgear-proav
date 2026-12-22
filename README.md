# NETGEAR Pro AV Switch for Home Assistant

Home Assistant integration for NETGEAR Pro AV switches using the local AVUI REST API.

This repository is the HACS integration. The companion dashboard card is [`netgear-proav-switch-card`](https://github.com/Hyperion5088/homeassistant-netgear-proav-switch-card).

[![Add this repository to HACS](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=Hyperion5088&repository=homeassistant-netgear-proav&category=integration)

## Status

Beta. This V1.0 development release is designed to expose switch infrastructure state without creating Home Assistant network-client trackers. Guarded write controls are optional and off by default for new switches; enable only the control families you intend to use.

Current scope:

- switch inventory, firmware, uptime, CPU, memory, temperature, and PoE budget sensors
- one binary sensor per physical port, with link state as the state
- port attributes for admin state, speed, profile, VLAN/PVID, STP, multicast subscriber summaries, traffic, LLDP, PoE/fiber details, and description suggestions
- LAG pseudo-ports are exposed only when the switch reports member ports for that LAG
- one PoE power sensor per PoE-capable port, with delivery/status details as attributes
- switch-level LLDP neighbor summary
- fan speed sensors and a fan mode select for Off, Quiet, and Cool
- guarded port admin, admin bounce, PoE enable, and PoE reset controls
- guarded switch reboot and Save Config controls
- port config protection locks with LLDP/metadata-based critical-port detection and timed temporary unlocks
- diagnostic polling controls and sensors: Full Poll, Pause Polling, Last Poll, and disabled-by-default Polls Last Minute
- switch-level System Port Descriptions diagnostic sensor with current descriptions and LLDP-derived suggestions
- switch-level manual port description target/input/apply controls
- selected VLAN membership summary sensors
- SSDP and mDNS discovery prompts when the switch advertises a matching M4250/M4300/M4350/M4500 service
- subnet scanning from the config flow for known management ranges where multicast discovery is not visible
- config flow and options flow
- diagnostics with credentials redacted

Not included yet:

- VLAN/profile changes
- firmware update, config restore, or factory reset actions
- verified stack handling on stacked M4300/M4350/M4500 switches

## Installation

### HACS

1. Use the button above, or add this repository to HACS manually:
   - Repository: `https://github.com/Hyperion5088/homeassistant-netgear-proav`
   - Category: `Integration`
2. Install `NETGEAR Pro AV Switch` from HACS.
3. Restart Home Assistant.
4. Add the integration from Settings > Devices & services.

### Manual

Copy `custom_components/netgear_proav` to your Home Assistant `custom_components` directory, restart Home Assistant, then add the integration from Settings > Devices & services.

### Related Repository

The optional Lovelace card is packaged separately as the [`netgear-proav-switch-card`](https://github.com/Hyperion5088/homeassistant-netgear-proav-switch-card) HACS dashboard/plugin repository. Add that repository to HACS as a dashboard/plugin repository, then add a card with `type: custom:netgear-proav-switch-card`.

## Configuration

Add a switch from Home Assistant:

1. Go to Settings > Devices & services.
2. Choose Add integration.
3. Search for `NETGEAR Pro AV Switch`.
4. Enter the switch host, AVUI username, password, REST API port, and VLAN IDs to poll.
   - Do not use the built-in `admin` account for the integration.
   - Create a separate switch user in the main NETGEAR web UI for Home Assistant to use.

The integration uses:

- `POST /api/v1/login`
- the returned `user.session` value in the `session` header
- status and guarded write endpoints under `/api/v1`
- `POST /api/v1/device_fan` when changing fan mode
- port admin, PoE, config-save, reboot, and description endpoints when the related controls are enabled

Use a dedicated switch API user. NETGEAR documents sessions as exclusive per user on some models. If you use NETGEAR Engage to manage switches, avoid using the built-in `admin` account for this integration because Engage also uses `admin` by default. Sharing the same account between Engage, browser sessions, and Home Assistant can interrupt active sessions and cause polling or controls to fail.

## Controls And Safety

Write actions are exposed as guarded controls. Port admin, admin bounce, PoE enable/reset, switch reboot, Save Config, fan mode, and description updates can be enabled from the config flow or options flow. Monitoring entities are created independently of those write-control options.

Operational entities use normal Home Assistant entity classification. Switch health, polling, fan speed, LLDP, and detail-heavy description summaries are diagnostic/debug entities. Protection locks, fan mode, Save Config, reboot confirmation, and description editing controls are configuration entities. Port admin, port bounce, PoE control, PoE reset, and reboot are control entities and remain behind explicit options.

Port config protection is stored in Home Assistant and is intended to reduce accidental changes on infrastructure ports. Critical ports are detected from LLDP and port metadata, can be temporarily unlocked for maintenance, and automatically re-lock after the configured timeout.

Use Pause Polling only when you need to log in to the vendor web UI with the same switch account used by this integration. The pause resumes automatically after the configured timeout. If you use a separate browser/Engage account, pausing is normally unnecessary.

## Notes

The integration currently assumes the AVUI API is available at `https://<switch>/api/v1` unless a different port is configured. SSL verification is optional because many switches use local or self-signed certificates.

## Discovery On Existing Home Assistant Devices

MAC-matched discovery adds **Observed switch (<switch name>)** and **Observed port (<switch name>)** diagnostic entities to existing, enabled HA devices. It never imports ordinary clients as new devices and creates no trackers. Matching uses explicit network MAC connections in the device registry, normalising colon, hyphen and dotted MAC formats. Infrastructure devices already provided by this integration are skipped.

Learned MAC entries come from the independently authenticated ConfigAgent HTTPS API: `POST /api/v1/login`, `GET /api/v1/device_info`, `GET /api/v1/fdbs`, and `POST /api/v1/logout` (normally port 8443). It uses the configured switch username/password with a separate bearer token; AVUI tokens are never reused. Exact model, serial and MAC must match the AVUI switch identity before forwarding-table data is accepted. Only learned entries (`entryType: 1`) drive device discovery; management, routing and static entries are excluded.

The current firmware returns `fdb_entries`; the documented older `fdb_stats` response is also supported. MAC, VLAN and numeric interface values are validated. Interface IDs must map to the current AVUI port inventory; unknown IDs are ignored. LLDP neighbor rows identify infrastructure links only and are not a substitute for the forwarding table. FDB and topology are refreshed on each normal poll. Failed FDB reads clear current observations while preserving infrastructure monitoring. Automatic uplink filtering fails closed if the current neighbor read is unavailable. Valid empty FDB responses are distinct from failures. Disabling client discovery stops FDB requests.

### Options

Setup and integration options include **Existing Device Discovery**:

- **Discover Existing Devices** enables read-only matching.
- **Ignore Uplink Ports** defaults to on. Ports with network-infrastructure neighbour descriptions or a known Netgear/UniFi infrastructure MAC are excluded. LAG interfaces and known LAG memberships are also excluded.
- **Additional Ignored Ports** always excludes the listed ports, even with automatic filtering off. Use comma-separated physical labels from the port data, for example `0/1,0/24`, or numeric API `portNum` IDs. This list belongs to the configured switch entry.

An uplink observation shows a path toward a downstream device. Filtering known uplinks reduces these matches, but an unknown downstream switch cannot always be identified. Entities therefore say **Observed** and include `attachment: observed path`, the matched MAC, source, port ID and VLAN when unambiguous. Conflicting ports or multiple matching interfaces are not selected. Port labels must be resolved from the current switch port inventory; unmapped indexes are ignored. Each configured switch provides its own source-specific observation entities, which can become unavailable when a device moves to another switch.

The forwarding-table API was verified read-only on the five online Homelab M4250/M4350 switches. Switch 22 is expected compatible by owner direction, but remains untested while intentionally offline. A MAC table reports reachability through an interface, not proof of direct physical attachment. UniFi can independently supply IP, DNS and wireless SSID/AP details on the same existing HA device.

### Forwarding API TLS

**Forwarding API Host** defaults to the AVUI host and **Forwarding API HTTPS Port** defaults to 8443. A certificate hostname can be supplied independently, for example when AVUI uses an IP address but the certificate uses DNS. HTTPS verification is mandatory and is independent of the older AVUI verification option.

For a publicly trusted certificate, leave the CA file and fingerprint empty. For an existing approved self-signed certificate, provide a PEM **CA Certificate File** on the HA host plus its **Certificate SHA256 Fingerprint**. Chain and expiry checks remain enabled; the exact fingerprint replaces hostname matching and is checked during TLS negotiation before credentials are sent. There is no unverified fallback, automatic certificate trust or SSH fallback. Missing/invalid certificate configuration disables FDB discovery while other monitoring remains available.

Keep site certificates outside the integration directory so HACS upgrades cannot replace them; for example `/config/netgear_proav_ca/`. No homelab addresses, certificate pins or credentials are embedded in reusable integration source. Both authentication sessions are closed when the entry unloads. No switch configuration, port, VLAN or power write is made by discovery.

Discovery tests use Home Assistant 2026.11.0 with synthetic switch responses and real HA device registries. They do not establish behaviour on a live switch or older HA versions.
