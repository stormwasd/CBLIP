"""Real EG HTTP + WebSocket + Kubernetes probe. No production task API implied."""
import json
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path

import httpx
import websocket

ROOT = Path(__file__).resolve().parent
BASE_URL = os.environ.get('CBLIP_GATEWAY_URL', 'http://127.0.0.1:18765').rstrip('/')
NAMESPACE = os.environ.get('CBLIP_RUNTIME_NAMESPACE', 'cblip-phase1')


def kubectl(*args):
    command = ['docker', 'exec', os.environ.get('CBLIP_CLUSTER_CONTAINER', 'cblip-runtime-k3s'),
               'kubectl', '-n', NAMESPACE, *args]
    if sys.platform == 'win32':
        command = ['wsl', '-d', 'Ubuntu-22.04', '--', *command]
    result = subprocess.run(
        command,
        capture_output=True, timeout=60,
    )
    output = result.stdout.decode("utf-8", errors="replace").replace("\x00", "")
    expected_denial = args[:2] == ("auth", "can-i") and output.strip() == "no"
    if result.returncode and not expected_denial:
        raise RuntimeError("kubectl failed: " + output[:200])
    return output


class Gateway:
    def __init__(self):
        token_file = os.environ.get('CBLIP_GATEWAY_TOKEN_FILE')
        token = (Path(token_file).read_text().strip() if token_file else
                 json.loads((ROOT / '.runtime/gateway-auth.json').read_text())['token'])
        self.token = token
        self.http = httpx.Client(base_url=BASE_URL, trust_env=False,
                                 headers={"Authorization": "token " + token}, timeout=75)
        self.owned = set()

    def create(self, name=None):
        response = self.http.post("/api/kernels", json={
            "name": name or os.environ.get('CBLIP_KERNEL_NAME', 'python_kubernetes'), "env": {"KERNEL_USERNAME": "phase1"}
        })
        if response.status_code != 201:
            raise RuntimeError("Kernel create failed: " + str(response.status_code) + " " + response.text[-1400:])
        kid = response.json()["id"]
        self.owned.add(kid)
        return kid

    def execute(self, kid, code, timeout=35):
        ws = websocket.create_connection(
            f"{BASE_URL.replace('https://', 'wss://').replace('http://', 'ws://')}/api/kernels/{kid}/channels",
            header=["Authorization: token " + self.token], timeout=timeout,
            suppress_origin=True, http_no_proxy=["127.0.0.1"],
        )
        msg_id = uuid.uuid4().hex
        message = {
            "header": {"msg_id": msg_id, "username": "phase1", "session": uuid.uuid4().hex,
                       "msg_type": "execute_request", "version": "5.3"},
            "parent_header": {}, "metadata": {}, "channel": "shell",
            "content": {"code": code, "silent": False, "store_history": True,
                        "user_expressions": {}, "allow_stdin": False, "stop_on_error": True},
            "buffers": [],
        }
        outputs, reply, idle = [], None, False
        deadline = time.monotonic() + timeout
        try:
            ws.send(json.dumps(message))
            while reply is None or not idle:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("Dispatched execution unknown; DO NOT replay automatically")
                ws.settimeout(remaining)
                raw = ws.recv()
                if isinstance(raw, bytes):
                    continue
                msg = json.loads(raw)
                if msg.get("parent_header", {}).get("msg_id") != msg_id:
                    continue
                kind = msg.get("msg_type") or msg["header"]["msg_type"]
                content = msg["content"]
                if kind == "execute_reply":
                    reply = content
                elif kind == "status" and content["execution_state"] == "idle":
                    idle = True
                elif kind in {"stream", "execute_result", "error"}:
                    outputs.append(content)
            if reply["status"] != "ok":
                raise RuntimeError("Python execution failed: " + str(reply))
            return outputs
        finally:
            ws.close()

    def delete(self, kid):
        r = self.http.delete("/api/kernels/" + kid)
        if r.status_code not in {204, 404}:
            raise RuntimeError("Kernel cleanup failed: " + str(r.status_code))
        # EG may acknowledge deletion while its Pod is still terminating.
        # A replacement must not run against the same files until the old
        # process is confirmed absent; HTTP 204 alone is not a stop fence.
        deadline = time.monotonic() + 45
        while True:
            pods = json.loads(kubectl('get', 'pods', '-l', 'kernel_id='+kid, '-o', 'json'))
            if not pods['items']:
                break
            if time.monotonic() >= deadline:
                raise RuntimeError('Kernel Pod termination unconfirmed; recovery must remain blocked')
            time.sleep(0.3)
        self.owned.discard(kid)


