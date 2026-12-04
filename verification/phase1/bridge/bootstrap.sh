#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/../../.."
test "$(git branch --show-current)" = dev
test -z "$(git status --porcelain --untracked-files=no)"
test -f .deploy/runtime-k8s/cluster.env
set -a; source .deploy/runtime-k8s/cluster.env; set +a
test "${CBLIP_RUNTIME_ROOT:0:1}" = /
test -d "$CBLIP_RUNTIME_ROOT/data/projects/a"
test -s .deploy/lab_password_hash
mkdir -p .deploy/runtime-bridge/{state,secrets,evidence}
chmod 700 .deploy/runtime-bridge/secrets
if [[ ! -s .deploy/runtime-bridge/secrets/token ]]; then
  python3 -c 'import secrets; print(secrets.token_urlsafe(32))' > .deploy/runtime-bridge/secrets/token
  chmod 600 .deploy/runtime-bridge/secrets/token
fi
export CBLIP_BRIDGE_IMAGE="cblip-bridge-lab:$(git rev-parse --short=12 HEAD)"
bridge_base="cblip-bridge-base:$(git rev-parse --short=12 HEAD)"
docker build -f deploy/Dockerfile.lab -t "$bridge_base" .
docker build -f verification/phase1/bridge/Dockerfile --build-arg "CBLIP_LAB_BASE=$bridge_base" -t "$CBLIP_BRIDGE_IMAGE" .
docker exec cblip-runtime-k3s kubectl wait node/cblip-runtime-node --for=condition=Ready --timeout=30s
docker exec cblip-runtime-k3s kubectl wait node/cblip-runtime-node --for=condition=DiskPressure=false --timeout=30s
docker cp verification/phase1/bridge/gateway.yaml cblip-runtime-k3s:/tmp/cblip-bridge-gateway.yaml
docker exec cblip-runtime-k3s kubectl apply -f /tmp/cblip-bridge-gateway.yaml
docker exec cblip-runtime-k3s kubectl -n cblip-runtime rollout status deployment/gateway-bridge --timeout=90s
docker compose -f verification/phase1/bridge/compose.yaml config --quiet
docker compose -f verification/phase1/bridge/compose.yaml up -d --wait --wait-timeout 120
printf 'CBLIP_BRIDGE_IMAGE=%s\n' "$CBLIP_BRIDGE_IMAGE" > .deploy/runtime-bridge/release.env
git rev-parse HEAD > .deploy/runtime-bridge/evidence/source-commit
docker inspect "$CBLIP_BRIDGE_IMAGE" --format '{{.Id}}' > .deploy/runtime-bridge/evidence/image-id
echo 'Remote-runtime verification lab ready: http://192.168.0.24:18766/runtime/lab'
