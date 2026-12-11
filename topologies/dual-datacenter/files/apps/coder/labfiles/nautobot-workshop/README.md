# Nautobot Network Services Workshop

The existing `SITE*_NETWORK_SERVICES.yml` files stay in place as the AVD source files.
The import playbook creates missing VLANs and SVI prefixes in Nautobot. It assigns both to
their topology locations and records the target AVD VRF on each VLAN using the
`avd_vrf_name` custom field. VRFs stay defined in the AVD files; the export playbook adds
VLANs to the matching VRF's marked SVI section.

The workshop has students add the AVD-specific custom fields to Nautobot, showing how
custom fields can represent data that Nautobot does not model natively.

This workshop is preloaded in the dual-datacenter topology at
`/project/labfiles/nautobot-workshop`; no Git clone is needed. Run the commands below from
that directory.

### 1. Add the AVD VRF custom field and import existing VLANs

No credential setup is needed in the ATD Coder environment. The helper uses Nautobot at
`http://atd-nbot-ui:8080/api`, logs in as `arista`, and reads the lab password from
`/etc/atd/ACCESS_INFO.yaml`. It uses a session cookie for API requests and does not print
or export the password. When running outside the standard ATD setup, set
`NAUTOBOT_USERNAME` and `NAUTOBOT_PASSWORD` in the process environment.

Before importing, create this Nautobot custom field:

- Key: `avd_vrf_name`
- Label: `AVD VRF Name`
- Type: Text
- Content type: `ipam | VLAN`

Then run:

```shell
make nautobot-import-services
```

This reads both site files together. It creates VLAN 10 (`Ten`) assigned to both Site 1 and
Site 2, with `avd_vrf_name` set to `OVERLAY`, and creates the `10.10.10.0/24` Prefix from
the AVD SVI gateway. The Prefix is linked to VLAN 10 and both sites. It does not create
Nautobot VRF records:
AVD generates device-specific RDs during config generation, while Nautobot requires one RD
on its VRF record. Keeping the existing AVD VRFs in the site files avoids inventing a value
that does not represent AVD's generated configuration.

The importer does not overwrite existing VLAN or Prefix settings. On reruns it fills a
missing `avd_vrf_name`, adds missing location assignments, and links an existing unassigned
Prefix to the matching VLAN. It reports conflicting VLAN IDs, non-empty VRF assignments,
or Prefix-to-VLAN links without changing those records.

If a new VLAN is later added directly to either AVD network-services file, rerun
`make nautobot-import-services`. It creates the missing VLAN or fills in missing AVD
associations while leaving existing VLAN settings intact.

### 2. Add the SVI gateway custom field

The export reads the virtual gateway from a VLAN custom field. If it isn’t already
configured in Nautobot, create a custom field with:

- Key: `avd_ip_address_virtual`
- Label: `AVD Virtual IP Address`
- Type: Text
- Content type: `ipam | VLAN`

The exporter defaults new SVIs to enabled. Optional custom fields `avd_svi_enabled`
(Boolean) and `avd_mtu` (Integer) can also be created if the workshop will use them.

### 3. Create shared VLAN 20

In Nautobot, add VLAN 20 with these values:

| Field | Value |
| --- | --- |
| Name | `Twenty` |
| VLAN ID | `20` |
| Locations | Site 1 and Site 2 |
| `avd_ip_address_virtual` | `10.20.20.1/24` |
| `avd_vrf_name` | `OVERLAY` |

This uses subnet `10.20.20.0/24`, following the existing VLAN 10 subnet `10.10.10.0/24`.

### 4. Create the site-specific VLANs

Create VLAN 30 for Site 1:

| Field | Value |
| --- | --- |
| Name | `Thirty` |
| VLAN ID | `30` |
| Locations | Site 1 |
| `avd_ip_address_virtual` | `10.30.30.1/24` |
| `avd_vrf_name` | `OVERLAY` |

Its subnet is `10.30.30.0/24`.

Create VLAN 40 for Site 2:

| Field | Value |
| --- | --- |
| Name | `Forty` |
| VLAN ID | `40` |
| Locations | Site 2 |
| `avd_ip_address_virtual` | `10.40.40.1/24` |
| `avd_vrf_name` | `OVERLAY` |

Its subnet is `10.40.40.0/24`.

### 5. Export the new VLANs into the existing AVD files

Run:

```shell
make nautobot-export-services
```

VLAN 20 will be added to both site files. VLAN 30 will be added only to Site 1, and VLAN
40 only to Site 2. The playbook refreshes only the marked SVI block for each selected VRF;
the existing tenant, VRFs, VLAN 10, comments, and other file content remain.

