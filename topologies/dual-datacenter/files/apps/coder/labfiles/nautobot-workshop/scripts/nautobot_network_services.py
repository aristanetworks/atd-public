#!/usr/bin/env python3
"""Import/export the workshop's AVD network services through Nautobot's REST API."""

import json
import os
import re
import sys
import textwrap
from ipaddress import ip_interface
from html.parser import HTMLParser
from pathlib import Path
from http.cookiejar import CookieJar
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urljoin, urlsplit, urlunsplit
from urllib.request import HTTPCookieProcessor, Request, build_opener

import yaml


REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_NAUTOBOT_API_URL = "http://atd-nbot-ui:8080/api"
DEFAULT_NAUTOBOT_USERNAME = "arista"
ACCESS_INFO_PATH = Path(os.environ.get("ATD_ACCESS_INFO_FILE", "/etc/atd/ACCESS_INFO.yaml"))
SITE_FILES = {
    "Site 1": REPO_ROOT / "sites/site_1/group_vars/SITE1_NETWORK_SERVICES.yml",
    "Site 2": REPO_ROOT / "sites/site_2/group_vars/SITE2_NETWORK_SERVICES.yml",
}
TOPOLOGY_LOCATION = "dual-datacenter"
BEGIN_MARKER_PREFIX = "          # BEGIN NAUTOBOT MANAGED SVIS: "
END_MARKER_PREFIX = "          # END NAUTOBOT MANAGED SVIS: "


def workshop_password():
    """Read the lab password already mounted into the Coder container."""
    try:
        with ACCESS_INFO_PATH.open(encoding="utf-8") as stream:
            access_info = yaml.safe_load(stream) or {}
    except OSError:
        return ""
    if not isinstance(access_info, dict):
        return ""
    login_info = access_info.get("login_info") or {}
    if not isinstance(login_info, dict):
        return ""
    jump_host = login_info.get("jump_host") or {}
    if not isinstance(jump_host, dict):
        return ""
    return str(jump_host.get("pw", "") or "")


class CSRFTokenParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.token = None

    def handle_starttag(self, tag, attrs):
        if tag.lower() != "input":
            return
        attributes = dict(attrs)
        if attributes.get("name") == "csrfmiddlewaretoken":
            self.token = attributes.get("value")


