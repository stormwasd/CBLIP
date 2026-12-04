#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
if [[ "$(git branch --show-current)" != dev ]]; then
  echo 'Deployment checkout must be on dev.' >&2
  exit 1
fi
if [[ -n "$(git status --porcelain --untracked-files=no)" ]]; then
  echo 'Tracked server files have local edits; refusing to overwrite.' >&2
  exit 1
fi
if [[ "${1:-}" == --bundle ]]; then
  bundle="${2:?Git bundle path required}"
  expected="${3:?Expected full dev commit required}"
  git bundle verify "$bundle"
  git fetch "$bundle" refs/heads/dev:refs/remotes/origin/dev
  if [[ "$(git rev-parse origin/dev)" != "$expected" ]]; then
    echo 'Bundle dev commit does not match the expected GitHub-pushed commit.' >&2
    exit 1
  fi
else
  timeout 60s git -c http.lowSpeedLimit=1024 -c http.lowSpeedTime=45 fetch origin dev
fi
git merge --ff-only origin/dev
release="dev-$(git rev-parse --short=12 HEAD)"
mkdir -p .deploy/workspace .deploy/state/runtime .deploy/state/config .deploy/state/data .deploy/evidence
chmod 700 .deploy .deploy/state .deploy/workspace
if [[ ! -f .deploy/compose.env ]]; then
  printf 'CBLIP_BIND_IP=192.168.0.24\nCBLIP_HTTP_PORT=18764\n' > .deploy/compose.env
  chmod 600 .deploy/compose.env
fi
export CBLIP_RELEASE="$release"
docker compose --env-file .deploy/compose.env -f deploy/compose.yaml build lab
docker run --rm --user "$(id -u):$(id -g)" \
  --mount "type=bind,src=$PWD/.deploy,dst=/output" \
  "cblip-lab:$release" python /opt/cblip/init_access.py
docker compose --env-file .deploy/compose.env -f deploy/compose.yaml config --quiet
docker compose --env-file .deploy/compose.env -f deploy/compose.yaml up -d --force-recreate --wait --wait-timeout 180
printf '%s\n' "$(git rev-parse HEAD)" > .deploy/deployed-commit
printf 'CBLIP_RELEASE=%s\n' "$release" > .deploy/release.env
chmod 600 .deploy/release.env
docker compose --env-file .deploy/compose.env -f deploy/compose.yaml ps
echo 'Deployed: http://192.168.0.24:18764/'
