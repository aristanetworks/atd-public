#!/usr/bin/env python3
"""Export workshop leaf devices from Nautobot into the AVD fabric files."""

import re
import sys
import textwrap
from ipaddress import ip_interface
from pathlib import Path

import yaml

from nautobot_network_services import NautobotAPI, find_topology_sites, relation_id


REPO_ROOT = Path(__file__).resolve().parents[1]
SITE_FILES = {
    "Site 1": {
        "fabric": REPO_ROOT / "sites/site_1/group_vars/SITE1_FABRIC.yml",
        "inventory": REPO_ROOT / "sites/site_1/inventory.yml",
        "group_prefix": "S1_",
    },
    "Site 2": {
        "fabric": REPO_ROOT / "sites/site_2/group_vars/SITE2_FABRIC.yml",
        "inventory": REPO_ROOT / "sites/site_2/inventory.yml",
        "group_prefix": "S2_",
    },
}
DEVICE_FIELDS = ("avd_node_group", "avd_node_id", "avd_bgp_as")
FABRIC_BEGIN = "    # BEGIN NAUTOBOT MANAGED NODE GROUPS"
FABRIC_END = "    # END NAUTOBOT MANAGED NODE GROUPS"
INVENTORY_BEGIN = "            # BEGIN NAUTOBOT MANAGED DEVICES"
INVENTORY_END = "            # END NAUTOBOT MANAGED DEVICES"


def read_yaml(path):
    with path.open(encoding="utf-8") as stream:
        return yaml.safe_load(stream) or {}


def marked_block(text, begin_marker, end_marker, path):
    pattern = re.compile(
        rf"(?m)^(?P<indent>[ \t]*){re.escape(begin_marker.strip())}\r?\n"
        rf"(?P<body>.*?)^(?P=indent){re.escape(end_marker.strip())}(?=\r?$)",
        re.DOTALL,
    )
    matches = list(pattern.finditer(text))
    if len(matches) != 1:
        raise ValueError(
            f"Expected one managed block in {path}; found {len(matches)}. "
            f"Add {begin_marker.strip()} and {end_marker.strip()} on separate lines."
        )
    return matches[0]


def replace_marked_block(path, begin_marker, end_marker, rendered_body):
    text = path.read_text(encoding="utf-8")
    match = marked_block(text, begin_marker, end_marker, path)
    indent = match.group("indent")
    body = "\n".join(f"{indent}{line}" for line in rendered_body.splitlines())
    replacement = (
        f"{indent}{begin_marker.strip()}\n"
        f"{body + chr(10) if body else ''}"
        f"{indent}{end_marker.strip()}"
    )
    path.write_text(f"{text[:match.start()]}{replacement}{text[match.end():]}", encoding="utf-8")


def yaml_rows(value):
    if isinstance(value, dict):
        return [{"name": name, **(attributes or {})} for name, attributes in value.items()]
    return [item for item in (value or []) if isinstance(item, dict)]


def parse_managed_yaml(text, begin_marker, end_marker, path):
    match = marked_block(text, begin_marker, end_marker, path)
    body = match.group("body")
    entries = yaml.safe_load(textwrap.dedent(body)) if body.strip() else []
    return entries or []


def as_int(value, field_name, device_name):
    try:
        if isinstance(value, bool):
            raise ValueError
        parsed = int(value)
    except (TypeError, ValueError) as error:
        raise ValueError(
            f"Device {device_name} must have an integer {field_name} custom field; "
            f"received {value!r}."
        ) from error
    if parsed < 1:
        raise ValueError(f"Device {device_name} must have a positive {field_name} value.")
    return parsed


def primary_ipv4_address(api, device):
    """Resolve a device's primary IP from Nautobot's nested or linked API fields."""
    device_name = str(device.get("name", "unknown device"))
    primary_ip = device.get("primary_ip4")
    if primary_ip in (None, ""):
        device_id = relation_id(device.get("id"))
        if device_id:
            details = api.request("GET", f"dcim/devices/{device_id}/")
            primary_ip = details.get("primary_ip4")

    address = None
    ip_id = ""
    if isinstance(primary_ip, dict):
        address = primary_ip.get("address")
        display = primary_ip.get("display")
        if not address and display:
            address = str(display).split(" (", 1)[0].strip()
        ip_id = relation_id(primary_ip.get("id") or primary_ip.get("url"))
    elif primary_ip:
        primary_value = str(primary_ip).strip()
        try:
            parsed = ip_interface(primary_value)
        except ValueError:
            ip_id = relation_id(primary_value)
        else:
            if parsed.version != 4:
                raise ValueError(f"Device {device_name} primary_ip4 is not an IPv4 address.")
            return str(parsed)

    if not address and ip_id:
        ip_details = api.request("GET", f"ipam/ip-addresses/{ip_id}/")
        address = ip_details.get("address")

    if not address:
        api_fields = ", ".join(sorted(device.keys())) or "none"
        raise ValueError(
            f"Device {device_name} shows a primary IPv4 address in Nautobot, but the API "
            f"did not return its address (device fields: {api_fields})."
        )
    try:
        parsed = ip_interface(str(address).split(" (", 1)[0].strip())
    except ValueError as error:
        raise ValueError(
            f"Device {device_name} has an invalid primary IPv4 address {address!r}."
        ) from error
    if parsed.version != 4:
        raise ValueError(f"Device {device_name} primary_ip4 is not an IPv4 address.")
    return str(parsed)


