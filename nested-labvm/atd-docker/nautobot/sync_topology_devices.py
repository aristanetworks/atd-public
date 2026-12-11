"""Import the active ATD topology into the local Nautobot instance.

This file is executed by ``nautobot-server nbshell`` so it can use Nautobot's
ORM and the dependencies already present in the Nautobot container.
"""

import ipaddress
import os
import re
from pathlib import Path

import yaml
from django.contrib.contenttypes.models import ContentType
from django.db import transaction
from nautobot.dcim.models import (
    Cable,
    Device,
    DeviceType,
    Interface,
    Location,
    LocationType,
    Manufacturer,
)
from nautobot.extras.models import Job, Role, Status, Tag
from nautobot.ipam.models import IPAddress, IPAddressToInterface, Namespace, Prefix, VLAN


SUPPORTED_TOPOLOGIES = {"campus", "dual-datacenter", "unified"}
TOPOLOGY_ROOT = Path("/opt/atd/topologies")
ACTIVE_STATUS = "Active"
DEVICE_TAG = "ATD topology managed"


def read_yaml(path):
    with path.open(encoding="utf-8") as stream:
        return yaml.safe_load(stream) or {}


def named_nodes(node_rows):
    """Normalize ceos_build and topo_build node lists into name/data pairs."""
    normalized = {}
    for row in node_rows or []:
        if not isinstance(row, dict):
            continue
        if "name" in row:
            name = str(row["name"])
            attributes = {key: value for key, value in row.items() if key != "name"}
        elif len(row) == 1:
            name, attributes = next(iter(row.items()))
            if not isinstance(attributes, dict):
                continue
        else:
            continue
        normalized[name] = attributes
    return normalized


def load_topology_nodes(topology, eos_type):
    if topology not in SUPPORTED_TOPOLOGIES:
        raise ValueError(f"Unsupported topology for Nautobot sync: {topology}")

    topology_dir = TOPOLOGY_ROOT / topology
    metadata_path = topology_dir / "ceos_build.yml"
    metadata_nodes = {}
    if metadata_path.is_file():
        metadata_nodes = named_nodes(read_yaml(metadata_path).get("nodes", []))

    build_name = "ceos_build.yml" if eos_type.lower() == "ceos" else "topo_build.yml"
    build_path = topology_dir / build_name
    if not build_path.is_file():
        raise FileNotFoundError(f"Topology manifest not found: {build_path}")

    manifest_nodes = named_nodes(read_yaml(build_path).get("nodes", []))
    if not manifest_nodes:
        raise ValueError(f"No topology nodes found in {build_path}")

    result = []
    for name, attributes in manifest_nodes.items():
        merged = dict(metadata_nodes.get(name, {}))
        merged.update(attributes)
        result.append({"name": name, **merged})
    return result


def load_topology_links(topology, eos_type):
    """Return normalized device/interface endpoint pairs from the topology manifest."""
    build_name = "ceos_build.yml" if eos_type.lower() == "ceos" else "topo_build.yml"
    manifest = read_yaml(TOPOLOGY_ROOT / topology / build_name)
    links = []

    # cEOS manifests describe each physical link once at the top level.
    for link in manifest.get("links", []) or []:
        if not isinstance(link, list) or len(link) != 2:
            continue
        endpoints = []
        for endpoint in link:
            if not isinstance(endpoint, list) or len(endpoint) != 2:
                endpoints = []
                break
            endpoints.append((str(endpoint[0]), normalize_interface_name(endpoint[1])))
        if len(endpoints) == 2:
            links.append(tuple(endpoints))

    # vEOS manifests describe each link from both neighboring devices.
    if not links:
        nodes = named_nodes(manifest.get("nodes", []))
        seen = set()
        for name, attributes in nodes.items():
            for neighbor in attributes.get("neighbors", []) or []:
                if not isinstance(neighbor, dict):
                    continue
                remote_name = neighbor.get("neighborDevice")
                local_port = neighbor.get("port")
                remote_port = neighbor.get("neighborPort")
                if not remote_name or not local_port or not remote_port:
                    continue
                endpoints = (
                    (str(name), normalize_interface_name(local_port)),
                    (str(remote_name), normalize_interface_name(remote_port)),
                )
                link_key = frozenset(endpoints)
                if link_key not in seen:
                    seen.add(link_key)
                    links.append(endpoints)

    return links


def normalize_interface_name(value):
    """Normalize short cEOS interface names (et1) to Nautobot's EOS form."""
    name = str(value).strip()
    return re.sub(r"^et(?=\d)", "Ethernet", name, flags=re.IGNORECASE)


def ensure_status(content_types):
    status, _ = Status.objects.get_or_create(
        name=ACTIVE_STATUS,
        defaults={"color": "4caf50"},
    )
    status.content_types.add(*content_types)
    return status


def ensure_role(name, content_type):
    role, _ = Role.objects.get_or_create(
        name=name,
        defaults={"color": "2196f3"},
    )
    role.content_types.add(content_type)
    return role


