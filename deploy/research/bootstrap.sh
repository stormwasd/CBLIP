#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/../.."
test "$(git branch --show-current)" = dev
test -z "$(git status --porcelain --untracked-files=no)"
if docker exec cblip-runtime-k3s kubectl get namespace cblip-research >/dev/null 2>&1; then
  running="$(docker exec cblip-runtime-k3s kubectl -n cblip-research get pods -l component=singleuser-server -o json | python3 -c 'import json,sys;print(len(json.load(sys.stdin)["items"]))')"
  test "$running" = 0 || { echo 'Research user Pods exist: preserve work and stop owned user servers before updating'; exit 1; }
fi
set -a; source .deploy/runtime-k8s/cluster.env; set +a
export RESEARCH_COMMIT="$(git rev-parse HEAD)"
export RESEARCH_IMAGE="cblip-research:$(git rev-parse --short=12 HEAD)"
export RESEARCH_PROXY_IMAGE="cblip-research-proxy:$(git rev-parse --short=12 HEAD)"
export RESEARCH_INGRESS_IMAGE="$(docker inspect public.ecr.aws/docker/library/nginx:1.28-alpine --format '{{.Id}}')"
mkdir -p .deploy/research/evidence "$CBLIP_RUNTIME_ROOT/data/research/hub-state"
chmod 700 "$CBLIP_RUNTIME_ROOT/data/research/hub-state"
docker build -f deploy/research/Dockerfile -t "$RESEARCH_IMAGE" .
docker build -f deploy/research/Dockerfile.proxy -t "$RESEARCH_PROXY_IMAGE" .
if test -f .deploy/research/overrides.json; then
  quota="$(python3 -c 'import json;print(json.load(open(".deploy/research/overrides.json")).get("storage_hard_quota_enforced",False))')"
  gpu="$(python3 -c 'import json;v=json.load(open(".deploy/research/overrides.json"));print(v.get("gpu_local_setup",v.get("gpu_enabled",False)))')"
  if test "$quota" = True; then python3 deploy/research/storage_setup.py; fi
  if test "$gpu" = True; then python3 deploy/research/gpu_setup.py; fi
fi
python3 deploy/research/prepare.py
python3 - <<'PY'
import json,os
from pathlib import Path
root=Path(os.environ['CBLIP_RUNTIME_ROOT'])/'data/research/homes'
for user in json.loads(Path('.deploy/research/secrets/users.json').read_text()):
    path=root/user;path.mkdir(parents=True,exist_ok=True);path.chmod(0o700)
PY
for image in "$RESEARCH_IMAGE" "$RESEARCH_PROXY_IMAGE"; do docker save "$image" | docker exec -i cblip-runtime-k3s ctr images import -; done
k=(docker exec -i cblip-runtime-k3s kubectl -n cblip-research)
docker exec cblip-runtime-k3s kubectl create namespace cblip-research --dry-run=client -o yaml | docker exec -i cblip-runtime-k3s kubectl apply -f -
docker cp .deploy/research/research.json cblip-runtime-k3s:/tmp/cblip-research.json
"${k[@]}" create configmap research-config --from-file=research.json=/tmp/cblip-research.json --dry-run=client -o yaml | "${k[@]}" apply -f -
for file in users.json proxy-token operator-token; do docker cp ".deploy/research/secrets/$file" "cblip-runtime-k3s:/tmp/cblip-research-$file"; done
"${k[@]}" create secret generic research-auth --from-file=users.json=/tmp/cblip-research-users.json --from-file=proxy-token=/tmp/cblip-research-proxy-token --from-file=operator-token=/tmp/cblip-research-operator-token --dry-run=client -o yaml | "${k[@]}" apply -f -
docker exec cblip-runtime-k3s rm /tmp/cblip-research-users.json /tmp/cblip-research-proxy-token /tmp/cblip-research-operator-token
docker cp .deploy/research/resources.json cblip-runtime-k3s:/tmp/cblip-research-resources.json
"${k[@]}" apply -f /tmp/cblip-research-resources.json
"${k[@]}" rollout status deployment/gpu-inventory --timeout=150s
"${k[@]}" rollout restart deployment/proxy
"${k[@]}" rollout status deployment/proxy --timeout=150s
"${k[@]}" rollout restart deployment/hub
"${k[@]}" rollout status deployment/hub --timeout=150s
printf 'RESEARCH_INGRESS_IMAGE=%s\n' "$RESEARCH_INGRESS_IMAGE" > .deploy/research/ingress.env
docker compose --env-file .deploy/research/ingress.env -f deploy/research/ingress.compose.yaml up -d
echo 'Research development entry: http://192.168.0.24:18769 ; individual credentials: .deploy/research/access.json'