class NautobotAPI:
    def __init__(self):
        api_url = os.environ.get("NAUTOBOT_API_URL", DEFAULT_NAUTOBOT_API_URL).strip()
        username = os.environ.get("NAUTOBOT_USERNAME", DEFAULT_NAUTOBOT_USERNAME).strip()
        password = os.environ.get("NAUTOBOT_PASSWORD", "") or workshop_password()
        if not username or not password:
            raise ValueError(
                "Could not find the workshop password in /etc/atd/ACCESS_INFO.yaml. "
                "Set NAUTOBOT_USERNAME and NAUTOBOT_PASSWORD if running outside ATD."
            )
        parsed = urlsplit(api_url.rstrip("/"))
        if not parsed.path.rstrip("/").endswith("/api"):
            raise ValueError("NAUTOBOT_API_URL must end in /api.")
        app_path = parsed.path.rstrip("/")[:-len("api")]
        self.app_url = urlunsplit((parsed.scheme, parsed.netloc, app_path, "", ""))
        self.app_url = self.app_url.rstrip("/") + "/"
        self.base_url = api_url.rstrip("/") + "/"
        self.username = username
        self.password = password
        self.cookies = CookieJar()
        self.opener = build_opener(HTTPCookieProcessor(self.cookies))
        self.csrf_token = None
        self.login()

    def login(self):
        """Create a Nautobot browser session for DRF SessionAuthentication."""
        login_url = urljoin(self.app_url, "login/")
        response = self.open(Request(login_url, headers={"Accept": "text/html"}))
        parser = CSRFTokenParser()
        parser.feed(response.read().decode("utf-8", errors="replace"))
        form_token = parser.token
        csrf_cookie = next(
            (cookie.value for cookie in self.cookies if cookie.name == "csrftoken"),
            None,
        )
        self.csrf_token = csrf_cookie or form_token
        if not self.csrf_token:
            raise RuntimeError("Nautobot login page did not provide a CSRF token.")

        origin = f"{urlsplit(self.app_url).scheme}://{urlsplit(self.app_url).netloc}"
        login_data = urlencode(
            {
                "username": self.username,
                "password": self.password,
                "csrfmiddlewaretoken": form_token or self.csrf_token,
                "next": "/",
            }
        ).encode("utf-8")
        login_request = Request(
            login_url,
            data=login_data,
            method="POST",
            headers={
                "Accept": "text/html",
                "Content-Type": "application/x-www-form-urlencoded",
                "Referer": login_url,
                "Origin": origin,
                "X-CSRFToken": self.csrf_token,
            },
        )
        response = self.open(login_request)
        if urlsplit(response.geturl()).path.rstrip("/") == urlsplit(login_url).path.rstrip("/"):
            raise RuntimeError(
                "Nautobot did not establish a login session. Check the username/password "
                "and whether local password authentication is enabled."
            )
        self.csrf_token = next(
            (cookie.value for cookie in self.cookies if cookie.name == "csrftoken"),
            self.csrf_token,
        )

    def open(self, request):
        try:
            return self.opener.open(request, timeout=30)
        except HTTPError as error:
            detail = error.read().decode("utf-8", errors="replace")
            raise RuntimeError(
                f"Nautobot request {request.method} {request.full_url} returned "
                f"HTTP {error.code}: {detail}"
            ) from error
        except URLError as error:
            raise RuntimeError(
                f"Could not reach Nautobot at {request.full_url}: {error}"
            ) from error

    def request(self, method, endpoint, payload=None):
        if endpoint.startswith("http://") or endpoint.startswith("https://"):
            url = endpoint
        else:
            url = urljoin(self.base_url, endpoint.lstrip("/"))
        body = None if payload is None else json.dumps(payload).encode("utf-8")
        headers = {"Accept": "application/json", "Content-Type": "application/json"}
        if self.csrf_token:
            headers["X-CSRFToken"] = self.csrf_token
            headers["Referer"] = self.app_url
        request = Request(url, data=body, method=method, headers=headers)
        with self.open(request) as response:
            content = response.read()
        if not content:
            return {}
        return json.loads(content)

    def get_all(self, endpoint, params=None):
        query = f"?{urlencode(params or {})}" if params else ""
        response = self.request("GET", f"{endpoint.lstrip('/')}" + query)
        results = list(response.get("results", []))
        next_url = response.get("next")
        while next_url:
            response = self.request("GET", next_url)
            results.extend(response.get("results", []))
            next_url = response.get("next")
        return results

    def create(self, endpoint, payload):
        return self.request("POST", endpoint, payload)

    def update(self, endpoint, payload):
        return self.request("PATCH", endpoint, payload)


def relation_id(value):
    if isinstance(value, dict):
        return str(value.get("id", ""))
    value = str(value or "")
    if value.startswith(("http://", "https://")):
        return urlsplit(value).path.rstrip("/").rsplit("/", 1)[-1]
    return value


def assignment_pairs(assignments, object_key):
    return {
        (relation_id(item.get(object_key)), relation_id(item.get("location")))
        for item in assignments
    }


def ensure_location_assignments(api, endpoint, object_key, object_id, location_ids, existing_pairs):
    for location_id in location_ids:
        pair = (object_id, location_id)
        if pair in existing_pairs:
            continue
        api.create(endpoint, {object_key: object_id, "location": location_id})
        existing_pairs.add(pair)


def prefix_for_svi(definition, vid):
    gateway = definition.get("ip_address_virtual")
    if not gateway:
        return None
    try:
        return str(ip_interface(str(gateway)).network)
    except ValueError as error:
        raise ValueError(
            f"VLAN {vid} has invalid ip_address_virtual {gateway!r}; expected an IP address with a prefix length."
        ) from error


def read_yaml(path):
    text = path.read_text(encoding="utf-8")
    # Older exports wrote a bare [] into an SVI sequence when no VLANs were selected.
    # Treat that marker-block placeholder as empty so the next export can repair the file.
    empty_svi_placeholder = re.compile(
        r"(?m)^(?P<indent>[ \t]*)# BEGIN NAUTOBOT MANAGED SVIS: (?P<vrf>[^\r\n]+)\r?\n"
        r"(?P=indent)\[\]\r?\n"
        r"(?P=indent)# END NAUTOBOT MANAGED SVIS: (?P=vrf)(?=\r?$)"
    )
    text = empty_svi_placeholder.sub(
        lambda match: (
            f"{match.group('indent')}# BEGIN NAUTOBOT MANAGED SVIS: {match.group('vrf')}\n"
            f"{match.group('indent')}# END NAUTOBOT MANAGED SVIS: {match.group('vrf')}"
        ),
        text,
    )
    return yaml.safe_load(text) or {}


