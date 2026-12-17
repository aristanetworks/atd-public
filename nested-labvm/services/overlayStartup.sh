#!/bin/bash
set -euo pipefail

ACCESS_INFO=/etc/atd/ACCESS_INFO.yaml
STATE_URL="https://us-central1-$(python3 -m shyaml get-value project < "$ACCESS_INFO").cloudfunctions.net/atd-state"
NAME=$(python3 -m shyaml get-value name < "$ACCESS_INFO")
ZONE=$(python3 -m shyaml get-value zone < "$ACCESS_INFO")
ROLE=$(python3 -m shyaml get-value atd_role < "$ACCESS_INFO")
CLAB_ENABLED=$(python3 -m shyaml get-value clab < "$ACCESS_INFO" 2>/dev/null | tr '[:upper:]' '[:lower:]' || true)

firewall-cmd --zone=public --add-rich-rule='rule family="ipv4" source address="10.128.0.0/9" port port="4789" protocol="udp" accept' --permanent || true
firewall-cmd --reload || true

if [[ "$ROLE" == "nodes" ]]; then
    SELF_INSTANCE="${NAME}-eos"
    PEERS=("${NAME}-cvp")
    [[ "$CLAB_ENABLED" == "true" ]] && PEERS+=("${NAME}-clab")
elif [[ "$ROLE" == "cvp" ]]; then
    SELF_INSTANCE="${NAME}-cvp"
    PEERS=("${NAME}-eos")
elif [[ "$ROLE" == "clab" ]]; then
    SELF_INSTANCE="${NAME}-clab"
    PEERS=("${NAME}-eos")
else
    echo "Unknown overlay role: $ROLE" >&2
    exit 1
fi

state_for() {
    local instance="$1"
    curl -fsS --retry 6 --retry-delay 5 "$STATE_URL?function=state&instance=${instance}&zone=${ZONE}"
}

wait_for_ip() {
    local instance="$1"
    local ip=""
    until [[ -n "$ip" ]]; do
        ip=$(state_for "$instance" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("privateIP", ""))' || true)
        [[ -n "$ip" ]] || sleep 10
    done
    printf '%s' "$ip"
}

SELF_IP=$(wait_for_ip "$SELF_INSTANCE")
index=10
for peer in "${PEERS[@]}"; do
    PEER_IP=$(wait_for_ip "$peer")
    ip link del "vxlan${index}" 2>/dev/null || true
    ip link add "vxlan${index}" type vxlan id 10 local "$SELF_IP" remote "$PEER_IP" dstport 4789
    brctl addif vmgmt "vxlan${index}"
    ip link set "vxlan${index}" mtu 1410 up
    index=$((index + 1))
done

iptables -t mangle -C FORWARD -p tcp --tcp-flags SYN,RST SYN -s 192.168.0.0/24 -j TCPMSS --set-mss 1370 2>/dev/null || iptables -t mangle -A FORWARD -p tcp --tcp-flags SYN,RST SYN -s 192.168.0.0/24 -j TCPMSS --set-mss 1370
iptables -t mangle -C FORWARD -p tcp --tcp-flags SYN,RST SYN -d 192.168.0.0/24 -j TCPMSS --set-mss 1370 2>/dev/null || iptables -t mangle -A FORWARD -p tcp --tcp-flags SYN,RST SYN -d 192.168.0.0/24 -j TCPMSS --set-mss 1370
iptables -t mangle -C FORWARD -p tcp --tcp-flags SYN,RST SYN -s 172.20.20.0/24 -j TCPMSS --set-mss 1370 2>/dev/null || iptables -t mangle -A FORWARD -p tcp --tcp-flags SYN,RST SYN -s 172.20.20.0/24 -j TCPMSS --set-mss 1370
iptables -t mangle -C FORWARD -p tcp --tcp-flags SYN,RST SYN -d 172.20.20.0/24 -j TCPMSS --set-mss 1370 2>/dev/null || iptables -t mangle -A FORWARD -p tcp --tcp-flags SYN,RST SYN -d 172.20.20.0/24 -j TCPMSS --set-mss 1370

if [[ "$ROLE" == "nodes" && "$CLAB_ENABLED" == "true" ]]; then
    ip route replace 172.20.20.0/24 via 192.168.0.2 dev vmgmt
    iptables -C FORWARD -i br-+ -o vmgmt -d 172.20.20.0/24 -j ACCEPT 2>/dev/null || iptables -I FORWARD -i br-+ -o vmgmt -d 172.20.20.0/24 -j ACCEPT
    iptables -C FORWARD -i vmgmt -o br-+ -m conntrack --ctstate RELATED,ESTABLISHED -j ACCEPT 2>/dev/null || iptables -I FORWARD -i vmgmt -o br-+ -m conntrack --ctstate RELATED,ESTABLISHED -j ACCEPT
    iptables -t nat -C POSTROUTING -o vmgmt -d 172.20.20.0/24 -j MASQUERADE 2>/dev/null || iptables -t nat -A POSTROUTING -o vmgmt -d 172.20.20.0/24 -j MASQUERADE
    iptables -t nat -C POSTROUTING -o vmgmt -d 192.168.0.2/32 -j MASQUERADE 2>/dev/null || iptables -t nat -A POSTROUTING -o vmgmt -d 192.168.0.2/32 -j MASQUERADE
fi

if [[ "$ROLE" == "clab" ]]; then
    sysctl -w net.ipv4.ip_forward=1
    iptables -C FORWARD -i br-+ -o vmgmt -d 192.168.0.0/24 -j ACCEPT 2>/dev/null || iptables -I FORWARD -i br-+ -o vmgmt -d 192.168.0.0/24 -j ACCEPT
    iptables -C FORWARD -i vmgmt -o br-+ -m conntrack --ctstate RELATED,ESTABLISHED -j ACCEPT 2>/dev/null || iptables -I FORWARD -i vmgmt -o br-+ -m conntrack --ctstate RELATED,ESTABLISHED -j ACCEPT
    iptables -t nat -C POSTROUTING -s 172.20.20.0/24 -o vmgmt -j MASQUERADE 2>/dev/null || iptables -t nat -A POSTROUTING -s 172.20.20.0/24 -o vmgmt -j MASQUERADE
fi

touch /etc/atd/.overlay-ready
