"""Create a dual-datacenter workshop leaf pair from one Nautobot Job form."""

import ipaddress

from django.contrib.contenttypes.models import ContentType
from django.db import transaction
from django.db.models import Q
from nautobot.apps.jobs import ChoiceVar, IntegerVar, Job, StringVar, register_jobs
from nautobot.dcim.models import Cable, Device, DeviceType, Interface, Location, Manufacturer
from nautobot.extras.models import CustomField, Role, Status
from nautobot.ipam.models import IPAddress, IPAddressToInterface, Namespace, Prefix


SITE_CHOICES = (("1", "Site 1"), ("2", "Site 2"))
EOS_TYPE_CHOICES = (("veos", "vEOS"), ("ceos", "cEOS"))

SITE_DATA = {
    "1": {
        "site_name": "Site 1",
        "spine1": "s1-spine1",
        "spine2": "s1-spine2",
    },
    "2": {
        "site_name": "Site 2",
        "spine1": "s2-spine1",
        "spine2": "s2-spine2",
    },
}

UPLINK_INTERFACE_NAMES = ("Ethernet2", "Ethernet3")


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


def format_custom_field_value(field_name, value, field_types):
    """Format a custom field value according to its configured Nautobot type."""
    field_type = field_types[field_name]
    if field_name == "avd_node_group" and field_type != "text":
        raise ValueError("Device custom field avd_node_group must be configured as Text.")
    if field_type == "text":
        return str(value)
    if field_type == "integer":
        return int(value)
    raise ValueError(
        f"Device custom field {field_name} must be Text or Integer; "
        f"it is configured as {field_type!r}."
    )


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
        description="Choose the site where the new leaf pair will be created.",
        default="1",
    )
    eos_type = ChoiceVar(
        choices=EOS_TYPE_CHOICES,
        label="EOS node type",
        description="Choose the node type used by this topology.",
        default="veos",
    )
    leaf1_name = StringVar(label="First leaf name")
    leaf2_name = StringVar(label="Second leaf name")
    leaf1_management_ip = StringVar(
        label="First leaf management IPv4",
        description="Include the prefix length, for example 192.168.0.14/24.",
    )
    leaf2_management_ip = StringVar(
        label="Second leaf management IPv4",
        description="Include the prefix length, for example 192.168.0.15/24.",
    )
    avd_node_group = StringVar(
        label="AVD node group",
        description="For example S1_RACK2 or S2_RACK2.",
    )
    leaf1_node_id = IntegerVar(label="First leaf AVD node ID")
    leaf2_node_id = IntegerVar(label="Second leaf AVD node ID")
    avd_bgp_as = IntegerVar(label="AVD BGP AS for this pair")
    leaf1_spine1_port = StringVar(
        label="Spine1 peer port for first leaf",
        default="Ethernet4",
    )
    leaf1_spine2_port = StringVar(
        label="Spine2 peer port for first leaf",
        default="Ethernet4",
    )
    leaf2_spine1_port = StringVar(
        label="Spine1 peer port for second leaf",
        default="Ethernet5",
    )
    leaf2_spine2_port = StringVar(
        label="Spine2 peer port for second leaf",
        default="Ethernet5",
    )
    mlag_interface_1 = StringVar(
        label="First MLAG peer-link interface",
        description=(
            "Created on both leaves and cabled between them; must match the selected "
            "site's AVD mlag_interfaces defaults."
        ),
        default="Ethernet1",
    )
    mlag_interface_2 = StringVar(
        label="Second MLAG peer-link interface",
        description=(
            "Created on both leaves and cabled between them; must match the selected "
            "site's AVD mlag_interfaces defaults."
        ),
        default="Ethernet6",
    )

    class Meta:
        name = "Create ATD Workshop Leaf Pair"
        description = (
            "Add a leaf pair to the selected site. Enter device names, management IPs, "
            "AVD identifiers, and spine peer ports; the Job creates and connects the "
            "required Nautobot records. Leaf uplinks use Ethernet2/Ethernet3. Enter the "
            "two MLAG peer-link interfaces in the form (defaults Ethernet1/Ethernet6)."
        )

    def run(
        self,
        site_number,
        eos_type,
        leaf1_name,
        leaf2_name,
        leaf1_management_ip,
        leaf2_management_ip,
        avd_node_group,
        leaf1_node_id,
        leaf2_node_id,
        avd_bgp_as,
        leaf1_spine1_port,
        leaf1_spine2_port,
        leaf2_spine1_port,
        leaf2_spine2_port,
        mlag_interface_1,
        mlag_interface_2,
    ):
        site_data = SITE_DATA[site_number]
        location = Location.objects.get(
            name=site_data["site_name"],
            parent__name="dual-datacenter",
        )
        status = Status.objects.get(name="Active")
        connected_status = Status.objects.get(name="Connected")
        namespace = Namespace.objects.get(name="Global")
        manufacturer, _ = Manufacturer.objects.get_or_create(name="Arista")
        model = "ATD vEOS Node" if eos_type == "veos" else "ATD cEOS Node"
        device_type, _ = DeviceType.objects.get_or_create(
            manufacturer=manufacturer,
            model=model,
            defaults={"u_height": 1, "is_full_depth": False},
        )
        role = Role.objects.get(name="ATD Network Device")

        device_content_type = ContentType.objects.get_for_model(Device)
        required_custom_fields = {"avd_node_group", "avd_node_id", "avd_bgp_as"}
        configured_custom_fields = dict(
            CustomField.objects.filter(content_types=device_content_type).values_list(
                "key", "type"
            )
        )
        missing_custom_fields = sorted(required_custom_fields - configured_custom_fields.keys())
        if missing_custom_fields:
            raise ValueError(
                "Create these Device custom fields before running the Job: "
                + ", ".join(missing_custom_fields)
            )
        management_interface_name = "Management0" if eos_type == "ceos" else "Management1"
        avd_node_group = avd_node_group.strip()
        if not leaf1_name.strip() or not leaf2_name.strip():
            raise ValueError("Enter a name for each leaf.")
        if leaf1_name.strip() == leaf2_name.strip():
            raise ValueError("Enter two different leaf names.")
        if not leaf1_management_ip.strip() or not leaf2_management_ip.strip():
            raise ValueError("Enter a management IPv4 address for each leaf.")
        try:
            mgmt_ip1 = ipaddress.ip_interface(leaf1_management_ip.strip())
            mgmt_ip2 = ipaddress.ip_interface(leaf2_management_ip.strip())
        except ValueError as error:
            raise ValueError("Enter each management IP with a valid IPv4 prefix length.") from error
        if mgmt_ip1.version != 4 or mgmt_ip2.version != 4:
            raise ValueError("Both management addresses must be IPv4.")
        if mgmt_ip1 == mgmt_ip2:
            raise ValueError("The two leaves must have different management IP addresses.")
        if not avd_node_group:
            raise ValueError("Enter an AVD node group.")
        if leaf1_node_id < 1 or leaf2_node_id < 1:
            raise ValueError("AVD node IDs must be positive integers.")
        if leaf1_node_id == leaf2_node_id:
            raise ValueError("The two leaves must have different AVD node IDs.")
        if avd_bgp_as < 1:
            raise ValueError("AVD BGP AS must be a positive integer.")
        custom_field_values = {
            "avd_node_group": format_custom_field_value(
                "avd_node_group", avd_node_group, configured_custom_fields
            ),
            "avd_bgp_as": format_custom_field_value(
                "avd_bgp_as", avd_bgp_as, configured_custom_fields
            ),
        }
        uplink_peer_ports = (
            leaf1_spine1_port.strip(),
            leaf1_spine2_port.strip(),
            leaf2_spine1_port.strip(),
            leaf2_spine2_port.strip(),
        )
        if any(not port for port in uplink_peer_ports):
            raise ValueError("Enter a peer interface for each uplink.")
        mlag_interfaces = (mlag_interface_1.strip(), mlag_interface_2.strip())
        if any(not interface_name for interface_name in mlag_interfaces):
            raise ValueError("Enter both MLAG peer-link interfaces.")
        if len(set(mlag_interfaces)) != len(mlag_interfaces):
            raise ValueError("Choose two different MLAG peer-link interfaces.")
        if set(mlag_interfaces) & set(UPLINK_INTERFACE_NAMES):
            raise ValueError(
                "MLAG peer-link interfaces must differ from Ethernet2/Ethernet3 uplinks."
            )

        leaves = [
            {
                "name": leaf1_name.strip(),
                "id": leaf1_node_id,
                "mgmt_ip": str(mgmt_ip1),
                "uplinks": (
                    ("Ethernet2", site_data["spine1"], leaf1_spine1_port.strip()),
                    ("Ethernet3", site_data["spine2"], leaf1_spine2_port.strip()),
                ),
            },
            {
                "name": leaf2_name.strip(),
                "id": leaf2_node_id,
                "mgmt_ip": str(mgmt_ip2),
                "uplinks": (
                    ("Ethernet2", site_data["spine1"], leaf2_spine1_port.strip()),
                    ("Ethernet3", site_data["spine2"], leaf2_spine2_port.strip()),
                ),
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
                device.custom_field_data.update(
                    {
                        **custom_field_values,
                        "avd_node_id": format_custom_field_value(
                            "avd_node_id", leaf["id"], configured_custom_fields
                        ),
                    }
                )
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
                for interface_name in (*UPLINK_INTERFACE_NAMES, *mlag_interfaces):
                    _, was_created = ensure_interface(device, interface_name, "other", status)
                    created_interfaces += int(was_created)

            cable_interface_content_type = ContentType.objects.get_for_model(Interface)
            for leaf in leaves:
                local_device = leaf_devices[leaf["name"]]
                for local_name, remote_name, remote_port in leaf["uplinks"]:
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

            leaf_a = leaf_devices[leaves[0]["name"]]
            leaf_b = leaf_devices[leaves[1]["name"]]
            for interface_name in mlag_interfaces:
                interface_a = Interface.objects.get(device=leaf_a, name=interface_name)
                interface_b = Interface.objects.get(device=leaf_b, name=interface_name)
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