def main():
    report = {"status": "FAIL", "scope": "Real single-node EG/Kubernetes feasibility; hostPath persistence only. No NFS/RWX, business SSO, multi-node HA, task idempotency or production capacity claim.", "checks": []}
    gateway = Gateway()

    def passed(name, **measure):
        report["checks"].append({"name": name, "status": "PASS", **measure})

    try:
        response = httpx.get("http://127.0.0.1:18765/api/kernelspecs", trust_env=False, timeout=10)
        assert response.status_code in {401, 403}, "Anonymous gateway request should be rejected"
        response = gateway.http.get("/api/kernelspecs")
        response.raise_for_status()
        assert "python_kubernetes" in response.json()["kernelspecs"]
        passed("Authenticated discovery and anonymous access rejection")
        started = time.monotonic()
        kid = gateway.create()
        passed("EG created a real Kubernetes kernel Pod", startup_ms=round((time.monotonic() - started)*1000, 1))
        gateway.execute(kid, "a = 42\ndef double(x):\n    return 2*x\n"
                             "from pathlib import Path\nPath('/workspace/result.json').write_text('42')\n"
                             "assert not Path('/var/run/secrets/kubernetes.io/serviceaccount/token').exists()\n"
                             "assert not Path('/cblip-phase1/project-b/private.txt').exists()")
        passed("Remote Python execution, file write and no service-account token/unrelated mount")
        gateway.execute(kid, "assert double(a) == 84")
        passed("Multiple API calls retain the same Python state")
        cp = "/workspace/checkpoint-probe.pkl"
        gateway.execute(kid, "import dill,hashlib,json\n"
                             f"with open({cp!r},'wb') as f: dill.dump({{'a':a,'double':double}},f,recurse=True)\n"
                             f"Path({cp!r}+'.sha256').write_text(hashlib.sha256(Path({cp!r}).read_bytes()).hexdigest())")
        gateway.delete(kid)
        kid = gateway.create()
        restore_code = (
            "from pathlib import Path\nimport dill,hashlib\n"
            f"assert hashlib.sha256(Path({cp!r}).read_bytes()).hexdigest() == Path({cp!r}+'.sha256').read_text()\n"
            f"with open({cp!r},'rb') as f: globals().update(dill.load(f))\n"
            "assert double(a) == 84\nassert Path('/workspace/result.json').read_text() == '42'"
        )
        started = time.monotonic()
        gateway.execute(kid, restore_code)
        passed("Kernel deletion/recreation preserves file and restores variables/functions", restore_execution_ms=round((time.monotonic()-started)*1000,1))
        pods = json.loads(kubectl("get", "pods", "-l", "kernel_id="+kid, "-o", "json"))
        assert len(pods["items"]) == 1
        pod_name = pods["items"][0]["metadata"]["name"]
        kubectl("delete", "pod", pod_name, "--grace-period=0", "--force", "--wait=false")
        # Kill before submitting any new code: this test does not claim safe replay of unknown side effects.
        try:
            gateway.delete(kid)
        except RuntimeError:
            pass
        kid = gateway.create()
        gateway.execute(kid, restore_code)
        passed("Abrupt Pod loss recovers last saved state into a newly created Kernel")
        gateway.execute(kid, f"Path({cp!r}).write_bytes(b'corrupted')")
        try:
            gateway.execute(kid, restore_code)
        except RuntimeError as error:
            assert "AssertionError" in str(error)
        else:
            raise AssertionError("Corrupt checkpoint was accepted")
        passed("Corrupted remote checkpoint rejected before deserialization")
        assert kubectl("auth", "can-i", "list", "secrets", "--as=system:serviceaccount:cblip-phase1:gateway").strip() == "no"
        passed("Gateway service account has no secrets-list permission")
        report["status"] = "PASS"
    except Exception as error:
        report["error"] = str(error)
    finally:
        for kid in list(gateway.owned):
            try:
                gateway.delete(kid)
            except Exception as error:
                report.setdefault("cleanup_errors", []).append(str(error))
        gateway.http.close()
        (ROOT / "evidence").mkdir(exist_ok=True)
        (ROOT / "evidence/gateway-validation.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps(report, indent=2))
    return 0 if report["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
