## Nested Labvm
This directory will contain the necessary data/files needed to help modify the nested labvm host on the fly without a rebuild of the base nested labvm via Ansible.

Structure of the `nested-labvm/` directory:

- `services/` - This will contain services that will be packaged up and used to update the labvm.  

- `services/serviceUpdater.yml` - File used by `atdServiceUpdater.py to check and see which service should be checked for changes

Example structure:

- `services/atdServiceUpdater/` - Directory that will hold all files needed for `atdServiceUpdater`
- `services/atdServiceUpdater/atdServiceUpdater.py` - Script to performs the action
- `service/atdServiceUpdater/atdServiceUpdater.service` - The `systemctl` service file.

# Optional Containerlab host

When an event is ordered with cLab, each topology receives a dedicated
Containerlab VM. For campus, dual-datacenter, and unified, the VM automatically
deploys a cEOS lab generated from that topology's `ceos_build.yml`. It keeps
the defined nodes and links, loads node startup configs when present, and uses
the EOS version selected for the event. From code-server, connect to the VM
with `ssh arista@192.168.0.2`; use the topology's regular Arista password.

The default lab files are in `/home/arista/containerlab/`. View the running
lab with `containerlab inspect --topo /home/arista/containerlab/atd-<topology>.clab.yml`.
The nodes use sequential management addresses starting at `172.20.20.10` on
`172.20.20.0/24`, keeping the twin separate from the ordered lab's
`192.168.0.0/24` addresses. They are reachable from code-server and can reach
CloudVision at `192.168.0.5`. Other topology types still get a Containerlab
VM, ready for manually created labs.

The cLab VM, EOS/nodes VM, and CVP VM use an EOS/nodes-hub VXLAN segment. cLab
management traffic is routed and source-NATed through the cLab VM for access to
the existing ATD management LAN.

The default cEOS labs are sized per topology: 24 vCPU/48 GB for campus,
32 vCPU/64 GB for dual-datacenter, and 48 vCPU/96 GB for unified. The common
8 vCPU/16 GB size remains the fallback for other topology types.