def device_candidates(api, sites):
    devices = api.get_all("dcim/devices/")
    candidates = {site_name: [] for site_name in SITE_FILES}
    site_ids = {
        name: relation_id(site.get("id"))
        for name, site in sites.items()
        if name in SITE_FILES
    }
    for device in devices:
        location_id = relation_id(device.get("location"))
        site_name = next(
            (name for name, site_id in site_ids.items() if location_id == site_id),
            None,
        )
        if not site_name:
            continue
        custom_fields = device.get("custom_fields") or {}
        values = {key: custom_fields.get(key) for key in DEVICE_FIELDS}
        if not any(value not in (None, "") for value in values.values()):
            continue
        missing = [key for key, value in values.items() if value in (None, "")]
        if missing:
            raise ValueError(
                f"Device {device.get('name')} has an incomplete AVD mapping; "
                f"set these custom fields: {', '.join(missing)}."
            )
        name = str(device.get("name", ""))
        group_name = str(values["avd_node_group"]).strip()
        if not name or not group_name:
            raise ValueError("Every exported device needs a name and AVD node group.")
        prefix = SITE_FILES[site_name]["group_prefix"]
        if not group_name.startswith(prefix):
            raise ValueError(
                f"Device {name} is in {site_name} but avd_node_group {group_name!r} "
                f"must start with {prefix!r}."
            )
        primary_ip = primary_ipv4_address(api, device)
        candidates[site_name].append(
            {
                "name": name,
                "node_group": group_name,
                "node_id": as_int(values["avd_node_id"], "avd_node_id", name),
                "bgp_as": as_int(values["avd_bgp_as"], "avd_bgp_as", name),
                "mgmt_ip": str(primary_ip),
            }
        )
    return candidates


def interface_records(api, devices):
    """Fetch relevant interfaces and associate them with cables and device names."""
    records = {}
    for device in devices:
        device_id = relation_id(device.get("id"))
        device_name = str(device.get("name", ""))
        interfaces = api.get_all("dcim/interfaces/", {"device_id": device_id})
        for interface in interfaces:
            interface_id = relation_id(interface.get("id"))
            if not interface_id:
                continue
            row = {
                "id": interface_id,
                "device": device_name,
                "name": str(interface.get("name", "")),
                "cable_id": relation_id(interface.get("cable")),
                "connected_endpoint": interface.get("connected_endpoint"),
            }
            records[interface_id] = row
    return records


def cable_endpoint_id(value):
    if isinstance(value, dict):
        for key in ("object_id", "interface_id", "id"):
            if value.get(key):
                return relation_id(value[key])
    return relation_id(value)


def endpoints_from_cable(cable):
    endpoints = []
    for side in ("a", "b"):
        value = cable.get(f"termination_{side}")
        if value is None:
            value = cable.get(f"{side}_terminations")
        if isinstance(value, list):
            value = value[0] if value else None
        if value is None and cable.get(f"termination_{side}_id"):
            value = cable[f"termination_{side}_id"]
        endpoints.append(cable_endpoint_id(value) if value is not None else "")
    if all(endpoints):
        return tuple(endpoints)
    return None


def cable_pairs(api, interface_map):
    pairs_by_cable = {}
    for interface in interface_map.values():
        cable_id = interface["cable_id"]
        if cable_id:
            pairs_by_cable.setdefault(cable_id, []).append(interface)
    pairs = []
    for cable_id, endpoints in pairs_by_cable.items():
        if len(endpoints) == 2:
            pairs.append(tuple(endpoints))

    # Some Nautobot API versions expose cable references only on Cable records.
    for cable in api.get_all("dcim/cables/"):
        endpoint_ids = endpoints_from_cable(cable)
        if not endpoint_ids or any(endpoint_id not in interface_map for endpoint_id in endpoint_ids):
            continue
        pair = tuple(interface_map[endpoint_id] for endpoint_id in endpoint_ids)
        if not any(
            {item["id"] for item in existing} == {item["id"] for item in pair}
            for existing in pairs
        ):
            pairs.append(pair)

    # Interface serializers may include the connected interface even when the cable
    # identifier is omitted. Resolve it by its Nautobot interface ID when possible.
    for interface in interface_map.values():
        endpoint = interface.get("connected_endpoint")
        endpoint_id = cable_endpoint_id(endpoint)
        if endpoint_id in interface_map:
            pair = (interface, interface_map[endpoint_id])
            if not any(
                {item["id"] for item in existing} == {item["id"] for item in pair}
                for existing in pairs
            ):
                pairs.append(pair)
    return pairs


