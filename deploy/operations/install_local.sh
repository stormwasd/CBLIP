#!/usr/bin/env bash
# Install only the CBLIP endpoint-reconciliation units. Does not restart K3s.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/../.."
test "$(pwd)" = /home/lhj/Work/LLM/CBLIP
test "$(git branch --show-current)" = dev
test -z "$(git status --porcelain --untracked-files=no)"
for name in cblip-reconcile.service cblip-reconcile.timer; do
  if [[ -f "/etc/systemd/system/$name" ]] && ! grep -q 'CBLIP' "/etc/systemd/system/$name"; then
    echo "Refuse unrelated unit: $name" >&2; exit 1
  fi
  sudo -n install -o root -g root -m 0644 "deploy/operations/$name" "/etc/systemd/system/$name"
done
sudo -n systemctl daemon-reload
sudo -n systemctl enable --now cblip-reconcile.timer
sudo -n systemctl start cblip-reconcile.service
systemctl show cblip-reconcile.service -p Result -p ExecMainStatus
