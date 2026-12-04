"""Start a loopback-only Jupyter RTC feasibility server, with a private dev token.

This is not production login or authorization. Do not expose the server beyond
loopback. No user-approved custom UI is implied by using standard JupyterLab.
"""
import json
import os
import secrets
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
runtime = ROOT / ".runtime/collaboration"
workspace = runtime / "workspace"
workspace.mkdir(parents=True, exist_ok=True)
notebook = workspace / "collaboration.ipynb"
if not notebook.exists():
    notebook.write_text(json.dumps({
        "nbformat": 4, "nbformat_minor": 5,
        "metadata": {"kernelspec": {"name": "python3", "display_name": "Python 3", "language": "python"}},
        "cells": [{"cell_type": "code", "id": "shared-cell", "metadata": {},
                   "execution_count": None, "outputs": [], "source": ["# Shared phase-1 notebook\na = 42"]}],
    }), encoding="utf-8")
token_path = runtime / "auth.json"
if not token_path.exists():
    token_path.write_text(json.dumps({"token": secrets.token_urlsafe(32)}), encoding="utf-8")
token = json.loads(token_path.read_text(encoding="utf-8"))["token"]
config = {
    "ServerApp": {
        "ip": "127.0.0.1", "port": 18767, "port_retries": 0,
        "open_browser": False, "root_dir": str(workspace),
        "terminals_enabled": False,
    },
    "IdentityProvider": {"token": token},
    "Application": {"log_level": "WARN"},
}
config_path = runtime / "jupyter_server_config.json"
config_path.write_text(json.dumps(config), encoding="utf-8")
os.environ["JUPYTER_CONFIG_DIR"] = str(runtime)
os.environ["JUPYTER_RUNTIME_DIR"] = str(runtime / "run")
os.environ["JUPYTER_DATA_DIR"] = str(runtime / "data")
raise SystemExit(subprocess.call([sys.executable, "-m", "jupyterlab", "--config", str(config_path)]))
