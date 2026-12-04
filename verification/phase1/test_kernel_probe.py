"""Feasibility/fault tests against real ipykernel subprocesses, not a mock."""
import concurrent.futures
import json
import time

import pytest

from kernel_probe import (Busy, CheckpointInvalid, Checkpoints, ExecutionUnknown,
                          KernelExecutionFailed, LocalKernel)


@pytest.fixture
def live_kernel(tmp_path):
    kernel = LocalKernel(tmp_path / "workspace", tmp_path / "connection").start()
    try:
        yield kernel
    finally:
        kernel.stop()


def test_state_function_file_survive_rebuild(live_kernel, tmp_path):
    kernel = live_kernel
    kernel.execute("a = 42\ndef transform(x):\n    return x * 2\n"
                   "from pathlib import Path\nPath('result.json').write_text('42')")
    store = Checkpoints(tmp_path / "checkpoints", "env-probe-1")
    cp = store.save(kernel, "cp-001", ["a", "transform"], ["result.json"],
                    {"completed_nodes": ["A"], "next_node": "B"})
    kernel.execute("a = -1\nPath('result.json').write_text('overwritten')")
    kernel.stop()
    replacement = LocalKernel(tmp_path / "workspace", tmp_path / "replacement").start()
    try:
        business = store.restore(replacement, cp)
        assert business["next_node"] == "B"
        replacement.execute("assert transform(a) == 84\n"
                            "from pathlib import Path\nassert Path('result.json').read_text() == '42'")
    finally:
        replacement.stop()


def test_abrupt_kernel_loss_restores_last_checkpoint(live_kernel, tmp_path):
    live_kernel.execute("a = 42")
    store = Checkpoints(tmp_path / "checkpoints", "env-probe-1")
    cp = store.save(live_kernel, "cp-last", ["a"], [], {"completed_nodes": ["A"]})
    live_kernel.execute("a = 99")  # Deliberately not checkpointed.
    live_kernel.manager._kill_kernel()
    replacement = LocalKernel(tmp_path / "recovered", tmp_path / "recovered-connection").start()
    try:
        store.restore(replacement, cp)
        replacement.execute("assert a == 42")
    finally:
        replacement.stop()


def test_corruption_incomplete_and_environment_mismatch(live_kernel, tmp_path):
    live_kernel.execute("a = 42")
    store = Checkpoints(tmp_path / "checkpoints", "env-probe-1")
    cp = store.save(live_kernel, "cp-corrupt", ["a"], [], {})
    with pytest.raises(CheckpointInvalid, match="environment"):
        Checkpoints(tmp_path / "checkpoints", "different-image").validate(cp)
    (cp / "python.pkl").write_bytes(b"broken")
    with pytest.raises(CheckpointInvalid):
        store.restore(live_kernel, cp)
    partial = store.root / "partial.writing"
    partial.mkdir()
    with pytest.raises(CheckpointInvalid):
        store.restore(live_kernel, partial)


def test_failed_backup_does_not_stop_kernel(live_kernel, tmp_path):
    live_kernel.execute("import socket\nconnection = socket.socket()\na = 42")
    store = Checkpoints(tmp_path / "checkpoints", "env-probe-1")
    with pytest.raises(KernelExecutionFailed):
        store.save(live_kernel, "cp-failed", ["connection"], [], {})
    assert not (store.root / "cp-failed").exists()
    assert live_kernel.manager.is_alive()
    live_kernel.execute("assert a == 42\nconnection.close()")


def test_concurrent_operation_rejected_and_timeout_not_replayed(live_kernel):
    with concurrent.futures.ThreadPoolExecutor() as pool:
        future = pool.submit(live_kernel.execute, "import time\ntime.sleep(0.6)\na = 1")
        deadline = time.monotonic() + 3
        while not live_kernel._lock.locked() and time.monotonic() < deadline:
            time.sleep(0.01)
        with pytest.raises(Busy):
            live_kernel.execute("a = 2")
        future.result(timeout=10)
    with pytest.raises(ExecutionUnknown):
        live_kernel.execute("time.sleep(2)\na += 1", timeout=0.1)
    with pytest.raises(ExecutionUnknown, match="Previous"):
        live_kernel.execute("a += 1")


def test_path_escape_rejected(live_kernel, tmp_path):
    (tmp_path / "outside.txt").write_text("private")
    store = Checkpoints(tmp_path / "checkpoints", "env-probe-1")
    with pytest.raises(ValueError, match="workspace"):
        store.save(live_kernel, "cp-path", [], ["../outside.txt"], {})


def test_execution_errors_and_reply_correlation(live_kernel):
    with pytest.raises(KernelExecutionFailed, match="ZeroDivisionError"):
        live_kernel.execute("1 / 0")
    result = live_kernel.execute("print('fresh-result')")
    assert result["reply"]["status"] == "ok"
    assert any(o["content"].get("text") == "fresh-result\n" for o in result["outputs"])
