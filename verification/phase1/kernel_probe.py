"""Real local-kernel feasibility probe, not a production task coordinator.

An execution whose result is unknown cannot be retried on this probe. It must
be stopped/reconciled before another kernel can be admitted by production code.
"""
from __future__ import annotations

import hashlib
import json
import queue
import sys
import threading
import time
from pathlib import Path

from jupyter_client import KernelManager


class ExecutionUnknown(RuntimeError):
    pass


class KernelExecutionFailed(RuntimeError):
    pass


class Busy(RuntimeError):
    pass


class CheckpointInvalid(RuntimeError):
    pass


class LocalKernel:
    """Use Jupyter's real wire protocol, matching every reply to its request."""

    def __init__(self, workspace: Path, connection_dir: Path):
        self.workspace = workspace.resolve()
        self.workspace.mkdir(parents=True, exist_ok=True)
        connection_dir.mkdir(parents=True, exist_ok=True)
        self.manager = KernelManager(connection_file=str(connection_dir / "kernel.json"))
        self.manager.kernel_spec.argv = [
            sys.executable, "-m", "ipykernel_launcher", "-f", "{connection_file}"
        ]
        self.client = None
        self._lock = threading.Lock()
        self.unknown = False

    def start(self):
        self.manager.start_kernel(cwd=str(self.workspace))
        self.client = self.manager.blocking_client()
        self.client.start_channels()
        self.client.wait_for_ready(timeout=30)
        return self

    def execute(self, code: str, timeout: float = 20) -> dict:
        if self.unknown:
            raise ExecutionUnknown("Previous execution is unknown; no automatic replay")
        if not self._lock.acquire(blocking=False):
            raise Busy("Another operation owns this kernel")
        try:
            message_id = self.client.execute(code, stop_on_error=True)
            deadline = time.monotonic() + timeout
            outputs, idle, reply = [], False, None
            while not idle or reply is None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    self.unknown = True
                    raise ExecutionUnknown("Deadline exceeded after dispatch; result unknown")
                if not self.manager.is_alive():
                    self.unknown = True
                    raise ExecutionUnknown("Kernel disappeared after dispatch")
                try:
                    msg = self.client.get_iopub_msg(timeout=min(0.05, remaining))
                    if msg.get("parent_header", {}).get("msg_id") == message_id:
                        kind, content = msg["header"]["msg_type"], msg["content"]
                        if kind == "status" and content["execution_state"] == "idle":
                            idle = True
                        elif kind in {"stream", "execute_result", "display_data", "error"}:
                            outputs.append({"kind": kind, "content": content})
                except queue.Empty:
                    pass
                if reply is None:
                    try:
                        msg = self.client.get_shell_msg(timeout=0.01)
                        if msg.get("parent_header", {}).get("msg_id") == message_id:
                            reply = msg["content"]
                    except queue.Empty:
                        pass
            if reply.get("status") != "ok":
                raise KernelExecutionFailed(
                    f"{reply.get('ename')}: {reply.get('evalue')}"
                )
            return {"message_id": message_id, "outputs": outputs, "reply": reply}
        finally:
            self._lock.release()

    def stop(self):
        try:
            if self.manager.has_kernel:
                self.manager.shutdown_kernel(now=True)
        finally:
            if self.client:
                self.client.stop_channels()
            self.manager.cleanup_resources()


def digest(path: Path) -> str:
    result = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            result.update(block)
    return result.hexdigest()


class Checkpoints:
    """Probe for explicit state, immutable files, checksum and environment checks.

    The directory is a trusted platform-owned probe location. Hash validation
    detects corruption, not a malicious actor rewriting both manifest and data.
    Production must enforce separate write access and DB-backed VALID records.
    """

    def __init__(self, root: Path, environment: str):
        self.root = root.resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.environment = environment

    def save(self, kernel: LocalKernel, checkpoint_id: str, names: list[str],
             files: list[str], business: dict) -> Path:
        if not checkpoint_id.isascii() or not checkpoint_id.replace("-", "").isalnum():
            raise ValueError("Unsafe checkpoint ID")
        final = self.root / checkpoint_id
        temp = self.root / (checkpoint_id + ".writing")
        if final.exists() or temp.exists():
            raise FileExistsError(checkpoint_id)
        temp.mkdir()
        state_path = temp / "python.pkl"
        # Kernel state is selected explicitly; live connections are not assumed serializable.
        code = (
            "import dill as _cp_dill\n"
            "from pathlib import Path as _cp_Path\n"
            f"_cp_names = {names!r}\n"
            "_cp_values = {k: globals()[k] for k in _cp_names}\n"
            f"with open({str(state_path)!r}, 'wb') as _cp_f:\n"
            "    _cp_dill.dump(_cp_values, _cp_f, recurse=True)\n"
        )
        kernel.execute(code)
        entries = [{"kind": "python", "key": "python.pkl", "checksum": digest(state_path)}]
        for index, logical in enumerate(files):
            source = (kernel.workspace / logical).resolve()
            if not source.is_relative_to(kernel.workspace) or not source.is_file():
                raise ValueError("Data file must stay within the task workspace")
            target = temp / f"data-{index}"
            with source.open("rb") as src, target.open("xb") as dst:
                for block in iter(lambda: src.read(1024 * 1024), b""):
                    dst.write(block)
            entries.append({"kind": "data", "key": target.name,
                            "logical": logical, "checksum": digest(target)})
        manifest = {"format_version": 1, "environment": self.environment,
                    "business": business, "entries": entries}
        (temp / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        temp.rename(final)
        return final

    def validate(self, checkpoint: Path) -> dict:
        checkpoint = checkpoint.resolve()
        if not checkpoint.is_relative_to(self.root) or checkpoint.name.endswith(".writing"):
            raise CheckpointInvalid("Not a committed platform checkpoint")
        try:
            manifest = json.loads((checkpoint / "manifest.json").read_text(encoding="utf-8"))
            if manifest["format_version"] != 1 or manifest["environment"] != self.environment:
                raise CheckpointInvalid("Incompatible checkpoint environment")
            for entry in manifest["entries"]:
                target = (checkpoint / entry["key"]).resolve()
                if not target.is_relative_to(checkpoint) or digest(target) != entry["checksum"]:
                    raise CheckpointInvalid("Checksum or checkpoint path invalid")
            return manifest
        except (OSError, ValueError, KeyError, TypeError) as error:
            raise CheckpointInvalid("Incomplete or malformed checkpoint") from error

    def restore(self, kernel: LocalKernel, checkpoint: Path) -> dict:
        manifest = self.validate(checkpoint)
        # Validate every destination before writing any files.
        destinations = []
        for entry in manifest["entries"]:
            if entry["kind"] == "data":
                dest = (kernel.workspace / entry["logical"]).resolve()
                if not dest.is_relative_to(kernel.workspace):
                    raise CheckpointInvalid("Destination escapes task workspace")
                destinations.append((checkpoint / entry["key"], dest))
        for source, dest in destinations:
            dest.parent.mkdir(parents=True, exist_ok=True)
            with source.open("rb") as src, dest.open("wb") as dst:
                for block in iter(lambda: src.read(1024 * 1024), b""):
                    dst.write(block)
        kernel.execute(
            "import dill as _cp_dill\n"
            f"with open({str(checkpoint / 'python.pkl')!r}, 'rb') as _cp_f:\n"
            "    globals().update(_cp_dill.load(_cp_f))"
        )
        return manifest["business"]
