#!/usr/bin/env bash
# Isolated single-node verification, not a production Kubernetes installation.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/../../.."
test "$(git branch --show-current)" = dev
if [[ -n "$(git status --porcelain --untracked-files=no)" ]]; then
  echo 'Tracked source files contain local edits; refusing deployment.' >&2; exit 1
fi
mkdir -p .deploy/runtime-k8s/{evidence,secrets}
if [[ -f .deploy/runtime-k8s/cluster.env ]]; then
  set -a; source .deploy/runtime-k8s/cluster.env; set +a
fi
runtime_root="${CBLIP_RUNTIME_ROOT:-$PWD/.deploy/runtime-k8s}"
test "${runtime_root:0:1}" = / || { echo 'Runtime root must be absolute'; exit 1; }
mkdir -p "$runtime_root/k3s" "$runtime_root/kubelet" "$runtime_root/data/projects/a" "$runtime_root/data/projects/b"
chmod 700 .deploy/runtime-k8s/secrets
if [[ ! -s .deploy/runtime-k8s/secrets/token ]]; then
  python3 -c 'import secrets; print(secrets.token_urlsafe(32))' > .deploy/runtime-k8s/secrets/token
  chmod 600 .deploy/runtime-k8s/secrets/token
fi
if [[ ! -f "$runtime_root/data/projects/b/private.txt" ]]; then
  printf 'project-b-private\n' > "$runtime_root/data/projects/b/private.txt"
fi
# Both verification identity and non-root runtime use uid1000; validate explicitly.
test "$(id -u)" = 1000 || { echo 'This fixture requires uid1000 or explicit ownership adaptation.' >&2; exit 1; }
chmod 700 "$runtime_root/data/projects/a" "$runtime_root/data/projects/b"
compose=(docker compose -f verification/phase1/runtime/compose.yaml)
"${compose[@]}" config --quiet
"${compose[@]}" up -d
for attempt in $(seq 1 30); do
  if docker exec cblip-runtime-k3s kubectl get node cblip-runtime-node -o jsonpath='{.status.conditions[?(@.type=="Ready")].status}' 2>/dev/null | grep -q '^True$'; then break; fi
  if [[ "$attempt" == 30 ]]; then echo 'Cluster failed to become Ready'; exit 1; fi
  sleep 2
done
docker exec cblip-runtime-k3s kubectl wait node/cblip-runtime-node --for=condition=Ready --timeout=30s
docker exec cblip-runtime-k3s kubectl wait node/cblip-runtime-node --for=condition=DiskPressure=false --timeout=90s
# Optional offline sandbox image, transferred from a trusted image source.
if [[ -f .deploy/pause-image.tar ]]; then
  docker exec -i cblip-runtime-k3s ctr images import - < .deploy/pause-image.tar
fi
python3 verification/phase1/fetch_launchers.py
docker build -f verification/phase1/runtime/Dockerfile -t cblip-runtime:phase1 verification/phase1
docker save cblip-runtime:phase1 | docker exec -i cblip-runtime-k3s ctr images import -
docker cp verification/phase1/runtime/resources.yaml cblip-runtime-k3s:/tmp/cblip-runtime.yaml
docker exec cblip-runtime-k3s kubectl apply -f /tmp/cblip-runtime.yaml
docker cp .deploy/runtime-k8s/secrets/token cblip-runtime-k3s:/tmp/cblip-runtime-token
docker exec cblip-runtime-k3s sh -c 'kubectl -n cblip-runtime create secret generic gateway-auth --from-file=token=/tmp/cblip-runtime-token --dry-run=client -o yaml | kubectl apply -f -; rm /tmp/cblip-runtime-token'
image_id="$(docker inspect cblip-runtime:phase1 --format '{{.Id}}')"
# Redeploy when the imported fixture image changes, even with the local tag.
image_patch="{\"spec\":{\"template\":{\"metadata\":{\"annotations\":{\"cblip.io/image-id\":\"$image_id\"}}}}}"
docker exec cblip-runtime-k3s kubectl -n cblip-runtime patch deployment gateway --type merge -p "$image_patch"
docker exec cblip-runtime-k3s kubectl -n cblip-runtime rollout status deployment/gateway --timeout=90s
docker cp verification/phase1/runtime/storage-client.yaml cblip-runtime-k3s:/tmp/cblip-storage-client.yaml
docker exec cblip-runtime-k3s kubectl apply -f /tmp/cblip-storage-client.yaml
docker exec cblip-runtime-k3s kubectl -n cblip-runtime patch deployment storage-client --type merge -p "$image_patch"
docker exec cblip-runtime-k3s kubectl -n cblip-runtime rollout status deployment/storage-client --timeout=60s
docker inspect cblip-runtime:phase1 --format '{{.Id}}' > .deploy/runtime-k8s/evidence/runtime-image-id
git rev-parse HEAD > .deploy/runtime-k8s/evidence/source-commit
echo 'Internal EG ready on server loopback 127.0.0.1:18765; not a public business endpoint.'
