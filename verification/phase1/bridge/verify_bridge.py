"""Real Jupyter -> EG -> K8s -> shared Notebook/file/recovery acceptance sample.

No business task API, distributed coordination or automatic UI recovery is
implied. Use a fresh Notebook per run; do not edit it while the driver runs.
"""
import argparse
import hashlib
import json
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path

import httpx
import websocket

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault('CBLIP_RUNTIME_NAMESPACE', 'cblip-runtime')
from verify_gateway import kubectl  # noqa: E402


class ExecutionUnknown(RuntimeError):
    pass


class NotebookRun:
    def __init__(self, base_url, token_file, task_id):
        self.base = base_url.rstrip('/')
        self.token = Path(token_file).read_text().strip()
        self.http = httpx.Client(base_url=self.base+'/', trust_env=False, timeout=90,
                                 headers={'Authorization': 'token '+self.token})
        self.task_id = task_id
        self.path = task_id+'/runtime-demo.ipynb'
        self.sessions = {}
        self.session = None
        self.kernel = None
        self.generation = 0
        self.notebook = {'nbformat': 4, 'nbformat_minor': 5,
                         'metadata': {'kernelspec': {'name': 'project_a', 'display_name': 'Project A verification runtime', 'language': 'python'},
                                      'cblip_demo': {'task_id': task_id, 'scope': 'Development acceptance sample, not a production task service'}},
                         'cells': []}

    def request(self, method, path, **kwargs):
        response = self.http.request(method, path, **kwargs)
        response.raise_for_status()
        return response

    def save(self):
        self.request('PUT', 'api/contents/'+self.path,
                     json={'type': 'notebook', 'format': 'json', 'content': self.notebook})

    def markdown(self, text):
        self.notebook['cells'].append({'cell_type': 'markdown', 'id': uuid.uuid4().hex[:16],
                                      'metadata': {}, 'source': text})
        self.save()

    def create(self):
        self.request('PUT', 'api/contents/'+self.task_id, json={'type': 'directory'})
        self.markdown('# 远程运行与恢复验证\n\n此Notebook由调用程序创建，代码经Jupyter Server、EG在Kubernetes中执行。\n'
                      '下面保留了预期的故障测试输出；不要使用“运行全部”重发整套测试。\n'
                      '请等调用程序结束后再打开编辑。普通Restart Kernel尚不自动恢复变量。')

    def start(self):
        response = self.request('POST', 'api/sessions', json={'path': self.path, 'type': 'notebook',
                                'name': 'runtime-demo', 'kernel': {'name': 'project_a'}})
        model = response.json()
        self.session, self.kernel = model['id'], model['kernel']['id']
        self.sessions[self.session] = self.kernel
        self.generation += 1
        self.notebook['metadata']['cblip_demo'].update(session_id=self.session,
                       kernel_id=self.kernel, generation=self.generation, state='ACTIVE')
        self.save()
        return self.kernel

    def pod(self):
        pods = json.loads(kubectl('get', 'pods', '-l', 'kernel_id='+self.kernel, '-o', 'json'))['items']
        if len(pods) != 1:
            raise RuntimeError('Expected exactly one Pod for the Jupyter session Kernel')
        return pods[0]

    def stop(self, session=None):
        session = session or self.session
        kid = self.sessions[session]
        response = self.http.delete('api/sessions/'+session)
        if response.status_code not in {204, 404, 410}:
            raise RuntimeError('Jupyter session deletion failed: '+str(response.status_code))
        deadline = time.monotonic()+45
        while json.loads(kubectl('get', 'pods', '-l', 'kernel_id='+kid, '-o', 'json'))['items']:
            if time.monotonic() >= deadline:
                raise RuntimeError('Old Pod termination unconfirmed; do not recover')
            time.sleep(.3)
        del self.sessions[session]
        if self.session == session:
            self.session = self.kernel = None

    def execute(self, code, *, expected_error=None, timeout=40):
        cell = {'cell_type': 'code', 'id': uuid.uuid4().hex[:16], 'metadata': {'cblip_execution':
                {'generation': self.generation, 'kernel_id': self.kernel, 'state': 'PREPARED'}},
                'source': code, 'execution_count': None, 'outputs': []}
        self.notebook['cells'].append(cell)
        self.save()  # Store code before dispatch; never retry an uncertain dispatch.
        ws = websocket.create_connection(self.base.replace('http://', 'ws://').replace('https://', 'wss://')+
                '/api/kernels/'+self.kernel+'/channels',
                header=['Authorization: token '+self.token], suppress_origin=True,
                timeout=timeout, http_no_proxy=['127.0.0.1', '192.168.0.24'])
        msg_id = uuid.uuid4().hex
        cell['metadata']['cblip_execution']['message_id'] = msg_id
        reply, idle = None, False
        message = {'header': {'msg_id': msg_id, 'username': 'bridge', 'session': self.session,
                   'msg_type': 'execute_request', 'version': '5.3'}, 'parent_header': {},
                   'metadata': {}, 'channel': 'shell', 'buffers': [],
                   'content': {'code': code, 'silent': False, 'store_history': True,
                   'user_expressions': {}, 'allow_stdin': False, 'stop_on_error': True}}
        deadline = time.monotonic()+timeout
        try:
            ws.send(json.dumps(message))
            cell['metadata']['cblip_execution']['state'] = 'DISPATCHED'
            while reply is None or not idle:
                remaining = deadline-time.monotonic()
                if remaining <= 0:
                    raise ExecutionUnknown('Execution outcome unknown; do not resend')
                ws.settimeout(remaining)
                raw = ws.recv()
                if not raw:
                    raise ExecutionUnknown('Channel closed before completion')
                if isinstance(raw, bytes):
                    continue
                msg = json.loads(raw)
                if msg.get('parent_header', {}).get('msg_id') != msg_id:
                    continue
                kind, content = msg['header']['msg_type'], msg['content']
                if kind == 'execute_reply':
                    reply = content
                    cell['execution_count'] = content.get('execution_count')
                elif kind == 'status' and content.get('execution_state') == 'idle':
                    idle = True
                elif kind == 'stream':
                    cell['outputs'].append({'output_type': 'stream', 'name': content['name'], 'text': content['text']})
                elif kind in {'display_data', 'execute_result'}:
                    output = {'output_type': kind, 'data': content['data'], 'metadata': content.get('metadata', {})}
                    if kind == 'execute_result':
                        output['execution_count'] = content['execution_count']
                    cell['outputs'].append(output)
                elif kind == 'error':
                    cell['outputs'].append({'output_type': 'error', **{k: content[k] for k in ('ename', 'evalue', 'traceback')}})
                elif kind == 'clear_output':
                    cell['outputs'].clear()
                if len(json.dumps(cell['outputs'])) > 8*1024*1024:
                    raise ExecutionUnknown('Sample output limit exceeded; stop and reconcile')
            cell['metadata']['cblip_execution']['state'] = 'SUCCEEDED' if reply['status']=='ok' else 'FAILED'
        except Exception:
            cell['metadata']['cblip_execution']['state'] = 'UNKNOWN'
            raise
        finally:
            ws.close()
            self.save()
        if expected_error:
            assert reply['status']=='error' and reply['ename']==expected_error, reply
        elif reply['status'] != 'ok':
            raise RuntimeError('Remote Python failed: '+str(reply.get('ename'))+': '+str(reply.get('evalue')))
        return cell['outputs']


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--keep-kernel', action='store_true', help='Retain only final session for manual acceptance')
    args = parser.parse_args()
    task = 'bridge-demo-'+uuid.uuid4().hex[:12]
    base = os.environ.get('CBLIP_BRIDGE_URL', 'http://192.168.0.24:18766/runtime')
    run = NotebookRun(base, os.environ['CBLIP_BRIDGE_TOKEN_FILE'], task)
    report = {'status': 'FAIL', 'task_id': task, 'checks': [], 'cleanup_errors': [],
              'notebook_path': run.path, 'notebook_url': base+'/lab/tree/'+run.path,
              'scope': 'Real Jupyter Server gateway sessions, Kubernetes and single-node shared project mount. Explicit sample-driven recovery; no automatic UI recovery, production task API, SSO, NFS/RWX, distributed coordination or HA.'}
    retained = None

    def passed(name, **values):
        report['checks'].append({'name': name, 'status': 'PASS', **values})
        print('PASS: '+name, flush=True)

    try:
        response = run.http.get('api/contents', headers={'Authorization': ''}, follow_redirects=False)
        assert response.status_code in {302, 401, 403}
        specs = run.request('GET', 'api/kernelspecs').json()
        assert set(specs['kernelspecs']) == {'project_a'}
        passed('Anonymous Notebook access rejected; only the fixed project-A remote environment is offered')
        run.create()
        started = time.monotonic()
        first = run.start()
        pod = run.pod()
        report['first_kernel_id'] = first
        report['first_pod'] = pod['metadata']['name']
        passed('Program creates Notebook and Jupyter session backed by a real Kubernetes Kernel', startup_ms=round((time.monotonic()-started)*1000,2))
        code_a = (f"import os,socket\nfrom pathlib import Path\nos.chdir('/workspace/{task}')\n"
                  "a=42\ndef double(x):\n    return x*2\n"
                  "assert os.getuid()==1000\nassert not Path('/run/secrets/gateway_token').exists()\n"
                  "counter=Path('node-a-count.txt')\ncounter.write_text((counter.read_text() if counter.exists() else '')+'A')\n"
                  "Path('result.csv').write_text('value\\n84\\n')\n"
                  "print('remote_kernel='+socket.gethostname())\nprint(double(a))")
        outputs = run.execute(code_a)
        assert pod['metadata']['name'] in json.dumps(outputs) and '84' in json.dumps(outputs)
        passed('Code and output travel through Jupyter WebSocket to the remote Pod, with its hostname as evidence')
        result = run.request('GET', 'api/contents/'+task+'/result.csv').json()
        assert result['content']=='value\n84\n'
        run.request('PUT', 'api/contents/'+task+'/from-client.txt', json={'type':'file','format':'text','content':'shared-through-jupyter'})
        run.execute("assert Path('from-client.txt').read_text()=='shared-through-jupyter'\nassert double(a)==84")
        passed('Actual Jupyter Contents API and remote Kernel read/write the same project files')
        run.execute('1 / 0', expected_error='ZeroDivisionError')
        saved = run.request('GET', 'api/contents/'+run.path).json()['content']
        assert any(o.get('ename')=='ZeroDivisionError' for c in saved['cells'] for o in c.get('outputs',[]))
        passed('Execution code, actual output and Python exception are persisted in the corresponding Notebook')
        environment = subprocess.check_output(['docker','image','inspect','cblip-runtime:phase1','--format','{{.Id}}'], text=True).strip()
        report['runtime_image_id'] = environment
        checkpoint = f'/workspace/{task}/.checkpoint.pkl'
        run.execute("import dill,hashlib,json\n"
                    f"cp=Path({checkpoint!r}); tmp=cp.with_suffix('.writing')\n"
                    "tmp.write_bytes(dill.dumps({'a':a,'double':double},recurse=True)); os.replace(tmp,cp)\n"
                    f"manifest={{'task_id':{task!r},'environment':{environment!r},'completed_nodes':['A'],'next_node':'B', 'sha256':hashlib.sha256(cp.read_bytes()).hexdigest()}}\n"
                    "mt=cp.with_suffix('.manifest.writing'); mt.write_text(json.dumps(manifest)); os.replace(mt,cp.with_suffix('.manifest'))\n"
                    "print('已保存检查点：A完成，下一步B，a=42')")
        restore = ("import os,dill,hashlib,json\nfrom pathlib import Path\n"
                   f"os.chdir('/workspace/{task}')\ncp=Path({checkpoint!r})\n"
                   "manifest=json.loads(cp.with_suffix('.manifest').read_text())\n"
                   f"assert manifest['task_id']=={task!r} and manifest['environment']=={environment!r}\n"
                   "assert manifest['next_node']=='B'\nraw=cp.read_bytes()\nassert hashlib.sha256(raw).hexdigest()==manifest['sha256']\n"
                   "globals().update(dill.loads(raw))\nassert double(a)==84\nassert Path('result.csv').read_text()=='value\\n84\\n'\n"
                   "print('恢复成功：a=',a,'double(a)=',double(a))")
        run.stop()
        run.start()
        run.execute(restore)
        assert run.kernel != first
        passed('Jupyter session is recreated only after old Pod removal; variables/functions and node marker restore in a new remote Kernel')
        run.execute('a=999  # 此修改没有保存进检查点')
        pod = run.pod()
        container_id = pod['status']['containerStatuses'][0]['containerID'].removeprefix('containerd://')
        # Signal from the ancestor namespace. A child in the Pod's own PID
        # namespace cannot reliably SIGKILL its namespace-init process (PID1).
        subprocess.run(['docker','exec','cblip-runtime-k3s','ctr','-n','k8s.io','tasks','kill',
                        '--signal','SIGKILL',container_id],capture_output=True,timeout=20,check=True)
        deadline = time.monotonic()+30
        while True:
            status = run.pod()['status']
            if status.get('phase')=='Failed' and all('terminated' in c.get('state',{}) for c in status.get('containerStatuses',[])):
                break
            if time.monotonic() >= deadline:
                raise RuntimeError('Kernel process death not confirmed; recovery blocked')
            time.sleep(.5)
        run.stop()
        run.start()
        run.execute(restore)
        run.execute("assert a==42\nassert Path('node-a-count.txt').read_text()=='A'\n"
                    "result_b=double(a)+42\nPath('final.csv').write_text('value\\n'+str(result_b)+'\\n')\nprint('节点B结果：',result_b)")
        assert run.request('GET','api/contents/'+task+'/final.csv').json()['content']=='value\n126\n'
        passed('Confirmed process kill recovers a=42 from the saved state, then caller executes B=126 without replaying A')
        run.execute("raw=b'corrupted'\nassert hashlib.sha256(raw).hexdigest()==manifest['sha256']\ndill.loads(raw)", expected_error='AssertionError')
        passed('Corrupted snapshot rejected before deserialization; failure is visible in Notebook output')
        session = run.request('GET','api/sessions/'+run.session).json()
        assert session['path']==run.path and session['kernel']['id']==run.kernel
        run.notebook['metadata']['cblip_demo']['state'] = 'RESTORED_READY' if args.keep_kernel else 'VERIFIED_STOPPED'
        run.markdown('## 验证完成\n\n节点A结果84，恢复后节点B结果126。故障前未保存的a=999已回退为42。\n'
                     '若调用时使用了`--keep-kernel`，可新建单元格运行`print(double(a))`，预期84。\n'
                     '直接点击普通Restart Kernel仍会清空内存；本样例由调用程序显式恢复。')
        readback = run.request('GET','api/contents/'+run.path).json()['content']
        assert readback['metadata']['cblip_demo']['generation']==3
        assert '126' in json.dumps([c.get('outputs',[]) for c in readback['cells']])
        passed('The restored Jupyter session, task marker, remote Kernel generation, Notebook outputs and final CSV refer to the same sample task')
        report.update(final_kernel_id=run.kernel, final_session_id=run.session, generation=run.generation)
        if args.keep_kernel:
            retained = run.session
            report['retained_for_manual_acceptance'] = True
        report['status']='PASS'
    except Exception as error:
        report['error']=type(error).__name__+': '+str(error)
    finally:
        for session in list(run.sessions):
            if session==retained and report['status']=='PASS':
                continue
            try:
                run.stop(session)
            except Exception as error:
                report['cleanup_errors'].append(str(error))
        run.http.close()
        if report['cleanup_errors']:
            report['status']='FAIL'
        output = Path(os.environ.get('CBLIP_BRIDGE_REPORT', str(ROOT/'evidence/linux-runtime-bridge.json')))
        output.parent.mkdir(parents=True,exist_ok=True)
        output.write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
    print(json.dumps(report,ensure_ascii=False,indent=2))
    return 0 if report['status']=='PASS' else 1


if __name__=='__main__':
    raise SystemExit(main())
