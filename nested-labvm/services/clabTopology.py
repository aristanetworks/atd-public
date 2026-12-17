#!/usr/bin/env python3
"""Build the default Containerlab topology from an ATD cEOS build file."""

from pathlib import Path
import argparse
import ipaddress
import re
import sys

import yaml


SUPPORTED_TOPOLOGIES = {"campus", "dual-datacenter", "unified"}
MGMT_NETWORK = ipaddress.ip_network("172.20.20.0/24")
CEOS_IMAGE_REGISTRY = "us.gcr.io/beta-atds"


def interface_name(port):
    """Translate ceos_build port notation to the cEOS Linux interface name."""
    match = re.fullmatch(r"et(\d+)(?:/(\d+))?", str(port))
    if not match:
        raise ValueError(f"Unsupported cEOS interface name: {port}")
    slot, breakout = match.groups()
    return f"et{slot}_{breakout}" if breakout else f"et{slot}"


def load_access_info(path):
    with path.open(encoding="utf-8") as source:
        data = yaml.safe_load(source)
    if not isinstance(data, dict):
        raise ValueError(f"Invalid ATD access information in {path}")
    return data


def build_topology(repo, topology_name, eos_version, nodes_dir):
    if topology_name not in SUPPORTED_TOPOLOGIES:
        raise ValueError(f"No default Containerlab topology is defined for {topology_name}")

    source_file = repo / "topologies" / topology_name / "ceos_build.yml"
    if not source_file.is_file():
        raise FileNotFoundError(f"ATD topology definition was not found: {source_file}")
    with source_file.open(encoding="utf-8") as source:
        source_topology = yaml.safe_load(source)

    source_nodes = source_topology.get("nodes")
    source_links = source_topology.get("links")
    if not source_nodes or source_links is None:
        raise ValueError(f"Topology definition must include nodes and links: {source_file}")
    if len(source_nodes) >= MGMT_NETWORK.num_addresses - 2:
        raise ValueError(f"Too many nodes for Containerlab management network: {topology_name}")

    version = str(eos_version).upper()
    if not version:
        raise ValueError("EOS version is missing from ACCESS_INFO.yaml")
    image_name = "ceosimage-64" if source_topology.get("images", {}).get("64-bit") else "ceosimage"
    image = f"{CEOS_IMAGE_REGISTRY}/{image_name}:{version}"

    node_names = set()
    clab_nodes = {}
    nodes_dir.mkdir(parents=True, exist_ok=True)
    for index, node in enumerate(source_nodes, start=10):
        name = node.get("name")
        mac = node.get("mac")
        if not name or not re.fullmatch(r"[a-zA-Z0-9_.-]+", str(name)):
            raise ValueError(f"Invalid node name in {source_file}: {name}")
        if name in node_names:
            raise ValueError(f"Duplicate node name in {source_file}: {name}")
        node_names.add(name)

        flash_dir = nodes_dir / name
        flash_dir.mkdir(parents=True, exist_ok=True)
        if mac:
            (flash_dir / "ceos-config").write_text(
                f"SERIALNUMBER={name}\nSYSTEMMACADDR={mac}\n", encoding="utf-8"
            )

        clab_node = {
            "kind": "ceos",
            "image": image,
            "mgmt-ipv4": str(MGMT_NETWORK[index]),
            "env": {
                "INTFTYPE": "et",
                "ETBA": "1",
                "CEOS": "1",
                "EOS_PLATFORM": "ceoslab",
                "MGMT_INTF": "eth0",
                "container": "docker",
            },
            "binds": [f"{flash_dir}:/mnt/flash:rw"],
            "cpu": 1,
            "memory": "2G",
            "restart-policy": "unless-stopped",
        }
        startup_config = repo / "topologies" / topology_name / "files" / "ceos" / name / "startup-config"
        if startup_config.is_file():
            clab_node["startup-config"] = str(startup_config)
        clab_nodes[name] = clab_node

    clab_links = []
    used_ports = set()
    for link in source_links:
        if len(link) != 2:
            raise ValueError(f"Invalid link in {source_file}: {link}")
        endpoints = []
        for endpoint in link:
            if len(endpoint) != 2:
                raise ValueError(f"Invalid link endpoint in {source_file}: {endpoint}")
            node_name, port = endpoint
            if node_name not in node_names:
                raise ValueError(f"Link references unknown node {node_name} in {source_file}")
            clab_port = interface_name(port)
            port_key = (node_name, clab_port)
            if port_key in used_ports:
                raise ValueError(f"Interface {node_name}:{port} is used by more than one link")
            used_ports.add(port_key)
            endpoints.append(f"{node_name}:{clab_port}")
        clab_links.append({"endpoints": endpoints})

    return {
        "name": f"atd-{topology_name}",
        "mgmt": {
            "network": "atd-clab-mgmt",
            "ipv4-subnet": str(MGMT_NETWORK),
        },
        "topology": {"nodes": clab_nodes, "links": clab_links},
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=Path("/opt/atd"))
    parser.add_argument("--access-info", type=Path, default=Path("/etc/atd/ACCESS_INFO.yaml"))
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--nodes-dir", type=Path, default=Path("/var/lib/atd-containerlab/nodes"))
    args = parser.parse_args()

    try:
        access_info = load_access_info(args.access_info)
        topology = build_topology(
            args.repo,
            str(access_info.get("topology", "")),
            access_info.get("version", ""),
            args.nodes_dir,
        )
        args.output.parent.mkdir(parents=True, exist_ok=True)
        with args.output.open("w", encoding="utf-8") as output:
            yaml.safe_dump(topology, output, sort_keys=False)
    except (OSError, ValueError, yaml.YAMLError) as error:
        print(f"Unable to generate the default Containerlab topology: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