def ensure_location_type(device_content_type, vlan_content_type):
    location_type, _ = LocationType.objects.get_or_create(
        name="ATD Lab",
        defaults={"nestable": False},
    )
    changed_fields = []
    if not location_type.nestable:
        location_type.nestable = True
        changed_fields.append("nestable")
    if changed_fields:
        location_type.save(update_fields=changed_fields)
    location_type.content_types.add(device_content_type, vlan_content_type)
    return location_type


def ensure_location(topology, status, location_type, parent=None):
    location, _ = Location.objects.get_or_create(
        name=topology,
        location_type=location_type,
        parent=parent,
        defaults={"status": status},
    )
    if location.status_id != status.id:
        location.status = status
        location.save(update_fields=["status"])
    return location


def ensure_topology_locations(topology, status, location_type):
    root = ensure_location(topology, status, location_type)
    locations = {root}
    site_locations = {}
    if topology in {"dual-datacenter", "unified"}:
        for site_number in (1, 2):
            site_location = ensure_location(
                f"Site {site_number}",
                status,
                location_type,
                parent=root,
            )
            site_locations[str(site_number)] = site_location
            locations.add(site_location)
    return root, locations, site_locations


def location_for_device(topology, name, root_location, site_locations):
    if topology in {"dual-datacenter", "unified"}:
        match = re.match(r"^s([12])-", name)
        if match:
            return site_locations[match.group(1)]
    return root_location


def is_workshop_excluded_device(topology, name):
    return topology in {"dual-datacenter", "unified"} and bool(
        re.fullmatch(r"s[12]-leaf[34]", name)
    )


def ensure_device_type(manufacturer_name, model):
    manufacturer, _ = Manufacturer.objects.get_or_create(
        name=manufacturer_name,
    )
    device_type, _ = DeviceType.objects.get_or_create(
        manufacturer=manufacturer,
        model=model,
        defaults={
            "u_height": 1,
            "is_full_depth": False,
        },
    )
    return device_type


def normalize_management_ip(value):
    if not value:
        return None
    value = str(value).strip()
    if "/" not in value:
        value = f"{value}/24"
    return str(ipaddress.ip_interface(value))


def ensure_management_prefix(namespace, address, status):
    network = ipaddress.ip_interface(address).network
    prefix, _ = Prefix.objects.get_or_create(
        prefix=str(network),
        namespace=namespace,
        defaults={"status": status, "type": "network"},
    )
    return prefix


