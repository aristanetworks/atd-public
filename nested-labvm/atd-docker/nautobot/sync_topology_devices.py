"""Import the active ATD topology into the local Nautobot instance.

This file is executed by ``nautobot-server nbshell`` so it can use Nautobot's
ORM and the dependencies already present in the Nautobot container.
"""

import ipaddress
import os
from pathlib import Path

import yaml
from django.contrib.contenttypes.models import ContentType
from django.db import transaction
from nautobot.dcim.models import (
    Device,
    DeviceType,
    Interface,
    Location,
    LocationType,
    Manufacturer,
)
from nautobot.extras.models import Role, Status, Tag
from nautobot.ipam.models import IPAddress, IPAddressToInterface, Namespace, Prefix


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


def ensure_location(topology, status, device_content_type):
    location_type, _ = LocationType.objects.get_or_create(
        name="ATD Lab",
        defaults={"nestable": False},
    )
    location_type.content_types.add(device_content_type)
    location, _ = Location.objects.get_or_create(
        name=topology,
        location_type=location_type,
        defaults={"status": status},
    )
    if location.status_id != status.id:
        location.status = status
        location.save(update_fields=["status"])
    return location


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
    nodes = load_topology_nodes(topology, eos_type)
    device_content_type = ContentType.objects.get_for_model(Device)
    interface_content_type = ContentType.objects.get_for_model(Interface)
    ip_content_type = ContentType.objects.get_for_model(IPAddress)
    prefix_content_type = ContentType.objects.get_for_model(Prefix)
    location_content_type = ContentType.objects.get_for_model(Location)
    status = ensure_status(
        [
            device_content_type,
            interface_content_type,
            ip_content_type,
            prefix_content_type,
            location_content_type,
        ]
    )
    network_role = ensure_role("ATD Network Device", device_content_type)
    host_role = ensure_role("ATD Host", device_content_type)
    location = ensure_location(topology, status, device_content_type)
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
    with transaction.atomic():
        for node in nodes:
            name = str(node["name"])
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
            device, was_created = Device.objects.get_or_create(
                name=name,
                location=location,
                defaults={
                    "device_type": device_type,
                    "role": role,
                    "status": status,
                },
            )
            if was_created:
                created += 1
            else:
                updated += 1
                device.device_type = device_type
                device.role = role
                device.status = status
                device.save(update_fields=["device_type", "role", "status"])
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

    print(
        f"ATD Nautobot sync for {topology}: {created} devices created, "
        f"{updated} devices updated from {len(nodes)} topology nodes."
    )


topology = os.environ.get("ATD_TOPOLOGY", "")
eos_type = os.environ.get("ATD_EOS_TYPE", "veos")
if not topology:
    raise ValueError("ATD_TOPOLOGY was not provided")
sync_devices(topology, eos_type)
