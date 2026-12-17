#!/bin/bash
set -euo pipefail

BRANCH=$(python3 -m shyaml get-value atd-public-branch < /etc/atd/ATD_REPO.yaml)
REPO=$(python3 -m shyaml get-value public-repo < /etc/atd/ATD_REPO.yaml 2>/dev/null || true)
[[ -n "$REPO" ]] || REPO="https://github.com/aristanetworks/atd-public.git"

if [[ ! -d /opt/atd/.git ]]; then
    rm -rf /opt/atd
    git clone --branch "$BRANCH" --single-branch "$REPO" /opt/atd
else
    cd /opt/atd
    git remote set-url origin "$REPO"
    git fetch origin "$BRANCH"
    git checkout "$BRANCH"
    git reset --hard "origin/$BRANCH"
fi

install -m 0755 /opt/atd/nested-labvm/services/overlayStartup.sh /usr/local/bin/overlayStartup.sh
install -m 0755 /opt/atd/nested-labvm/services/clabUpdate.sh /usr/local/bin/clabUpdate.sh
install -m 0755 /opt/atd/nested-labvm/services/clabStartup.sh /usr/local/bin/clabStartup.sh
/usr/local/bin/clabStartup.sh
