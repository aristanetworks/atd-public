#!/bin/bash
set -euo pipefail

systemctl enable --now docker
mkdir -p /etc/containerlab
/opt/atd/nested-labvm/services/overlayStartup.sh

TOPOLOGY=$(python3 -m shyaml get-value topology < /etc/atd/ACCESS_INFO.yaml)
case "$TOPOLOGY" in
    campus|dual-datacenter|unified) ;;
    *)
        echo "No default Containerlab topology is defined for $TOPOLOGY; Containerlab is ready for manual labs."
        exit 0
        ;;
esac

CLAB_DIR=/home/arista/containerlab
TOPO_FILE="$CLAB_DIR/atd-${TOPOLOGY}.clab.yml"
MARKER="/etc/atd/.clab-${TOPOLOGY}-deployed"
mkdir -p "$CLAB_DIR" /var/lib/atd-containerlab/nodes
python3 /opt/atd/nested-labvm/services/clabTopology.py --output "$TOPO_FILE"
chown -R arista:arista "$CLAB_DIR"

if [[ ! -f "$MARKER" ]]; then
    TOKEN=$(curl -fsS -H 'Metadata-Flavor: Google' \
        'http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token' \
        | python3 -c 'import json,sys; print(json.load(sys.stdin)["access_token"])')
    printf '%s' "$TOKEN" | docker login --username oauth2accesstoken --password-stdin https://us.gcr.io
    unset TOKEN
    containerlab deploy --topo "$TOPO_FILE"
    touch "$MARKER"
fi

echo "Default $TOPOLOGY Containerlab topology is deployed. Its nodes use 172.20.20.0/24 for access from code-server and to CloudVision."
