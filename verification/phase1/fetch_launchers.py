"""Fetch pinned upstream launcher sources, verify recorded SHA256, no shell code."""
import hashlib
import json
import concurrent.futures
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
URL = "https://codeload.github.com/jupyter-server/enterprise_gateway/zip/refs/tags/v3.5.0"
FILES = [
    "etc/kernel-launchers/kubernetes/scripts/kernel-pod.yaml.j2",
    "etc/kernel-launchers/kubernetes/scripts/launch_kubernetes.py",
    "etc/kernel-launchers/python/scripts/launch_ipykernel.py",
    "etc/kernelspecs/python_kubernetes/kernel.json",
]


def main():
    record = ROOT / "upstream-launchers.json"
    previous = json.loads(record.read_text(encoding="utf-8")) if record.exists() else None
    cached = {p: ROOT / ".runtime/vendor" / p for p in FILES}
    if previous and "--refresh" not in sys.argv and all(
        p.is_file() and hashlib.sha256(p.read_bytes()).hexdigest() == previous["files"][relative]
        for relative, p in cached.items()
    ):
        print(f"Verified {len(FILES)} cached pinned upstream launcher files")
        return

    def download(relative):
        url = "https://raw.githubusercontent.com/jupyter-server/enterprise_gateway/v3.5.0/" + relative
        with urllib.request.urlopen(url, timeout=15) as response:
            return relative, response.read()

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as executor:
        extracted = dict(executor.map(download, FILES))
    hashes = {name: hashlib.sha256(content).hexdigest() for name, content in extracted.items()}
    if set(hashes) != set(FILES):
        raise RuntimeError("Missing pinned launcher sources")
    if previous and hashes != previous["files"]:
        raise RuntimeError("Upstream sources differ from recorded hashes")
    for relative, content in extracted.items():
        target = ROOT / ".runtime/vendor" / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
    metadata = {"url": URL, "tag": "v3.5.0", "license": "BSD-3-Clause (upstream Jupyter Enterprise Gateway)", "files": hashes}
    record.write_text(json.dumps(metadata, indent=2), encoding="utf-8")
    print(f"Verified {len(hashes)} pinned upstream launcher files")


if __name__ == "__main__":
    main()
