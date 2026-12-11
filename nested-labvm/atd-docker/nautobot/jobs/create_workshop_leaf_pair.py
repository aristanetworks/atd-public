"""Create a dual-datacenter workshop leaf pair from one Nautobot Job form."""

import ipaddress

from django.contrib.contenttypes.models import ContentType
from django.db import transaction
from django.db.models import Q
from nautobot.apps.jobs import ChoiceVar, Job, register_jobs
from nautobot.dcim.models import Cable, Device, DeviceType, Interface, Location, Manufacturer
from nautobot.extras.models import CustomField, Role, Status
from nautobot.ipam.models import IPAddress, IPAddressToInterface, Namespace, Prefix


SITE_CHOICES = (("1", "Site 1"), ("2", "Site 2"))
EOS_TYPE_CHOICES = (("veos", "vEOS"), ("ceos", "cEOS"))

SITE_DATA = {
    "1": {
        "site_name": "Site 1",
        "prefix": "s1",
        "node_group": "S1_RACK2",
        "bgp_as": 65102,
        "leaf3_ip": "192.168.0.14/24",
        "leaf4_ip": "192.168.0.15/24",
    },
    "2": {
        "site_name": "Site 2",
        "prefix": "s2",
        "node_group": "S2_RACK2",
        "bgp_as": 65202,
        "leaf3_ip": "192.168.0.24/24",
        "leaf4_ip": "192.168.0.25/24",
    },
}

DATA_INTERFACE_NAMES = ("Ethernet1", "Ethernet2", "Ethernet3", "Ethernet4", "Ethernet6")


def ensure_interface(device, name, interface_type, status):
    interface, created = Interface.objects.get_or_create(
        device=device,
        name=name,
        defaults={"type": interface_type, "status": status},
    )
    changed_fields = []
    if interface.type != interface_type:
        interface.type = interface_type
        changed_fields.append("type")
    if interface.status_id != status.id:
        interface.status = status
        changed_fields.append("status")
    if changed_fields:
        interface.validated_save()
    return interface, created


def ensure_device(site, name, device_type, role, status):
    device = Device.objects.filter(name=name).first()
    created = device is None
    if created:
        device = Device(
            name=name,
            location=site,
            device_type=device_type,
            role=role,
            status=status,
        )
    else:
        if device.location_id != site.id:
            raise ValueError(f"Device {name} already exists at a different location.")
        device.device_type = device_type
        device.role = role
        device.status = status
    device.validated_save()
    return device, created


def ensure_management_address(device, interface, address, namespace, status):
    ip_interface = ipaddress.ip_interface(address)
    prefix, _ = Prefix.objects.get_or_create(
        prefix=str(ip_interface.network),
        namespace=namespace,
        defaults={"status": status, "type": "network"},
    )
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
            owner = (
                f"{conflicting_assignment.interface.device.name}:"
                f"{conflicting_assignment.interface.name}"
            )
        else:
            owner = (
                f"{conflicting_assignment.vm_interface.virtual_machine.name}:"
                f"{conflicting_assignment.vm_interface.name}"
            )
        raise ValueError(f"Management IP {address} is already assigned to {owner}.")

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
        device.validated_save()
    return ip_address, prefix