def uplink_mapping(node, fabric, all_pairs):
    leaf_defaults = (fabric.get("l3leaf") or {}).get("defaults") or {}
    uplink_switches = [str(value) for value in leaf_defaults.get("uplink_switches", [])]
    uplink_interfaces = [str(value) for value in leaf_defaults.get("uplink_interfaces", [])]
    if not uplink_switches or len(uplink_switches) != len(uplink_interfaces):
        raise ValueError(
            f"{node['name']}: the AVD l3leaf defaults must define matching "
            "uplink_switches and uplink_interfaces lists."
        )

    switch_ports = []
    connected_pairs = []
    for expected_local, switch_name in zip(uplink_interfaces, uplink_switches):
        matches = []
        for endpoint_a, endpoint_b in all_pairs:
            if endpoint_a["device"] == node["name"] and endpoint_b["device"] == switch_name:
                matches.append((endpoint_a, endpoint_b))
            elif endpoint_b["device"] == node["name"] and endpoint_a["device"] == switch_name:
                matches.append((endpoint_b, endpoint_a))
        if len(matches) != 1:
            raise ValueError(
                f"{node['name']}: expected one Nautobot cable from {expected_local} "
                f"to {switch_name}; found {len(matches)}. Create the interface and cable "
                "in Nautobot, then rerun the export."
            )
        local, remote = matches[0]
        if local["name"] != expected_local:
            raise ValueError(
                f"{node['name']}: AVD expects {expected_local} to connect to {switch_name}, "
                f"but Nautobot connects {local['name']} to {remote['name']}."
            )
        switch_ports.append(remote["name"])
        connected_pairs.append({local["id"], remote["id"]})

    unexpected = [
        pair
        for pair in all_pairs
        if any(endpoint["device"] == node["name"] for endpoint in pair)
        and {endpoint["id"] for endpoint in pair} not in connected_pairs
        and any(endpoint["device"] in uplink_switches for endpoint in pair)
    ]
    if unexpected:
        raise ValueError(
            f"{node['name']}: Nautobot has additional cables to an AVD uplink switch; "
            "remove or correct the unexpected cable before exporting."
        )
    return switch_ports


def managed_node_groups(path):
    text = path.read_text(encoding="utf-8")
    return parse_managed_yaml(text, FABRIC_BEGIN, FABRIC_END, path)


