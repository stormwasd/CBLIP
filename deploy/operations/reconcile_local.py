"""Repair owned Docker/K3s endpoint drift after restart, without replacing user Pods.

This is a local-topology adapter, not cluster failover. Dry-run is the default.
Changes are limited to known project resources and persisted private configuration.
"""
import argparse
import ipaddress
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
NETWORK = 'cblip-runtime_default'


def run(*args, body=None):
    result = subprocess.run(args, input=body, text=True, capture_output=True, timeout=100)
    if result.returncode:
        raise RuntimeError('Owned operation failed: ' + ' '.join(args[:5]))
    return result.stdout.strip()


def k(*args, body=None):
    return run('docker', 'exec', *(['-i'] if body is not None else []),
               'cblip-runtime-k3s', 'kubectl', *args, body=body)


def obj(namespace, kind, name):
    return json.loads(k('-n', namespace, 'get', kind, name, '-o', 'json'))


def docker_ip(name):
    data = json.loads(run('docker', 'inspect', name))[0]
    if data['Config'].get('Labels', {}).get('com.cblip.project') != 'CBLIP':
        raise ValueError('Refuse container without project ownership: ' + name)
    if not data['State']['Running']:
        raise RuntimeError('Required project container stopped: ' + name)
    address = data['NetworkSettings']['Networks'][NETWORK]['IPAddress']
    return str(ipaddress.ip_address(address))


def api_targets(service, endpoints):
    addresses = {service['spec']['clusterIP']}
    addresses.update(a['ip'] for s in endpoints.get('subsets', []) for a in s.get('addresses', []))
    ports = {p['port'] for p in service['spec']['ports']}
    ports.update(p['port'] for s in endpoints.get('subsets', []) for p in s.get('ports', []))
    if not addresses or not ports:
        raise ValueError('No authoritative Kubernetes API endpoints')
    return sorted(str(ipaddress.ip_network(v, strict=False)) for v in addresses), sorted(ports)


def api_rule(cidrs, ports):
    return {'to': [{'ipBlock': {'cidr': c}} for c in cidrs],
            'ports': [{'protocol': 'TCP', 'port': p} for p in ports]}


def rewrite_api_egress(policy, cidrs, ports):
    """Only replace an existing dedicated API IP rule; never broaden Pod access."""
    spec = json.loads(json.dumps(policy['spec']))
    matches = [i for i, rule in enumerate(spec.get('egress', []))
               if rule.get('to') and all(set(p) == {'ipBlock'} for p in rule['to'])
               and {p.get('port') for p in rule.get('ports', [])} == {443, 6443}]
    if len(matches) != 1:
        raise ValueError('Expected one dedicated API egress rule')
    spec['egress'][matches[0]] = api_rule(cidrs, ports)
    return spec