def normalize_named_rows(value):
    """Support both AVD's list form and older dictionary form."""
    if isinstance(value, dict):
        return [{"name": name, **(attributes or {})} for name, attributes in value.items()]
    rows = []
    for item in value or []:
        if not isinstance(item, dict):
            continue
        if "name" in item:
            rows.append(item)
        elif len(item) == 1:
            name, attributes = next(iter(item.items()))
            rows.append({"name": name, **(attributes or {})})
    return rows


def normalize_svis(value):
    if isinstance(value, dict):
        return [{"id": int(vid), **(attributes or {})} for vid, attributes in value.items()]
    return value or []


def service_definitions():
    """Read both existing site files and coalesce identical shared services."""
    vrfs = {}
    vlans_by_id = {}
    for site_name, path in SITE_FILES.items():
        document = read_yaml(path)
        for tenant in normalize_named_rows(document.get("tenants", [])):
            for vrf in normalize_named_rows(tenant.get("vrfs", [])):
                name = str(vrf["name"])
                comparable = {
                    key: value
                    for key, value in vrf.items()
                    if key not in {"name", "svis"}
                }
                prior = vrfs.get(name)
                if prior and prior["attributes"] != comparable:
                    raise ValueError(
                        f"VRF {name} has different definitions across the two site files."
                    )
                vrfs[name] = {"attributes": comparable}

            site_vlans = {}
            for tenant in normalize_named_rows(document.get("tenants", [])):
                for vrf in normalize_named_rows(tenant.get("vrfs", [])):
                    name = str(vrf["name"])
                    for svi in normalize_svis(vrf.get("svis", [])):
                        vid = int(svi["id"])
                        definition = {key: value for key, value in svi.items() if key != "id"}
                        identity = (definition, name)
                        prior = site_vlans.get(vid)
                        if prior and prior != identity:
                            raise ValueError(
                                f"Site {site_name} defines VLAN ID {vid} more than once "
                                "with different data."
                            )
                        site_vlans[vid] = identity

            for vid, (definition, name) in site_vlans.items():
                variants = vlans_by_id.setdefault(vid, {})
                identity = json.dumps(
                    {"definition": definition, "vrf": name},
                    sort_keys=True,
                )
                variant = variants.setdefault(
                    identity,
                    {"definition": definition, "vrf": name, "sites": set()},
                )
                variant["sites"].add(site_name)

    vlans = {
        vid: list(variants.values()) for vid, variants in vlans_by_id.items()
    }
    return vrfs, vlans


def find_topology_sites(api):
    locations = api.get_all("dcim/locations/")
    roots = [
        location
        for location in locations
        if location.get("name") == TOPOLOGY_LOCATION and not relation_id(location.get("parent"))
    ]
    if len(roots) != 1:
        raise ValueError(
            f"Expected one root location named {TOPOLOGY_LOCATION!r}; found {len(roots)}."
        )
    root_id = relation_id(roots[0].get("id"))
    sites = {
        location.get("name"): location
        for location in locations
        if relation_id(location.get("parent")) == root_id
    }
    missing = sorted(set(SITE_FILES) - set(sites))
    if missing:
        raise ValueError(
            f"Missing child locations under {TOPOLOGY_LOCATION}: {', '.join(missing)}."
        )
    return sites