### Using multiple existing VRFs

Students select an existing VRF by setting `avd_vrf_name` on each Nautobot VLAN. The value
must match a VRF already defined in the corresponding site's network services file. Add one
managed marker pair inside each existing VRF's `svis` list, using its exact name. For
example, a VRF named `VOICE` uses:

```yaml
        svis:
          # BEGIN NAUTOBOT MANAGED SVIS: VOICE
          # END NAUTOBOT MANAGED SVIS: VOICE
```

The exporter rejects missing or unknown VRF names instead of silently placing the VLAN in
the wrong VRF. This workshop does not create new VRFs.

### 6. Prepare Nautobot to export new leaf devices

Create these custom fields on Nautobot devices (`dcim | Device`):

| Key | Label | Type |
| --- | --- | --- |
| `avd_node_group` | AVD Node Group | Text |
| `avd_node_id` | AVD Node ID | Integer |
| `avd_bgp_as` | AVD BGP AS | Integer |

The Job reads the configured custom field types. It accepts Text or Integer for the node ID
and BGP AS fields, so existing Text fields do not need to be recreated.

The device exporter uses Nautobot's device name and primary IPv4 address. It reads the
new leaf's uplink interfaces from Nautobot cables, ordering them according to the site's
existing `uplink_switches` and `uplink_interfaces` defaults. Each node group must contain
both leaves in its MLAG pair; the exporter also checks that the MLAG interfaces are cabled
between those devices.

### 7. Create a leaf pair with the Nautobot Job

Use the **Create ATD Workshop Leaf Pair** Job in Nautobot to add the pair, then continue
with the export in step 8. The Job creates the devices, management and data interfaces,
primary management IP assignments, spine uplinks, and MLAG cables. Field details and
example values are in the final section, **Using the leaf-pair Job**.

### 8. Export devices into the AVD fabric files

Run:

```shell
make nautobot-export-devices
```

The exporter writes new node groups into the marked section at the end of each site's
`*_FABRIC.yml` file and adds their names to the `SITE*_LEAFS` Ansible inventory group. It
generates `uplink_switch_interfaces` from the Nautobot cable endpoints. Node groups are
ordered by descending highest AVD node ID, so newer pairs with higher IDs appear first;
nodes within each pair remain in ascending ID order. Re-run the command after changing
the new devices, their AVD custom fields, or their cabling. The managed sections reflect
the current Nautobot devices that have all three AVD custom fields set.

### 9. Build both sites

Run the existing AVD builds:

```shell
make build-site-1
make build-site-2
```

## Using the leaf-pair Job

The Job is enabled automatically when the dual-datacenter topology starts. In Nautobot,
go to **Jobs → Jobs**, open **Create ATD Workshop Leaf Pair**, and select **Run Job**.
Choose the site and EOS type, then enter the two leaf names, management IPv4 addresses
with prefix lengths, AVD node group, node IDs, and BGP AS.

For the existing workshop examples, use:

| Site | First leaf / management IP | Second leaf / management IP | AVD node group | Node IDs | BGP AS |
| --- | --- | --- | --- | --- | --- |
| Site 1 | `s1-leaf3` / `192.168.0.14/24` | `s1-leaf4` / `192.168.0.15/24` | `S1_RACK2` | `3`, `4` | `65102` |
| Site 2 | `s2-leaf3` / `192.168.0.24/24` | `s2-leaf4` / `192.168.0.25/24` | `S2_RACK2` | `3`, `4` | `65202` |

AVD node group names are entered as-is; they do not need a site-specific prefix. Use the
same group name for both leaves in the pair, and choose a name that does not already exist
in that site's AVD fabric file.

The peer-port defaults match the topology: the first leaf connects to Ethernet4 on both
spines, and the second leaf connects to Ethernet5 on both spines. Change them in the form
if the site's cabling differs. The Job creates the leaf devices and their management and
data interfaces, assigns each management IP as the device's primary IPv4 address, and
connects the two uplinks from each leaf to the selected site's spines. Leaf-side uplinks
use Ethernet2 and Ethernet3.

Set **First MLAG peer-link interface** and **Second MLAG peer-link interface** in the
form; their defaults are Ethernet1 and Ethernet6. Each selected interface name is created
on both leaves and cabled between them. Keep these names aligned with `mlag_interfaces` in
the selected site's `SITE*_FABRIC.yml`; the device exporter validates the Nautobot cables
against those AVD defaults.

The Job does not cable the leaves to a host. Those links are not required by the device
export; create them separately if the workshop exercise needs host connectivity. After
the Job completes, run `make nautobot-export-devices` as described in step 8.
