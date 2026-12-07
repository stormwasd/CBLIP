#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/../.."
test "$(git branch --show-current)" = dev
test -z "$(git status --porcelain --untracked-files=no)"
source_commit="$(git rev-parse HEAD)"
image="cblip-tasks-viewer:$(git rev-parse --short=12 HEAD)"
docker build -f deploy/compute/Dockerfile.jupyter --build-arg CBLIP_JUPYTER_BASE=cblip-tasks-jupyter-base:verified -t "$image" .
docker save "$image" | docker exec -i cblip-runtime-k3s ctr images import -
docker exec cblip-runtime-k3s kubectl -n cblip-tasks set image deployment/viewer-a "viewer-a=$image"
docker exec cblip-runtime-k3s kubectl -n cblip-tasks patch deployment/viewer-a --type=merge -p \
  "{\"spec\":{\"template\":{\"metadata\":{\"annotations\":{\"cblip.io/source\":\"$source_commit\"}}}}}"
docker exec cblip-runtime-k3s kubectl -n cblip-tasks rollout status deployment/viewer-a --timeout=120s
python3 - <<'PY'
import time,urllib.request
opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
for attempt in range(30):
    try:
        with opener.open('http://192.168.0.24:18768/tasks/login',timeout=3) as r:assert r.status==200
        break
    except Exception:
        if attempt==29:raise
        time.sleep(1)
print('Read-only viewer ready; task API, Worker, gateways and active Kernels were not redeployed')
PY