def import_avd_services(api):
    _, vlans = service_definitions()
    sites = find_topology_sites(api)
    statuses = api.get_all("extras/statuses/", {"name": "Active"})
    if not statuses:
        raise ValueError("Nautobot has no Active status; create it before importing services.")
    status_id = relation_id(statuses[0].get("id"))
    namespaces = api.get_all("ipam/namespaces/", {"name": "Global"})
    if not namespaces:
        raise ValueError("Nautobot has no Global namespace; create it before importing services.")
    namespace_id = relation_id(namespaces[0].get("id"))

    existing_vlans = api.get_all("ipam/vlans/")
    existing_vlan_groups = api.get_all("ipam/vlan-groups/")
    existing_prefixes = api.get_all("ipam/prefixes/")
    existing_vlan_locations = assignment_pairs(
        api.get_all("ipam/vlan-location-assignments/"), "vlan"
    )
    existing_prefix_locations = assignment_pairs(
        api.get_all("ipam/prefix-location-assignments/"), "prefix"
    )
    plans = []
    prefix_owners = {}

    print(
        "AVD VRFs remain defined in the site files; importing VLANs and their "
        "SVI prefixes with location assignments."
    )

    group_names = set()
    for vid, variants in sorted(vlans.items()):
        for item in variants:
            definition = item["definition"]
            name = str(definition.get("name", f"VLAN {vid}"))
            site_names = sorted(item["sites"])
            shared = len(site_names) > 1
            group_name = None if shared else f"ATD {site_names[0]} VLANs"
            group_id = None
            if group_name:
                group = next(
                    (entry for entry in existing_vlan_groups if entry.get("name") == group_name),
                    None,
                )
                if group:
                    group_id = relation_id(group.get("id"))
                    group_location_id = relation_id(group.get("location"))
                    expected_location_id = relation_id(sites[site_names[0]].get("id"))
                    if group_location_id and group_location_id != expected_location_id:
                        raise ValueError(
                            f"VLAN group {group_name!r} exists at the wrong location; "
                            "no records were changed."
                        )
                else:
                    group_id = f"create:{group_name}"
                    group_names.add(group_name)

            matches = [entry for entry in existing_vlans if int(entry.get("vid", -1)) == vid]
            expected_group = "" if shared else group_id
            if expected_group and expected_group.startswith("create:"):
                scoped_matches = []
            else:
                scoped_matches = [
                    entry
                    for entry in matches
                    if relation_id(entry.get("vlan_group")) == expected_group
                ]
            if scoped_matches:
                if any(entry.get("name") != name for entry in scoped_matches):
                    raise ValueError(
                        f"VLAN ID {vid} already exists in the same scope with a different name; "
                        "no records were changed."
                    )
                wrong_vrf = [
                    entry
                    for entry in scoped_matches
                    if (entry.get("custom_fields") or {}).get("avd_vrf_name")
                    and (entry.get("custom_fields") or {}).get("avd_vrf_name")
                    != item["vrf"]
                ]
                if wrong_vrf:
                    raise ValueError(
                        f"VLAN ID {vid} already exists in Nautobot with a different "
                        f"avd_vrf_name than {item['vrf']!r}; no records were changed."
                    )
                existing_custom_fields = dict(scoped_matches[0].get("custom_fields") or {})
                existing_custom_fields["avd_vrf_name"] = item["vrf"]
                vlan_plan = {
                    "create": False,
                    "id": relation_id(scoped_matches[0].get("id")),
                    "vid": vid,
                    "name": name,
                    "avd_vrf_name": item["vrf"],
                    "set_avd_vrf_name": any(
                        not (entry.get("custom_fields") or {}).get("avd_vrf_name")
                        for entry in scoped_matches
                    ),
                    "custom_fields": existing_custom_fields,
                    "location_ids": [relation_id(sites[site].get("id")) for site in site_names],
                    "prefix": prefix_for_svi(definition, vid),
                }
            else:
                if matches:
                    if group_name and group_id and group_id.startswith("create:"):
                        existing_group_ids = {
                            relation_id(group.get("id")): group.get("name")
                            for group in existing_vlan_groups
                        }
                        other_site_groups = all(
                            existing_group_ids.get(relation_id(entry.get("vlan_group")), "").startswith(
                                "ATD Site "
                            )
                            for entry in matches
                        )
                        if not other_site_groups:
                            raise ValueError(
                                f"VLAN ID {vid} already exists in a different scope; "
                                "no records were changed."
                            )
                    else:
                        raise ValueError(
                            f"VLAN ID {vid} already exists in a different scope; "
                            "no records were changed."
                        )
                payload = {
                    "vid": vid,
                    "name": name,
                    "status": status_id,
                    "custom_fields": {"avd_vrf_name": item["vrf"]},
                }
                if group_id and not group_id.startswith("create:"):
                    payload["vlan_group"] = group_id
                elif group_id and group_id.startswith("create:"):
                    payload["vlan_group"] = group_id
                if definition.get("description"):
                    payload["description"] = str(definition["description"])
                vlan_plan = {
                    "create": True,
                    "payload": payload,
                    "vid": vid,
                    "name": name,
                    "avd_vrf_name": item["vrf"],
                    "location_ids": [relation_id(sites[site].get("id")) for site in site_names],
                    "prefix": prefix_for_svi(definition, vid),
                }

            prefix = vlan_plan["prefix"]
            if prefix:
                if prefix in prefix_owners:
                    raise ValueError(
                        f"Prefix {prefix} is defined more than once in the AVD services files; "
                        "no records were changed."
                    )
                prefix_owners[prefix] = True
                matching_prefixes = [
                    entry
                    for entry in existing_prefixes
                    if entry.get("prefix") == prefix
                    and relation_id(entry.get("namespace")) == namespace_id
                ]
                if len(matching_prefixes) > 1:
                    raise ValueError(
                        f"Multiple Nautobot prefixes match {prefix} in Global; refusing to choose one."
                    )
                if matching_prefixes:
                    existing_prefix = matching_prefixes[0]
                    assigned_vlan_id = relation_id(existing_prefix.get("vlan"))
                    if assigned_vlan_id and (
                        vlan_plan["create"] or assigned_vlan_id != vlan_plan.get("id")
                    ):
                        raise ValueError(
                            f"Prefix {prefix} is already assigned to another VLAN; "
                            "no records were changed."
                        )
                    vlan_plan["existing_prefix"] = existing_prefix
            plans.append(vlan_plan)

    # All VLAN scopes and existing prefix/VLAN relationships are validated before writes.
    created_groups = {}
    for group_name in sorted(group_names):
        group = api.create(
            "ipam/vlan-groups/",
            {
                "name": group_name,
                "slug": re.sub(r"[^a-z0-9]+", "-", group_name.lower()).strip("-"),
                "description": "VLAN namespace for site-specific ATD workshop services",
            },
        )
        created_groups[group_name] = relation_id(group.get("id"))

    for plan in plans:
        if plan["create"]:
            payload = plan["payload"]
            vlan_group = payload.get("vlan_group", "")
            if vlan_group.startswith("create:"):
                group_name = vlan_group.removeprefix("create:")
                payload["vlan_group"] = created_groups[group_name]
            created_vlan = api.create("ipam/vlans/", payload)
            vlan_id = relation_id(created_vlan.get("id"))
            print(
                f"Created VLAN {plan['vid']} ({plan['name']}); assigning "
                f"{len(plan['location_ids'])} site location(s)."
            )
        else:
            vlan_id = plan["id"]
            print(f"VLAN {plan['vid']} ({plan['name']}) already exists; checking assignments.")
            if plan["set_avd_vrf_name"]:
                api.update(
                    f"ipam/vlans/{vlan_id}/",
                    {"custom_fields": plan["custom_fields"]},
                )
                print(
                    f"Set missing avd_vrf_name on VLAN {plan['vid']} "
                    f"to {plan['avd_vrf_name']}."
                )

        ensure_location_assignments(
            api,
            "ipam/vlan-location-assignments/",
            "vlan",
            vlan_id,
            plan["location_ids"],
            existing_vlan_locations,
        )

        prefix = plan["prefix"]
        if not prefix:
            continue
        existing_prefix = plan.get("existing_prefix")
        if existing_prefix:
            prefix_id = relation_id(existing_prefix.get("id"))
            if not relation_id(existing_prefix.get("vlan")):
                api.update(f"ipam/prefixes/{prefix_id}/", {"vlan": vlan_id})
            print(f"Prefix {prefix} already exists; ensuring its VLAN and location assignments.")
        else:
            created_prefix = api.create(
                "ipam/prefixes/",
                {
                    "prefix": prefix,
                    "namespace": namespace_id,
                    "status": status_id,
                    "type": "network",
                    "vlan": vlan_id,
                },
            )
            prefix_id = relation_id(created_prefix.get("id"))
            print(f"Created prefix {prefix} for VLAN {plan['vid']}.")
        ensure_location_assignments(
            api,
            "ipam/prefix-location-assignments/",
            "prefix",
            prefix_id,
            plan["location_ids"],
            existing_prefix_locations,
        )


