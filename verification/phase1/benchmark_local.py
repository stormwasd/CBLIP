"""Measure probe latency; figures are not a production SLA or load-test result."""
import json
import statistics
import sys
import tempfile
import time
from pathlib import Path

from kernel_probe import Checkpoints, LocalKernel

ROOT = Path(__file__).resolve().parent


def main():
    samples = []
    runtime = ROOT / ".runtime"
    runtime.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="benchmark-", dir=runtime) as directory:
        base = Path(directory)
        started = time.perf_counter()
        kernel = LocalKernel(base / "workspace", base / "connection").start()
        startup_ms = (time.perf_counter() - started) * 1000
        try:
            for i in range(20):
                started = time.perf_counter()
                kernel.execute(f"probe_value = {i} + 1")
                samples.append((time.perf_counter() - started) * 1000)
            cases = []
            for size_mib in [1, 10]:
                kernel.execute(f"payload = b'x' * {size_mib * 1024 * 1024}\n"
                               "a = 42\ndef double(x):\n    return x * 2")
                store = Checkpoints(base / "checkpoints", "benchmark-env")
                started = time.perf_counter()
                cp = store.save(kernel, f"cp-{size_mib}", ["payload", "a", "double"], [], {"next": "B"})
                save_ms = (time.perf_counter() - started) * 1000
                started = time.perf_counter()
                replacement = LocalKernel(base / f"replacement-{size_mib}", base / f"connection-{size_mib}").start()
                try:
                    store.restore(replacement, cp)
                    replacement.execute(f"assert len(payload) == {size_mib * 1024 * 1024}\nassert double(a) == 84")
                    restore_ms = (time.perf_counter() - started) * 1000
                finally:
                    replacement.stop()
                cases.append({"payload_mib": size_mib, "save_ms": round(save_ms, 2),
                              "new_kernel_restore_and_verify_ms": round(restore_ms, 2)})
        finally:
            kernel.stop()
    report = {
        "scope": "Single Windows host, real local ipykernel, sequential probe. No multi-user throughput, EG, K8s, HA or production SLA claim.",
        "python": sys.version.split()[0], "kernel_start_ms": round(startup_ms, 2),
        "execution_samples": len(samples), "execution_p50_ms": round(statistics.median(samples), 2),
        "execution_p95_ms": round(sorted(samples)[18], 2), "checkpoint_cases": cases,
    }
    (ROOT / "evidence").mkdir(exist_ok=True)
    (ROOT / "evidence/local-benchmark.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
