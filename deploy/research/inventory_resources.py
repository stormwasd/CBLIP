"""Least-privilege manifests for an independently replicated inventory reader."""
from gpu_inventory import runtime_selector


def inventory_resources(image, namespace, settings):
    labels = {'app': namespace, 'component': 'gpu-inventory'}
    def obj(api, kind, name, **fields):
        metadata = {'name': name, 'labels': labels}
        if kind not in {'ClusterRole', 'ClusterRoleBinding'}:
            metadata['namespace'] = namespace
        return {'apiVersion': api, 'kind': kind, 'metadata': metadata, **fields}
    cluster_name = namespace + '-gpu-inventory'
    service_account = {'kind': 'ServiceAccount', 'name': 'gpu-inventory', 'namespace': namespace}
    port = [{'protocol': 'TCP', 'port': 9080}]
    return [
        obj('v1', 'ServiceAccount', 'gpu-inventory'),
        obj('rbac.authorization.k8s.io/v1', 'ClusterRole', cluster_name, rules=[
            {'apiGroups': [''], 'resources': ['nodes', 'pods'], 'verbs': ['get', 'list']},
            {'apiGroups': [''], 'resources': ['persistentvolumes'], 'verbs': ['get']}]),
        obj('rbac.authorization.k8s.io/v1', 'ClusterRoleBinding', cluster_name,
            subjects=[service_account], roleRef={'apiGroup': 'rbac.authorization.k8s.io', 'kind': 'ClusterRole', 'name': cluster_name}),
        obj('rbac.authorization.k8s.io/v1', 'Role', 'gpu-inventory', rules=[
            {'apiGroups': [''], 'resources': ['resourcequotas', 'persistentvolumeclaims'], 'verbs': ['get', 'list']}]),
        obj('rbac.authorization.k8s.io/v1', 'RoleBinding', 'gpu-inventory', subjects=[service_account],
            roleRef={'apiGroup': 'rbac.authorization.k8s.io', 'kind': 'Role', 'name': 'gpu-inventory'}),
        obj('apps/v1', 'Deployment', 'gpu-inventory', spec={
            'replicas': 2, 'strategy': {'type': 'RollingUpdate', 'rollingUpdate': {'maxSurge': 1, 'maxUnavailable': 0}},
            'selector': {'matchLabels': labels}, 'template': {'metadata': {'labels': labels}, 'spec': {
                'serviceAccountName': 'gpu-inventory', 'automountServiceAccountToken': True,
                'nodeSelector':runtime_selector(settings),
                'enableServiceLinks': False, 'securityContext': {'runAsUser': 1000, 'runAsGroup': 1000, 'runAsNonRoot': True},
                'affinity': {'podAntiAffinity': {'preferredDuringSchedulingIgnoredDuringExecution': [
                    {'weight': 100, 'podAffinityTerm': {'topologyKey': 'kubernetes.io/hostname', 'labelSelector': {'matchLabels': labels}}}]}},
                'containers': [{'name': 'inventory', 'image': image, 'imagePullPolicy': settings.get('image_pull_policy', 'Never'),
                    'command': ['python', '/opt/research/gpu_collector.py'],
                    'env': [{'name': 'RESEARCH_NAMESPACE', 'value': namespace}, {'name': 'PYTHONDONTWRITEBYTECODE', 'value': '1'}],
                    'ports': [{'containerPort': 9080}],
                    'securityContext': {'allowPrivilegeEscalation': False, 'readOnlyRootFilesystem': True,
                        'capabilities': {'drop': ['ALL']}, 'seccompProfile': {'type': 'RuntimeDefault'}},
                    'resources': {'requests': {'cpu': '25m', 'memory': '64Mi'}, 'limits': {'cpu': '500m', 'memory': '256Mi'}},
                    'readinessProbe': {'httpGet': {'path': '/readyz', 'port': 9080}, 'timeoutSeconds': 15, 'periodSeconds': 10},
                    'livenessProbe': {'httpGet': {'path': '/healthz', 'port': 9080}, 'timeoutSeconds': 2, 'periodSeconds': 15}}]}}}),
        obj('v1', 'Service', 'gpu-inventory', spec={'selector': labels, 'ports': [{'port': 9080, 'targetPort': 9080}]}),
        obj('policy/v1', 'PodDisruptionBudget', 'gpu-inventory', spec={'minAvailable': 1, 'selector': {'matchLabels': labels}}),
        obj('networking.k8s.io/v1', 'NetworkPolicy', 'gpu-inventory', spec={
            'podSelector': {'matchLabels': labels}, 'policyTypes': ['Ingress', 'Egress'],
            'ingress': [{'from': [{'podSelector': {'matchLabels': {'app': namespace, 'component': 'hub'}}}], 'ports': port}],
            'egress': [{'to': [{'ipBlock': {'cidr': ip}} for ip in settings['api_cidrs']],
                'ports': [{'protocol': 'TCP', 'port': p} for p in settings['api_ports']]}]})]