def api_sites_and_vlans(api):
    sites = find_topology_sites(api)
    vlans = api.get_all("ipam/vlans/")
    return sites, vlans


def vlan_site_ids(vlan):
    assignments = vlan.get("locations") or []
    ids = {relation_id(item) for item in assignments}
    group = vlan.get("vlan_group")
    if isinstance(group, dict):
        ids.add(relation_id(group.get("location")))
    return {value for value in ids if value}


def svi_from_vlan(vlan):
    entry = {
        "id": int(vlan["vid"]),
        "name": str(vlan["name"]),
        "enabled": True,
    }
    if vlan.get("description"):
        entry["description"] = vlan["description"]
    tags = [tag.get("name") for tag in vlan.get("tags", []) if tag.get("name")]
    if tags:
        entry["tags"] = tags
    custom_fields = vlan.get("custom_fields") or {}
    if custom_fields.get("avd_svi_enabled") is not None:
        enabled = custom_fields["avd_svi_enabled"]
        if isinstance(enabled, str):
            enabled = enabled.strip().lower() in {"1", "true", "yes", "on"}
        entry["enabled"] = bool(enabled)
    # Accept the key Nautobot may prefill from the display label "AVD Virtual IP Address".
    virtual_ip = custom_fields.get("avd_ip_address_virtual") or custom_fields.get(
        "avd_virtual_ip_address"
    )
    if virtual_ip:
        entry["ip_address_virtual"] = virtual_ip
    else:
        available_keys = ", ".join(sorted(custom_fields)) or "none"
        print(
            f"VLAN {vlan.get('vid')} ({vlan.get('name')}): no AVD virtual IP custom field "
            f"value returned by Nautobot (available custom field keys: {available_keys})."
        )
    if custom_fields.get("avd_mtu"):
        entry["mtu"] = int(custom_fields["avd_mtu"])
    return entry