def ensure_cable(interface_a, interface_b, status, interface_content_type):
    existing = Cable.objects.filter(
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
    if existing:
        return False

    occupied = Cable.objects.filter(
        Q(termination_a_type=interface_content_type, termination_a_id=interface_a.id)
        | Q(termination_b_type=interface_content_type, termination_b_id=interface_a.id)
        | Q(termination_a_type=interface_content_type, termination_a_id=interface_b.id)
        | Q(termination_b_type=interface_content_type, termination_b_id=interface_b.id)
    ).first()
    if occupied:
        raise ValueError(
            f"Cannot connect {interface_a.device.name} {interface_a.name} to "
            f"{interface_b.device.name} {interface_b.name}; one endpoint already has a cable."
        )
    Cable(
        termination_a_type=interface_content_type,
        termination_a_id=interface_a.id,
        termination_b_type=interface_content_type,
        termination_b_id=interface_b.id,
        status=status,
        type="other",
    ).validated_save()
    return True


class CreateWorkshopLeafPair(Job):
    site_number = ChoiceVar(
        choices=SITE_CHOICES,
        label="Data center site",
        description="Choose which site's leaf3/leaf4 pair to add.",
        default="1",
    )
    eos_type = ChoiceVar(
        choices=EOS_TYPE_CHOICES,
        label="EOS node type",
        description="Choose the node type used by this topology.",
        default="veos",
    )

    class Meta:
        name = "Create ATD Workshop Leaf Pair"
        description = (
            "Add a leaf pair to the selected site, configure management and data "
            "interfaces, set primary IP addresses, and create the required cables."
        )

    def run(self, site_number, eos_type):
        site_data = SITE_DATA[site_number]
        prefix = site_data["prefix"]
        location = Location.objects.get(
            name=site_data["site_name"],
            parent__name="dual-datacenter",
        )
        status = Status.objects.get(name="Active")
        connected_status = Status.objects.get(name="Connected")
        namespace = Namespace.objects.get(name="Global")
        manufacturer = Manufacturer.objects.get(name="Arista")
        model = "ATD vEOS Node" if eos_type == "veos" else "ATD cEOS Node"
        device_type = DeviceType.objects.get(manufacturer=manufacturer, model=model)
        role = Role.objects.get(name="ATD Network Device")

        device_content_type = ContentType.objects.get_for_model(Device)
        required_custom_fields = {"avd_node_group", "avd_node_id", "avd_bgp_as"}
        configured_custom_fields = set(
            CustomField.objects.filter(content_types=device_content_type).values_list(
                "key", flat=True
            )
        )
        missing_custom_fields = sorted(required_custom_fields - configured_custom_fields)
        if missing_custom_fields:
            raise ValueError(
                "Create these Device custom fields before running the Job: "
                + ", ".join(missing_custom_fields)
            )

        management_interface_name = "Management0" if eos_type == "ceos" else "Management1"
        leaves = [
            {
                "name": f"{prefix}-leaf3",
                "id": 3,
                "mgmt_ip": site_data["leaf3_ip"],
                "uplinks": (
                    ("Ethernet2", f"{prefix}-spine1", "Ethernet4"),
                    ("Ethernet3", f"{prefix}-spine2", "Ethernet4"),
                ),
                "host_link": ("Ethernet4", f"{prefix}-host2", "Ethernet1"),
            },
            {
                "name": f"{prefix}-leaf4",
                "id": 4,
                "mgmt_ip": site_data["leaf4_ip"],
                "uplinks": (
                    ("Ethernet2", f"{prefix}-spine1", "Ethernet5"),
                    ("Ethernet3", f"{prefix}-spine2", "Ethernet5"),
                ),
                "host_link": ("Ethernet4", f"{prefix}-host2", "Ethernet2"),
            },
        ]

        created_devices = []
        created_interfaces = 0
        created_cables = 0
        with transaction.atomic():
            leaf_devices = {}
            for leaf in leaves:
                device, created = ensure_device(location, leaf["name"], device_type, role, status)
                if created:
                    created_devices.append(device.name)
                device.custom_field_data = {
                    **(device.custom_field_data or {}),
                    "avd_node_group": site_data["node_group"],
                    "avd_node_id": leaf["id"],
                    "avd_bgp_as": site_data["bgp_as"],
                }
                device.validated_save()
                leaf_devices[leaf["name"]] = device

                management_interface, was_created = ensure_interface(
                    device,
                    management_interface_name,
                    "virtual",
                    status,
                )
                created_interfaces += int(was_created)
                ensure_management_address(
                    device,
                    management_interface,
                    leaf["mgmt_ip"],
                    namespace,
                    status,
                )
                for interface_name in DATA_INTERFACE_NAMES:
                    _, was_created = ensure_interface(device, interface_name, "other", status)
                    created_interfaces += int(was_created)

            cable_interface_content_type = ContentType.objects.get_for_model(Interface)
            for leaf in leaves:
                local_device = leaf_devices[leaf["name"]]
                for local_name, remote_name, remote_port in leaf["uplinks"] + (leaf["host_link"],):
                    remote_device = Device.objects.get(name=remote_name)
                    remote_interface, was_created = ensure_interface(
                        remote_device,
                        remote_port,
                        "other",
                        status,
                    )
                    created_interfaces += int(was_created)
                    local_interface = Interface.objects.get(device=local_device, name=local_name)
                    created_cables += int(
                        ensure_cable(
                            local_interface,
                            remote_interface,
                            connected_status,
                            cable_interface_content_type,
                        )
                    )

            leaf3 = leaf_devices[f"{prefix}-leaf3"]
            leaf4 = leaf_devices[f"{prefix}-leaf4"]
            for interface_name in ("Ethernet1", "Ethernet6"):
                interface_a = Interface.objects.get(device=leaf3, name=interface_name)
                interface_b = Interface.objects.get(device=leaf4, name=interface_name)
                created_cables += int(
                    ensure_cable(
                        interface_a,
                        interface_b,
                        connected_status,
                        cable_interface_content_type,
                    )
                )

        self.logger.info(
            "Site %s: leaf pair ready. Created %s device(s), %s interface(s), "
            "and %s cable(s). Management IPs are assigned and set as primary.",
            site_data["site_name"],
            len(created_devices),
            created_interfaces,
            created_cables,
        )
        self.logger.info(
            "Next, run make nautobot-export-devices from the nautobot-workshop repository."
        )


register_jobs(CreateWorkshopLeafPair)