def sync_devices(topology, eos_type):
    nodes = [
        node
        for node in load_topology_nodes(topology, eos_type)
        if not is_workshop_excluded_device(topology, str(node["name"]))
    ]
    links = load_topology_links(topology, eos_type)
    node_names = {str(node["name"]) for node in nodes}
    # Keep a topology link when either endpoint is managed. That creates an
    # unconnected interface stub on seeded devices for links to workshop-excluded
    # nodes, so users can cable the new device in Nautobot later.
    links = [
        link for link in links if link[0][0] in node_names or link[1][0] in node_names
    ]
    device_content_type = ContentType.objects.get_for_model(Device)
    interface_content_type = ContentType.objects.get_for_model(Interface)
    cable_content_type = ContentType.objects.get_for_model(Cable)
    ip_content_type = ContentType.objects.get_for_model(IPAddress)
    prefix_content_type = ContentType.objects.get_for_model(Prefix)
    location_content_type = ContentType.objects.get_for_model(Location)
    vlan_content_type = ContentType.objects.get_for_model(VLAN)
    status = ensure_status(
        [
            device_content_type,
            interface_content_type,
            cable_content_type,
            ip_content_type,
            prefix_content_type,
            location_content_type,
            vlan_content_type,
        ]
    )
    connected_status, _ = Status.objects.get_or_create(
        name="Connected",
        defaults={"color": "4caf50"},
    )
    connected_status.content_types.add(cable_content_type)
    network_role = ensure_role("ATD Network Device", device_content_type)
    host_role = ensure_role("ATD Host", device_content_type)
    location_type = ensure_location_type(device_content_type, vlan_content_type)
    root_location, topology_locations, site_locations = ensure_topology_locations(
        topology,
        status,
        location_type,
    )
    tag, _ = Tag.objects.get_or_create(
        name=DEVICE_TAG,
    )
    tag.content_types.add(device_content_type)
    namespace, _ = Namespace.objects.get_or_create(
        name="Global",
        defaults={"description": "Global ATD management address space"},
    )

    created = 0
    updated = 0
    devices_by_name = {}
    with transaction.atomic():
        for node in nodes:
            name = str(node["name"])
            device_location = location_for_device(
                topology,
                name,
                root_location,
                site_locations,
            )
            is_network_device = bool(node.get("cv_manage", True))
            if is_network_device:
                manufacturer = "Arista"
                model = "ATD cEOS Node" if eos_type.lower() == "ceos" else "ATD vEOS Node"
                interface_name = "Management0" if eos_type.lower() == "ceos" else "Management1"
                role = network_role
            else:
                manufacturer = "ATD"
                model = "ATD Host"
                interface_name = "eth0"
                role = host_role

            device_type = ensure_device_type(manufacturer, model)
            device = (
                Device.objects.filter(name=name, location__in=topology_locations)
                .order_by("id")
                .first()
            )
            if device is None:
                device = Device(
                    name=name,
                    location=device_location,
                    device_type=device_type,
                    role=role,
                    status=status,
                )
                device.validated_save()
                created += 1
            else:
                updated += 1
                device.location = device_location
                device.device_type = device_type
                device.role = role
                device.status = status
                device.validated_save()
            devices_by_name[name] = device
            device.tags.add(tag)

            mac_address = node.get("mac")
            if not mac_address and not node.get("ip_addr"):
                continue
            interface, _ = Interface.objects.get_or_create(
                device=device,
                name=interface_name,
                defaults={"type": "virtual", "status": status},
            )
            if interface.status_id != status.id:
                interface.status = status
            if mac_address:
                interface.mac_address = str(mac_address).lower()
            interface.save()

            address = normalize_management_ip(node.get("ip_addr"))
            if not address:
                continue
            ensure_management_prefix(namespace, address, status)
            ip_address, _ = IPAddress.objects.get_or_create(
                address=address,
                namespace=namespace,
                defaults={"status": status, "type": "host"},
            )
            conflicting_assignment = (
                IPAddressToInterface.objects.filter(ip_address=ip_address)
                .exclude(interface=interface)
                .select_related("interface__device", "vm_interface__virtual_machine")
                .first()
            )
            if conflicting_assignment:
                if conflicting_assignment.interface_id:
                    assigned_to = (
                        f"{conflicting_assignment.interface.device.name}:"
                        f"{conflicting_assignment.interface.name}"
                    )
                else:
                    assigned_to = (
                        f"{conflicting_assignment.vm_interface.virtual_machine.name}:"
                        f"{conflicting_assignment.vm_interface.name}"
                    )
                raise ValueError(
                    f"Management IP {address} is already assigned to {assigned_to}"
                )
            assignment = IPAddressToInterface.objects.filter(
                ip_address=ip_address,
                interface=interface,
            ).first()
            if assignment is None:
                interface.add_ip_addresses(ip_address, is_primary=True)
            elif not assignment.is_primary:
                assignment.is_primary = True
                assignment.validated_save()
            if device.primary_ip4_id != ip_address.id:
                device.primary_ip4 = ip_address
                device.save(update_fields=["primary_ip4"])

        interfaces_by_endpoint = {}
        interfaces_created = 0
        for device_name, interface_name in sorted(
            {
                endpoint
                for link in links
                for endpoint in link
                if endpoint[0] in node_names
            }
        ):
            device = devices_by_name[device_name]
            interface, was_created = Interface.objects.get_or_create(
                device=device,
                name=interface_name,
                defaults={"type": "other", "status": status},
            )
            if was_created:
                interfaces_created += 1
            if interface.status_id != status.id:
                interface.status = status
                interface.save(update_fields=["status"])
            interfaces_by_endpoint[(device_name, interface_name)] = interface

        cables_created = 0
        for endpoint_a, endpoint_b in links:
            if endpoint_a[0] not in devices_by_name or endpoint_b[0] not in devices_by_name:
                continue
            interface_a = interfaces_by_endpoint[endpoint_a]
            interface_b = interfaces_by_endpoint[endpoint_b]
            existing_cable = Cable.objects.filter(
                termination_a_type=interface_content_type,
                termination_a_id=interface_a.id,
                termination_b_type=interface_content_type,
                termination_b_id=interface_b.id,
            ).first() or Cable.objects.filter(
                termination_a_type=interface_content_type,
                termination_a_id=interface_b.id,
                termination_b_type=interface_content_type,
                termination_b_id=interface_a.id,
            ).first()
            if existing_cable:
                continue
            Cable(
                termination_a_type=interface_content_type,
                termination_a_id=interface_a.id,
                termination_b_type=interface_content_type,
                termination_b_id=interface_b.id,
                status=connected_status,
                type="other",
            ).validated_save()
            cables_created += 1

    print(
        f"ATD Nautobot sync for {topology}: {created} devices created, "
        f"{updated} devices updated from {len(nodes)} topology nodes; "
        f"{interfaces_created} data interfaces and {cables_created} cables created."
    )


def enable_workshop_leaf_pair_job(topology):
    """Enable the workshop Job in fresh dual-datacenter Nautobot databases."""
    if topology != "dual-datacenter":
        return
    jobs = Job.objects.filter(name="Create ATD Workshop Leaf Pair")
    if not jobs.exists():
        print(
            "ATD workshop leaf-pair Job has not been synchronized yet; "
            "it remains disabled."
        )
        return
    for job in jobs:
        if not job.enabled:
            job.enabled = True
            job.save(update_fields=["enabled"])
            print(f"Enabled Nautobot Job: {job.name}")


topology = os.environ.get("ATD_TOPOLOGY", "")
eos_type = os.environ.get("ATD_EOS_TYPE", "veos")
if not topology:
    raise ValueError("ATD_TOPOLOGY was not provided")
sync_devices(topology, eos_type)
enable_workshop_leaf_pair_job(topology)