def vrf_names_in_document(document):
    names = []
    for tenant in normalize_named_rows(document.get("tenants", [])):
        for vrf in normalize_named_rows(tenant.get("vrfs", [])):
            names.append(str(vrf["name"]))
    return names


def managed_svi_ids(path, vrf_names):
    text = path.read_text(encoding="utf-8")
    ids_by_vrf = {}
    for vrf_name in vrf_names:
        begin_marker = f"{BEGIN_MARKER_PREFIX}{vrf_name}"
        end_marker = f"{END_MARKER_PREFIX}{vrf_name}"
        marker_pattern = re.compile(
            rf"(?m)^{re.escape(begin_marker)}\r?\n(?P<body>.*?)^{re.escape(end_marker)}(?=\r?$)",
            flags=re.DOTALL,
        )
        matches = list(marker_pattern.finditer(text))
        if len(matches) != 1:
            raise ValueError(
                f"Expected one Nautobot SVI marker block for VRF {vrf_name!r} in {path}; "
                f"found {len(matches)}. Add a marker pair inside that VRF's svis list."
            )
        entries = yaml.safe_load(textwrap.dedent(matches[0].group("body"))) or []
        ids_by_vrf[vrf_name] = {int(svi["id"]) for svi in normalize_svis(entries)}
    return ids_by_vrf


def replace_managed_svis(path, entries_by_vrf):
    text = path.read_text(encoding="utf-8")
    replacements = []
    for vrf_name, entries in entries_by_vrf.items():
        begin_marker = f"{BEGIN_MARKER_PREFIX}{vrf_name}"
        end_marker = f"{END_MARKER_PREFIX}{vrf_name}"
        marker_pattern = re.compile(
            rf"(?m)^{re.escape(begin_marker)}\r?\n.*?^{re.escape(end_marker)}(?=\r?$)",
            flags=re.DOTALL,
        )
        matches = list(marker_pattern.finditer(text))
        if len(matches) != 1:
            raise ValueError(
                f"Expected one Nautobot SVI marker block for VRF {vrf_name!r} in {path}; "
                f"found {len(matches)}. Add a marker pair inside that VRF's svis list."
            )
        rendered = (
            yaml.safe_dump(
                entries,
                default_flow_style=False,
                sort_keys=False,
                allow_unicode=True,
            ).rstrip()
            if entries
            else ""
        )
        indented = "\n".join(f"          {line}" for line in rendered.splitlines()) if rendered else ""
        replacement = f"{begin_marker}\n{indented}\n{end_marker}"
        replacements.append((matches[0].start(), matches[0].end(), replacement))

    for start, end, replacement in reversed(replacements):
        text = f"{text[:start]}{replacement}{text[end:]}"
    path.write_text(text, encoding="utf-8")


