#!/usr/bin/env bash
# Ships the committed tree to the server, syncs dependencies with uv and restarts the service.
# Usage: deploy/deploy.sh [ssh-host]
set -euo pipefail
HOST=${1:-xungcp}
UV_VERSION=0.13.12

cd "$(git rev-parse --show-toplevel)"
if [[ -n "$(git status --porcelain)" ]]; then
    echo "warning: uncommitted changes are not deployed, only HEAD ($(git rev-parse --short HEAD))" >&2
fi

git archive --format=tar HEAD | ssh "$HOST" 'sudo rm -rf /opt/huginn.new && sudo mkdir -p /opt/huginn.new && sudo tar -x -C /opt/huginn.new'

ssh "$HOST" sudo bash -s -- "$UV_VERSION" <<'EOF'
set -euo pipefail
UV_VERSION=$1

if ! /usr/local/bin/uv --version 2>/dev/null | grep -q " $UV_VERSION"; then
    echo "installing uv $UV_VERSION"
    tmp=$(mktemp -d)
    trap 'rm -rf "$tmp"' EXIT
    base=https://github.com/astral-sh/uv/releases/download/$UV_VERSION/uv-x86_64-unknown-linux-musl.tar.gz
    curl -fsSL -o "$tmp/uv.tgz" "$base"
    curl -fsSL -o "$tmp/uv.sha256" "$base.sha256"
    echo "$(cut -d' ' -f1 "$tmp/uv.sha256")  $tmp/uv.tgz" | sha256sum -c --quiet -
    tar -xzf "$tmp/uv.tgz" -C "$tmp"
    install -m 755 "$tmp"/uv-x86_64-unknown-linux-musl/uv "$tmp"/uv-x86_64-unknown-linux-musl/uvx /usr/local/bin/
fi

# Swap in the new tree, keeping the virtualenv so the sync is quick.
if [ -d /opt/huginn/.venv ]; then mv /opt/huginn/.venv /opt/huginn.new/.venv; fi
rm -rf /opt/huginn.old
if [ -d /opt/huginn ]; then mv /opt/huginn /opt/huginn.old; fi
mv /opt/huginn.new /opt/huginn

cd /opt/huginn
UV_PYTHON_DOWNLOADS=never UV_PYTHON_PREFERENCE=only-system UV_LINK_MODE=copy \
    /usr/local/bin/uv sync --frozen --no-dev --no-editable --quiet
restorecon -R /opt/huginn 2>/dev/null || true

install -m 644 deploy/huginn.service /etc/systemd/system/huginn.service
install -d -m 700 /etc/huginn
systemctl daemon-reload
if [ -f /etc/huginn/huginn.env ]; then
    systemctl enable --quiet huginn
    systemctl restart huginn
    sleep 3
    systemctl --no-pager --lines=15 status huginn || true
else
    echo "missing /etc/huginn/huginn.env (see .env.example); service not started"
fi
EOF
