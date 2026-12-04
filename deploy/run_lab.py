"""Initialize a demonstration Notebook once, then exec the managed lab process."""
import json
import os
import sys
from pathlib import Path

target = Path('/workspace/collaboration.ipynb')
if not target.exists():
    notebook = {
        'nbformat': 4, 'nbformat_minor': 5,
        'metadata': {'kernelspec': {'name': 'python3', 'display_name': 'Python 3', 'language': 'python'}},
        'cells': [
            {'cell_type': 'markdown', 'id': 'intro', 'metadata': {},
             'source': ['# 算力中心协作验证\n', '这是阶段1技术实验室，不是已验收的业务系统。可用两个浏览器会话验证同一Notebook共同编辑。']},
            {'cell_type': 'code', 'id': 'compute', 'metadata': {}, 'execution_count': None, 'outputs': [],
             'source': ['a = 42\n', 'print(a * 2)']},
        ],
    }
    target.write_text(json.dumps(notebook, ensure_ascii=False, indent=2), encoding='utf-8')
os.execv(sys.executable, [sys.executable, '-m', 'jupyterlab', '--config=/etc/cblip/lab_config.py'])
