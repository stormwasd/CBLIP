#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/../.."
test "$(git branch --show-current)" = dev
test -z "$(git status --porcelain --untracked-files=no)"
# Refuse to replace the task runtime while an owned operation may still run.
# An administrator must finish/reconcile tasks first; deployment is not failover.
preflight() {
if docker inspect cblip-tasks-mysql >/dev/null 2>&1; then
  state="$(docker exec cblip-tasks-mysql sh -c 'MYSQL_PWD="$(cat /run/secrets/root_password)" mysql -uroot --batch --skip-column-names cblip_tasks -e "SELECT (SELECT COUNT(*) FROM kernel_bindings WHERE state <> '\''CLOSED'\'') active_bindings, (SELECT COUNT(*) FROM executions WHERE state IN ('\''QUEUED'\'','\''PREPARING'\'','\''DISPATCHING'\'','\''RUNNING'\'')) pending_executions, (SELECT COUNT(*) FROM operations WHERE state IN ('\''PENDING'\'','\''RUNNING'\'')) pending_operations"')"
  read -r active_bindings pending_executions pending_operations <<<"$state"
  test "$active_bindings" = 0 || { echo 'Active or uncertain bindings exist; refuse deployment'; exit 1; }
  test "$pending_executions" = 0 || { echo 'Pending executions exist; refuse deployment'; exit 1; }
  test "$pending_operations" = 0 || { echo 'Pending operations exist; refuse deployment'; exit 1; }
fi
}
preflight
set -a; source .deploy/runtime-k8s/cluster.env; set +a
export CBLIP_TASK_ROOT="$CBLIP_RUNTIME_ROOT/data/managed"
test "${CBLIP_TASK_ROOT:0:1}" = /
mkdir -p "$CBLIP_TASK_ROOT/projects/a" "$CBLIP_TASK_ROOT/projects/b" "$CBLIP_TASK_ROOT/checkpoints" .deploy/compute/evidence
chmod 700 "$CBLIP_TASK_ROOT/checkpoints"
chmod 700 "$CBLIP_TASK_ROOT/projects/a" "$CBLIP_TASK_ROOT/projects/b"
export TASK_COMMIT="$(git rev-parse HEAD)"
export TASK_API_IMAGE="cblip-compute:$(git rev-parse --short=12 HEAD)"
export TASK_JUPYTER_IMAGE="cblip-tasks-jupyter:$(git rev-parse --short=12 HEAD)"
bridge_base="$(docker inspect cblip-runtime-bridge-lab --format '{{.Image}}')"
docker tag "$bridge_base" cblip-tasks-jupyter-base:verified
docker build -f services/compute/Dockerfile -t "$TASK_API_IMAGE" .
docker build -f deploy/compute/Dockerfile.runtime -t cblip-tasks-runtime:stage8-v1 .
docker build -f deploy/compute/Dockerfile.jupyter --build-arg CBLIP_JUPYTER_BASE=cblip-tasks-jupyter-base:verified -t "$TASK_JUPYTER_IMAGE" .
export TASK_RUNTIME_ID="$(docker inspect cblip-tasks-runtime:stage8-v1 --format '{{.Id}}')"
# The local database image is fixed by its actual cached immutable image ID.
export CBLIP_MYSQL_IMAGE="$(docker inspect mysql:8.4 --format '{{.Id}}')"
export TASK_MYSQL_IP=127.0.0.1
python3 deploy/compute/prepare.py
docker compose -f deploy/compute/mysql.compose.yaml up -d --wait --wait-timeout 150
export TASK_MYSQL_IP="$(docker inspect cblip-tasks-mysql --format '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}')"
python3 deploy/compute/prepare.py
# Only needed when first adding host ports. Assert no running probe Kernels
# and stop the owned retained demo explicitly before the first bootstrap.
if ! docker inspect cblip-runtime-k3s --format '{{json .HostConfig.PortBindings}}' | grep -q '18767'; then
  count="$(docker exec cblip-runtime-k3s kubectl get pods -A -l component=kernel -o json | python3 -c 'import sys,json; print(len(json.load(sys.stdin)["items"]))')"
  test "$count" = 0 || { echo 'Active Kernel Pods exist; refuse cluster port update'; exit 1; }
  docker compose -f verification/phase1/runtime/compose.yaml -f deploy/compute/ports.compose.yaml up -d
fi
for attempt in $(seq 1 40); do
  if docker exec cblip-runtime-k3s kubectl get node cblip-runtime-node >/dev/null 2>&1; then break; fi
  test "$attempt" != 40 || { echo 'K3s API did not become reachable'; exit 1; }
  sleep 2
done
docker exec cblip-runtime-k3s kubectl wait node/cblip-runtime-node --for=condition=Ready --timeout=60s
docker exec cblip-runtime-k3s kubectl wait node/cblip-runtime-node --for=condition=DiskPressure=false --timeout=30s
if [[ -f .deploy/coredns-image.tar ]]; then
  docker exec -i cblip-runtime-k3s ctr images import - < .deploy/coredns-image.tar
  docker exec cblip-runtime-k3s kubectl -n kube-system rollout restart deployment/coredns