def site_node_groups(site_name, nodes, device_records, all_pairs):
    config = SITE_FILES[site_name]
    fabric_path = config["fabric"]
    fabric = read_yaml(fabric_path)
    base_groups = yaml_rows((fabric.get("l3leaf") or {}).get("node_groups", []))
    prior_managed = managed_node_groups(fabric_path)
    prior_managed_names = {str(group.get("group")) for group in prior_managed}
    existing_names = {str(group.get("group")) for group in base_groups} - prior_managed_names
    existing_ids = {
        int(node["id"])
        for group in base_groups
        if str(group.get("group")) not in prior_managed_names
        for node in group.get("nodes", []) or []
        if isinstance(node, dict) and node.get("id") is not None
    }

    api_devices_by_name = {str(device.get("name")): device for device in device_records}
    uplinks = (fabric.get("l3leaf") or {}).get("defaults", {}).get("uplink_switches", [])
    for switch_name in uplinks:
        if switch_name not in api_devices_by_name:
            raise ValueError(
                f"{site_name}: AVD uplink switch {switch_name} is missing from Nautobot."
            )

    grouped = {}
    candidate_ids = [node["node_id"] for node in nodes]
    if len(set(candidate_ids)) != len(candidate_ids):
        raise ValueError(f"{site_name}: Nautobot devices have duplicate AVD node IDs.")
    conflicting_ids = sorted(set(candidate_ids) & existing_ids)
    if conflicting_ids:
        raise ValueError(
            f"{site_name}: AVD node ID(s) {', '.join(map(str, conflicting_ids))} "
            "already exist in another node group."
        )
    for node in nodes:
        if node["node_group"] in existing_names:
            raise ValueError(
                f"{node['name']}: AVD node group {node['node_group']!r} already exists "
                "outside the Nautobot-managed block. Choose a new group name."
            )
        node["uplink_switch_interfaces"] = uplink_mapping(
            node,
            fabric,
            all_pairs,
        )
        grouped.setdefault(node["node_group"], []).append(node)

    rendered_groups = []
    for group_name, members in sorted(grouped.items()):
        if len(members) != 2:
            raise ValueError(
                f"AVD node group {group_name} must contain exactly two Nautobot devices; "
                f"found {len(members)}. Add both leaves in the pair before exporting."
            )
        bgp_values = {member["bgp_as"] for member in members}
        node_ids = [member["node_id"] for member in members]
        if len(bgp_values) != 1:
            raise ValueError(f"Devices in AVD node group {group_name} have different AVD BGP AS values.")
        if len(set(node_ids)) != len(node_ids):
            raise ValueError(f"Devices in AVD node group {group_name} have duplicate AVD node IDs.")
        mlag_interfaces = [
            str(value)
            for value in (fabric.get("l3leaf") or {}).get("defaults", {}).get(
                "mlag_interfaces", []
            )
        ]
        if not mlag_interfaces:
            raise ValueError(f"{site_name}: AVD l3leaf defaults have no mlag_interfaces list.")
        member_names = {member["name"] for member in members}
        for mlag_interface in mlag_interfaces:
            linked = any(
                {endpoint["device"] for endpoint in pair} == member_names
                and {endpoint["name"] for endpoint in pair} == {mlag_interface}
                for pair in all_pairs
            )
            if not linked:
                raise ValueError(
                    f"AVD node group {group_name} needs a Nautobot cable connecting "
                    f"{mlag_interface} on its two member devices."
                )
        rendered_groups.append(
            {
                "group": group_name,
                "bgp_as": next(iter(bgp_values)),
                "nodes": [
                    {
                        "name": member["name"],
                        "id": member["node_id"],
                        "mgmt_ip": member["mgmt_ip"],
                        "uplink_switch_interfaces": member["uplink_switch_interfaces"],
                    }
                    for member in sorted(members, key=lambda item: item["node_id"])
                ],
            }
        )
    return rendered_groups


def export_devices(api):
    sites = find_topology_sites(api)
    candidates = device_candidates(api, sites)
    api_devices = api.get_all("dcim/devices/")
    devices_by_name = {str(device.get("name")): device for device in api_devices}
    relevant_devices = {node["name"] for nodes in candidates.values() for node in nodes}
    fabric_docs = {site: read_yaml(config["fabric"]) for site, config in SITE_FILES.items()}
    for site_name, nodes in candidates.items():
        defaults = (fabric_docs[site_name].get("l3leaf") or {}).get("defaults") or {}
        relevant_devices.update(str(name) for name in defaults.get("uplink_switches", []))
    missing = sorted(name for name in relevant_devices if name not in devices_by_name)
    if missing:
        raise ValueError(f"Required devices are missing from Nautobot: {', '.join(missing)}.")

    interface_map = interface_records(
        api,
        [devices_by_name[name] for name in sorted(relevant_devices)],
    )
    cable_pairs_cache = cable_pairs(api, interface_map)

    plans = {}
    for site_name, config in SITE_FILES.items():
        site_nodes = candidates[site_name]
        plans[site_name] = site_node_groups(
            site_name,
            site_nodes,
            api_devices,
            cable_pairs_cache,
        )

    for site_name, config in SITE_FILES.items():
        fabric_path = config["fabric"]
        entries = plans[site_name]
        rendered = yaml.safe_dump(
            entries,
            default_flow_style=False,
            sort_keys=False,
            allow_unicode=True,
        ).rstrip() if entries else ""
        replace_marked_block(fabric_path, FABRIC_BEGIN, FABRIC_END, rendered)

        inventory_names = sorted(node["name"] for node in candidates[site_name])
        inventory_body = "\n".join(f"{name}:" for name in inventory_names)
        replace_marked_block(
            config["inventory"],
            INVENTORY_BEGIN,
            INVENTORY_END,
            inventory_body,
        )
        print(
            f"{site_name}: exported {len(inventory_names)} Nautobot device(s) "
            "with their AVD uplink mappings."
        )


def main():
    if len(sys.argv) != 2 or sys.argv[1] != "export":
        raise SystemExit("Usage: nautobot_devices.py export")
    export_devices(NautobotAPI())


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, RuntimeError, KeyError, TypeError) as error:
        raise SystemExit(f"Nautobot device export failed: {error}") from error