def main():
    import fcntl  # Linux deployment only; pure planning helpers remain testable on Windows.
    parser = argparse.ArgumentParser()
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    os.chdir(ROOT)
    private = Path('.deploy/operations')
    private.mkdir(parents=True, exist_ok=True)
    with (private / 'reconcile.lock').open('w') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        report = {'status': 'FAIL', 'observed_at': datetime.now(timezone.utc).isoformat(),
                  'apply': args.apply, 'changes': [], 'scope': 'Owned single-node Docker endpoints; no workload data or user Pod mutation'}
        try:
            report['scope'] = 'Owned local endpoints and existing private filesystem remounts; no user Pod replacement, formatting or old-home copy'
            cluster_ip = docker_ip('cblip-runtime-k3s')
            db_ip = docker_ip('cblip-tasks-mysql')
            host_ip = docker_ip('cblip-ops-host')
            cidrs, ports = api_targets(obj('default', 'svc', 'kubernetes'), obj('default', 'endpoints', 'kubernetes'))
            before = {p['metadata']['uid'] for p in json.loads(k('-n', 'cblip-research', 'get', 'pods',
                      '-l', 'component=singleuser-server', '-o', 'json'))['items']}

            def change(name, needed, action):
                if needed:
                    report['changes'].append(name)
                    if args.apply:
                        action()

            def patch(namespace, kind, name, spec):
                current = obj(namespace, kind, name)
                if current['metadata'].get('labels', {}).get('app') not in {'cblip-tasks', 'cblip-research', 'cblip-ops'}:
                    raise ValueError('Refuse unowned Kubernetes resource')
                k('-n', namespace, 'patch', kind, name, '--type=merge', '-p', json.dumps({'spec': spec}))

            for name in ('api', 'worker'):
                deployment = obj('cblip-tasks', 'deployment', name)
                if deployment['metadata'].get('labels', {}).get('app') != 'cblip-tasks':
                    raise ValueError('Refuse unowned application endpoint mutation')
                container = deployment['spec']['template']['spec']['containers'][0]
                env = container['env']
                old = next(e['value'] for e in env if e['name'] == 'COMPUTE_DB_HOST')
                for e in env:
                    if e['name'] == 'COMPUTE_DB_HOST':
                        e['value'] = db_ip
                # Replace env atomically via a strategic merge by container name.
                change('database endpoint/' + name, old != db_ip, lambda name=name, container=container:
                    k('-n', 'cblip-tasks', 'patch', 'deployment', name, '--type=strategic', '-p', json.dumps({
                        'spec': {'template': {'spec': {'containers': [{'name': container['name'], 'env': container['env']}]}}}})))

            for name in ('hub', 'gpu-inventory'):
                policy = obj('cblip-research', 'networkpolicy', name)
                desired = rewrite_api_egress(policy, cidrs, ports)
                change('API network policy/' + name, desired != policy['spec'],
                       lambda name=name, desired=desired: patch('cblip-research', 'networkpolicy', name, desired))
            ops = obj('cblip-ops', 'networkpolicy', 'ops-private-boundary')
            desired = rewrite_api_egress(ops, cidrs, ports)
            for port, address in [(3306, db_ip), (9108, host_ip)]:
                rules = [r for r in desired['egress'] if r.get('to') and
                         all(set(p) == {'ipBlock'} for p in r['to']) and
                         [p.get('port') for p in r.get('ports', [])] == [port]]
                if len(rules) != 1:
                    raise ValueError('Expected dedicated project endpoint rule')
                rules[0]['to'] = [{'ipBlock': {'cidr': address + '/32'}}]
            change('observer network endpoints', desired != ops['spec'],
                   lambda: patch('cblip-ops', 'networkpolicy', 'ops-private-boundary', desired))

            values_path = Path('.deploy/ops/values.json')
            values = json.loads(values_path.read_text())
            for key, value in [('apiCidrs', cidrs), ('apiPorts', ports), ('hostAgent', host_ip + ':9108')]:
                values[key] = value
            values['database']['host'] = db_ip
            if args.apply:
                values_path.write_text(json.dumps(values, indent=2) + '\n')
            cm = obj('cblip-ops', 'configmap', 'ops-config')
            content = json.loads(cm['data']['config.json'])
            content['db_host'] = db_ip
            import re
            prometheus = cm['data']['prometheus.yml']
            # Only one explicitly named host target is generated by the chart.
            desired_prom = re.sub(r'(job_name: cblip-host\n\s+static_configs: \[\{targets: \[)[^\]]+(\]\}\])',
                                  lambda m: m[1] + json.dumps(host_ip + ':9108') + m[2], prometheus)
            changed = json.loads(cm['data']['config.json']) != content or desired_prom != prometheus
            def update_observer():
                k('-n', 'cblip-ops', 'patch', 'configmap', 'ops-config', '--field-manager=helm', '--type=merge', '-p', json.dumps({
                    'data': {'config.json': json.dumps(content,sort_keys=True,separators=(',',':')), 'prometheus.yml': desired_prom}}))
                # Exporter uses a subPath mount; restart only this owned monitor.
                k('-n', 'cblip-ops', 'rollout', 'restart', 'deployment/ops-exporter')
                # Prometheus lifecycle reload is delayed until its mounted file
                # updates; restarting reads the authoritative updated ConfigMap.
                k('-n', 'cblip-ops', 'rollout', 'restart', 'deployment/prometheus')
            change('observer database/scrape configuration', changed, update_observer)
            nginx_path = Path('.deploy/ops/nginx.conf')
            old_nginx = nginx_path.read_text()
            new_nginx = ('server { listen 8080; server_tokens off; resolver 127.0.0.11 valid=10s ipv6=off; '
                         'location = /ops/metrics { set $metrics_backend cblip-runtime-k3s:30094; proxy_pass http://$metrics_backend/metrics; } '
                         'location / { set $grafana_backend cblip-runtime-k3s:30093; proxy_pass http://$grafana_backend; '
                         'proxy_http_version 1.1; proxy_set_header Host $http_host; proxy_set_header X-Forwarded-Proto $scheme; '
                         'proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for; proxy_set_header Upgrade $http_upgrade; '
                         'proxy_set_header Connection "upgrade"; proxy_read_timeout 120s; } }\n')
            def update_entry():
                nginx_path.write_text(new_nginx)
                run('docker', 'exec', 'cblip-ops-entry', 'nginx', '-t')
                run('docker', 'exec', 'cblip-ops-entry', 'nginx', '-s', 'reload')
            docker_ip('cblip-ops-entry')  # Ownership check before config/reload.
            change('monitor entry uses Docker DNS', old_nginx != new_nginx, update_entry)
            kubeconfig = Path('.deploy/ops/kubeconfig')
            config = kubeconfig.read_text()
            updated = re.sub(r'server: https://[^\s]+', 'server: https://' + cluster_ip + ':6443', config)
            change('private Helm endpoint', updated != config, lambda: kubeconfig.write_text(updated))
            # Keep private generator input aligned so later deployment cannot
            # silently reintroduce obsolete network rules.
            research_path = Path('.deploy/research/research.json')
            research = json.loads(research_path.read_text())
            research.update(api_cidrs=cidrs, api_ports=ports)
            if args.apply:
                research_path.write_text(json.dumps(research, indent=2) + '\n')
            # Repair endpoints even if a blocked/invalid personal mount later
            # needs manual attention. Never remount underneath personal Pods.
            sys.path.insert(0, str(ROOT / 'deploy/research'))
            from storage_reconcile import reconcile
            report['changes'].extend(reconcile(ROOT, apply=args.apply))
            after = {p['metadata']['uid'] for p in json.loads(k('-n', 'cblip-research', 'get', 'pods',
                     '-l', 'component=singleuser-server', '-o', 'json'))['items']}
            assert before <= after, 'Active user server was replaced'
            report['status'] = 'APPLIED' if args.apply else 'DRIFT' if report['changes'] else 'PASS'
            report['endpoints'] = {'database': db_ip, 'cluster': cluster_ip, 'host_metrics': host_ip}
        except Exception as error:
            report['error_type'] = type(error).__name__
            raise
        finally:
            (private / 'latest.json').write_text(json.dumps(report, indent=2) + '\n')
            print(json.dumps(report), flush=True)


if __name__ == '__main__':
    main()