fi
docker exec cblip-runtime-k3s kubectl -n kube-system rollout status deployment/coredns --timeout=90s
for image in "$TASK_API_IMAGE" "$TASK_JUPYTER_IMAGE" cblip-tasks-runtime:stage8-v1; do
  docker save "$image" | docker exec -i cblip-runtime-k3s ctr images import -
done
preflight
kubectl=(docker exec -i cblip-runtime-k3s kubectl)
"${kubectl[@]}" create namespace cblip-tasks --dry-run=client -o yaml | "${kubectl[@]}" apply -f -
for suffix in a b; do
  docker cp ".deploy/compute/secrets/backend/project-$suffix" "cblip-runtime-k3s:/tmp/backend-$suffix"
  "${kubectl[@]}" -n cblip-tasks create secret generic "backend-$suffix" --from-file=token="/tmp/backend-$suffix" --dry-run=client -o yaml | "${kubectl[@]}" apply -f -
done
docker cp .deploy/lab_password_hash cblip-runtime-k3s:/tmp/tasks-viewer-hash
"${kubectl[@]}" -n cblip-tasks create secret generic viewer-auth --from-file=password_hash=/tmp/tasks-viewer-hash --dry-run=client -o yaml | "${kubectl[@]}" apply -f -
docker cp .deploy/compute/config/runtime.json cblip-runtime-k3s:/tmp/tasks-runtime.json
"${kubectl[@]}" -n cblip-tasks create configmap compute-config --from-file=runtime.json=/tmp/tasks-runtime.json --dry-run=client -o yaml | "${kubectl[@]}" apply -f -
docker cp .deploy/compute/secrets/auth/grants.json cblip-runtime-k3s:/tmp/tasks-grants.json
"${kubectl[@]}" -n cblip-tasks create secret generic compute-auth --from-file=grants.json=/tmp/tasks-grants.json --dry-run=client -o yaml | "${kubectl[@]}" apply -f -
docker cp .deploy/compute/secrets/db/password cblip-runtime-k3s:/tmp/tasks-db-password
"${kubectl[@]}" -n cblip-tasks create secret generic compute-db --from-file=password=/tmp/tasks-db-password --dry-run=client -o yaml | "${kubectl[@]}" apply -f -
docker cp .deploy/compute/secrets/checkpoint/key cblip-runtime-k3s:/tmp/tasks-checkpoint-key
"${kubectl[@]}" -n cblip-tasks create secret generic checkpoint-key --from-file=key=/tmp/tasks-checkpoint-key --dry-run=client -o yaml | "${kubectl[@]}" apply -f -
docker exec cblip-runtime-k3s rm /tmp/tasks-checkpoint-key
"${kubectl[@]}" -n cblip-tasks create secret generic compute-backends --from-file=project-a=/tmp/backend-a --from-file=project-b=/tmp/backend-b --dry-run=client -o yaml | "${kubectl[@]}" apply -f -
docker exec cblip-runtime-k3s rm /tmp/backend-a /tmp/backend-b /tmp/tasks-viewer-hash /tmp/tasks-grants.json /tmp/tasks-db-password
docker cp .deploy/compute/resources.json cblip-runtime-k3s:/tmp/tasks-resources.json
"${kubectl[@]}" -n cblip-tasks delete job/schema-0006 --ignore-not-found --wait=true
"${kubectl[@]}" apply -f /tmp/tasks-resources.json
"${kubectl[@]}" -n cblip-tasks wait job/schema-0006 --for=condition=complete --timeout=120s
for name in gateway-a gateway-b jupyter-a jupyter-b viewer-a api worker; do
  "${kubectl[@]}" -n cblip-tasks rollout status "deployment/$name" --timeout=120s
done
# Pod readiness may precede NodePort propagation. Probe reads only; do not
# start task submission or a fault injector until the actual entries respond.
python3 - <<'PY'
import time
import urllib.request
opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
for url in ('http://192.168.0.24:18767/readyz','http://192.168.0.24:18768/tasks/login'):
    deadline=time.monotonic()+60
    while True:
        try:
            with opener.open(url,timeout=3) as response:
                if response.status!=200:raise RuntimeError('Entry not ready')
            break
        except Exception:
            if time.monotonic()>=deadline:raise RuntimeError('Public project entry did not become ready: '+url) from None
            time.sleep(1)
print('External task API and viewer entries ready')
PY
printf 'TASK_API_IMAGE=%s\nTASK_JUPYTER_IMAGE=%s\nCBLIP_MYSQL_IMAGE=%s\nCBLIP_TASK_ROOT=%s\n' "$TASK_API_IMAGE" "$TASK_JUPYTER_IMAGE" "$CBLIP_MYSQL_IMAGE" "$CBLIP_TASK_ROOT" > .deploy/compute/release.env
git rev-parse HEAD > .deploy/compute/evidence/source-commit
echo 'Compute API: http://192.168.0.24:18767 ; read-only project-A viewer: http://192.168.0.24:18768/tasks/lab'
