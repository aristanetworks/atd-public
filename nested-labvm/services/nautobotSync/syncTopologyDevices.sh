#!/usr/bin/env bash

topology="${1:-}"
eos_type="${2:-veos}"

case "$topology" in
    campus|dual-datacenter|unified) ;;
    *)
        echo "Skipping Nautobot topology sync for unsupported topology: ${topology:-unset}"
        exit 0
        ;;
esac

case "$eos_type" in
    ceos|veos) ;;
    *)
        echo "Unsupported EOS type for Nautobot topology sync: $eos_type" >&2
        exit 1
        ;;
esac

max_attempts=60
attempt=1
until docker exec atd-nbot-ui nautobot-server health_check >/dev/null 2>&1; do
    if (( attempt >= max_attempts )); then
        echo "Nautobot did not become healthy; skipping topology sync." >&2
        exit 1
    fi
    sleep 5
    ((attempt++))
done

docker exec \
    -e "ATD_TOPOLOGY=$topology" \
    -e "ATD_EOS_TYPE=$eos_type" \
    atd-nbot-ui \
    nautobot-server nbshell --command \
    "exec(open('/opt/atd/nested-labvm/atd-docker/nautobot/sync_topology_devices.py').read())"