def export_nautobot_services(api):
    sites, vlans = api_sites_and_vlans(api)
    for site_name, path in SITE_FILES.items():
        site_id = relation_id(sites[site_name].get("id"))
        document = read_yaml(path)
        vrf_names = vrf_names_in_document(document)
        if not vrf_names:
            raise ValueError(f"{site_name}: no AVD VRFs are defined in {path}.")
        managed_ids_by_vrf = managed_svi_ids(path, vrf_names)
        base_ids_by_vrf = {vrf_name: set() for vrf_name in vrf_names}
        base_names_by_vrf = {vrf_name: {} for vrf_name in vrf_names}
        base_id_vrfs = {}
        for tenant in normalize_named_rows(document.get("tenants", [])):
            for vrf in normalize_named_rows(tenant.get("vrfs", [])):
                vrf_name = str(vrf["name"])
                for svi in normalize_svis(vrf.get("svis", [])):
                    vid = int(svi["id"])
                    if vid in managed_ids_by_vrf[vrf_name]:
                        continue
                    base_ids_by_vrf[vrf_name].add(vid)
                    base_names_by_vrf[vrf_name][vid] = str(svi.get("name", ""))
                    base_id_vrfs.setdefault(vid, set()).add(vrf_name)

        additions_by_vrf = {vrf_name: [] for vrf_name in vrf_names}
        seen_ids_by_vrf = {vrf_name: set() for vrf_name in vrf_names}
        for vlan in sorted(vlans, key=lambda value: int(value.get("vid", 0))):
            vid = int(vlan.get("vid", 0))
            if site_id not in vlan_site_ids(vlan):
                continue
            custom_fields = vlan.get("custom_fields") or {}
            vrf_name = custom_fields.get("avd_vrf_name")
            if not vrf_name and len(vrf_names) == 1:
                vrf_name = vrf_names[0]
            if not vrf_name:
                raise ValueError(
                    f"{site_name}: VLAN {vid} has no avd_vrf_name. Set it to one of the "
                    f"existing AVD VRFs: {', '.join(vrf_names)}."
                )
            vrf_name = str(vrf_name)
            if vrf_name not in additions_by_vrf:
                raise ValueError(
                    f"{site_name}: VLAN {vid} has avd_vrf_name {vrf_name!r}, which is not "
                    f"defined in the AVD site file. Available VRFs: {', '.join(vrf_names)}."
                )
            if vid in base_ids_by_vrf[vrf_name]:
                if base_names_by_vrf[vrf_name][vid] != str(vlan.get("name", "")):
                    raise ValueError(
                        f"{site_name}: Nautobot VLAN {vid} conflicts with the existing "
                        f"entry under VRF {vrf_name}; left the file unchanged."
                    )
                continue
            if vid in base_id_vrfs:
                existing_vrfs = ", ".join(sorted(base_id_vrfs[vid]))
                raise ValueError(
                    f"{site_name}: VLAN {vid} already exists in the AVD file under VRF(s) "
                    f"{existing_vrfs}, but Nautobot assigns it to {vrf_name!r}."
                )
            if vid in seen_ids_by_vrf[vrf_name]:
                raise ValueError(
                    f"{site_name}: Nautobot has duplicate VLAN ID {vid} assignments "
                    f"to VRF {vrf_name!r}."
                )
            seen_ids_by_vrf[vrf_name].add(vid)
            additions_by_vrf[vrf_name].append(svi_from_vlan(vlan))

        replace_managed_svis(path, additions_by_vrf)
        total = sum(len(entries) for entries in additions_by_vrf.values())
        print(f"{site_name}: wrote {total} Nautobot VLAN(s) into the managed SVI blocks.")


def main():
    if len(sys.argv) != 2 or sys.argv[1] not in {"import", "export"}:
        raise SystemExit("Usage: nautobot_network_services.py {import|export}")
    api = NautobotAPI()
    if sys.argv[1] == "import":
        import_avd_services(api)
    else:
        export_nautobot_services(api)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, RuntimeError, KeyError, TypeError) as error:
        raise SystemExit(f"Network services sync failed: {error}") from error
