"""Read-only deployment gates; warnings are never converted into an HA certificate."""
import argparse
import json
import os
import shutil
import subprocess
from datetime import datetime,timezone
from pathlib import Path


def assess(nodes,volumes,disks,inotify,require_ha=False):
    findings=[]
    def add(level,code,message):findings.append({'level':level,'code':code,'message':message})
    ready=[n for n in nodes if any(c['type']=='Ready' and c['status']=='True' for c in n['status'].get('conditions',[]))]
    if not ready:add('FATAL','NO_READY_NODE','No Ready Kubernetes node')
    for node in nodes:
        if node['metadata'].get('labels',{}).get('kubernetes.io/os')!='linux':add('WARN','NODE_OS','Non-Linux node requires a matching image and runtime selector')
        for condition in node['status'].get('conditions',[]):
            if condition['type'] in {'DiskPressure','MemoryPressure','PIDPressure'} and condition['status']=='True':add('FATAL','NODE_PRESSURE',node['metadata']['name']+' reports '+condition['type'])
    for name,usage in disks.items():
        if usage['free']/usage['total']<.05:add('WARN','HOST_DISK_LOW',name+' has less than 5% space; resolve before expansion')
    if inotify<1024:add('WARN','INOTIFY_BUDGET','Host inotify instance ceiling is low; additional kubelets may fail. Do not modify global sysctl automatically.')
    local=[v for v in volumes if 'hostPath' in v['spec'] or 'local' in v['spec']]
    if len(ready)<2:add('FATAL' if require_ha else 'WARN','SINGLE_NODE','Fewer than two Ready nodes; no node-failure HA evidence')
    if local:add('FATAL' if require_ha else 'WARN','LOCAL_STORAGE','Project PVs use local/node-bound storage; cross-node recovery not established')
    if require_ha:
        controllers=[n for n in ready if 'node-role.kubernetes.io/control-plane' in n['metadata'].get('labels',{})]
        if len(controllers)<3:add('FATAL','CONTROL_PLANE_QUORUM','At least three control-plane members are required for a quorum-based HA target')
        zones={n['metadata'].get('labels',{}).get('topology.kubernetes.io/zone') for n in ready}- {None,''}
        if len(zones)<2:add('FATAL','FAILURE_DOMAINS_UNPROVEN','Independent physical failure domains are not demonstrated')
        add('FATAL','EXTERNAL_FAILOVER_EVIDENCE_REQUIRED','Database/storage failover and target capacity must be tested; static configuration is not acceptance evidence')
    return {'status':'FAIL' if any(f['level']=='FATAL' for f in findings) else 'PASS_WITH_WARNINGS' if findings else 'PASS',
        'findings':findings,'ready_nodes':len(ready),'local_project_volumes':len(local),'ha_acceptance':False}


def main():
    parser=argparse.ArgumentParser();parser.add_argument('--require-ha',action='store_true');parser.add_argument('--output',required=True);args=parser.parse_args()
    prefix=json.loads(os.getenv('CBLIP_KUBECTL_COMMAND','["docker","exec","cblip-runtime-k3s","kubectl"]'))
    def k(*parts):return json.loads(subprocess.check_output([*prefix,*parts,'-o','json'],text=True,timeout=25))
    nodes=k('get','nodes')['items'];volumes=k('get','pv')['items']
    volumes=[v for v in volumes if v.get('spec',{}).get('claimRef',{}).get('namespace') in {'cblip-runtime','cblip-tasks','cblip-research','cblip-ops'}]
    disks={}
    for directory in ['/','/data/cubelet']:
        if Path(directory).exists():
            usage=shutil.disk_usage(directory);disks[directory]={'total':usage.total,'free':usage.free}
    inotify=int(Path('/proc/sys/fs/inotify/max_user_instances').read_text()) if Path('/proc/sys/fs/inotify/max_user_instances').exists() else 0
    report=assess(nodes,volumes,disks,inotify,args.require_ha)
    report.update(captured_at=datetime.now(timezone.utc).isoformat(),source='real Kubernetes API and host filesystem',disk=disks,inotify_max_user_instances=inotify)
    # Nested local K3s advertises host allocatable resources. Its enclosing
    # Docker quota is the effective budget; record both instead of equating them.
    if prefix[:3]==['docker','exec','cblip-runtime-k3s']:
        container=json.loads(subprocess.check_output(['docker','inspect','cblip-runtime-k3s'],text=True,timeout=15))[0]
        limits=container['HostConfig']
        report['effective_node_container_limits']={'cpu_cores':limits.get('NanoCpus',0)/1e9,
            'memory_bytes':limits.get('Memory',0),'pids':limits.get('PidsLimit')}
        if limits.get('NanoCpus') or limits.get('Memory'):
            report['findings'].append({'level':'WARN','code':'NESTED_RESOURCE_BUDGET',
                'message':'Node advertises host resources; use enclosing container CPU/memory limits for workload budget. Allocatable is not measured capacity.'})
            if report['status']=='PASS':report['status']='PASS_WITH_WARNINGS'
    report['registered_resources']=[{'node':n['metadata']['name'],'allocatable':n['status'].get('allocatable',{})} for n in nodes]
    report['local_volumes_without_node_affinity']=[v['metadata']['name'] for v in volumes
        if ('hostPath' in v['spec'] or 'local' in v['spec']) and not v['spec'].get('nodeAffinity')]
    if report['local_volumes_without_node_affinity']:
        report['findings'].append({'level':'FATAL' if args.require_ha else 'WARN','code':'UNPINNED_LOCAL_VOLUME',
            'message':'Local PVs without node affinity cannot be reused safely on a multi-node cluster; migrate/pin before adding nodes.'})
        report['status']='FAIL' if args.require_ha else 'PASS_WITH_WARNINGS' if report['status']!='FAIL' else 'FAIL'
    report['active_research_pods']=[{'name':p['metadata']['name'],'uid':p['metadata']['uid']} for p in k('-n','cblip-research','get','pods','-l','component=singleuser-server')['items']]
    Path(args.output).parent.mkdir(parents=True,exist_ok=True);Path(args.output).write_text(json.dumps(report,indent=2)+'\n')
    print(report['status'],[(f['level'],f['code']) for f in report['findings']]);return 1 if report['status']=='FAIL' else 0


if __name__=='__main__':raise SystemExit(main())
