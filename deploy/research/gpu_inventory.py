"""Pure GPU scheduling summaries. No Pod identity or environment leaves this module."""
import hashlib
import re
from decimal import Decimal


NVIDIA = re.compile(r'nvidia\.com/(gpu|mig-[a-z0-9.-]+)\Z')
OTHER_GPUS = {'amd.com/gpu', 'gpu.intel.com/i915', 'gpu.intel.com/xe'}


def runtime_selector(settings):
    return settings.get('runtime_node_selector',{'kubernetes.io/os':'linux','kubernetes.io/arch':'amd64'})


def server_selector(settings):
    return {**runtime_selector(settings),**settings.get('home_node_selector',{})}


def gpu_resource(name):
    return bool(NVIDIA.fullmatch(name)) or name in OTHER_GPUS


def units(value):
    value = str(value)
    number = Decimal(value[:-1]) / 1000 if value.endswith('m') else Decimal(value)
    if not number.is_finite() or number < 0 or number != number.to_integral_value():
        raise ValueError('GPU resources must be nonnegative integer scheduling units')
    return int(number)


def requests(container):
    resources = container.get('resources') or {}
    return {key: units(value) for key, value in
            {**resources.get('limits', {}), **resources.get('requests', {})}.items()
            if gpu_resource(key)}


def pod_requests(pod):
    """Kubernetes effective requests, including ordered restartable init containers."""
    spec = pod.get('spec', {})
    app, sidecars, peak = {}, {}, {}
    for container in spec.get('containers', []):
        for key, value in requests(container).items():
            app[key] = app.get(key, 0) + value
    for container in spec.get('initContainers', []):
        current = requests(container)
        if container.get('restartPolicy') == 'Always':
            for key, value in current.items():
                sidecars[key] = sidecars.get(key, 0) + value
            current = dict(sidecars)
        else:
            current = {key: current.get(key, 0) + sidecars.get(key, 0)
                       for key in current.keys() | sidecars.keys()}
        for key, value in current.items():
            peak[key] = max(peak.get(key, 0), value)
    result = {key: max(app.get(key, 0) + sidecars.get(key, 0), peak.get(key, 0))
              for key in app.keys() | sidecars.keys() | peak.keys()}
    for key, value in spec.get('overhead', {}).items():
        if gpu_resource(key):
            result[key] = result.get(key, 0) + units(value)
    return result


def summarize_nodes(nodes, pods):
    requested, pending = {}, {}
    for pod in pods:
        if pod.get('status', {}).get('phase') in {'Succeeded', 'Failed'}:
            continue
        node = pod.get('spec', {}).get('nodeName')
        target = requested.setdefault(node, {}) if node else pending
        for resource, count in pod_requests(pod).items():
            target[resource] = target.get(resource, 0) + count
    result = []
    for node in nodes:
        name = node['metadata']['name']
        labels = node['metadata'].get('labels', {})
        capacity = node.get('status', {}).get('capacity', {})
        available = node.get('status', {}).get('allocatable', {})
        resources = {}
        for resource in capacity.keys() | available.keys():
            if not gpu_resource(resource):
                continue
            allocated = units(available.get(resource, 0))
            used = requested.get(name, {}).get(resource, 0)
            resources[resource] = {'capacity': units(capacity.get(resource, 0)),
                'allocatable': allocated, 'requested': used, 'free': max(allocated - used, 0),
                'supported': bool(NVIDIA.fullmatch(resource))}
        result.append({'name': name, 'labels': labels,
            'ready': any(c['type'] == 'Ready' and c['status'] == 'True'
                         for c in node.get('status', {}).get('conditions', [])),
            'unschedulable': bool(node.get('spec', {}).get('unschedulable')),
            'taints': node.get('spec', {}).get('taints', []), 'resources': resources,
            'model': labels.get('nvidia.com/gpu.product') or labels.get('cblip.io/gpu-model') or 'unlabelled',
            'memory_mib_hint': labels.get('nvidia.com/gpu.memory'),
            'sharing_strategy': labels.get('nvidia.com/gpu.sharing-strategy', 'unspecified')})
    return result, pending


def expression_matches(expression, values):
    key, operator = expression['key'], expression['operator']
    present = key in values
    choices = expression.get('values', [])
    if operator == 'In':
        return present and values[key] in choices
    if operator == 'NotIn':
        return not present or values[key] not in choices
    if operator == 'Exists':
        return present
    if operator == 'DoesNotExist':
        return not present
    if operator in {'Gt', 'Lt'} and present and len(choices) == 1:
        try:
            a, b = int(values[key]), int(choices[0])
            return a > b if operator == 'Gt' else a < b
        except ValueError:
            return False
    return False


def affinity_matches(node, affinity):
    terms = affinity.get('required', {}).get('nodeSelectorTerms')
    if terms is None:
        return True
    return any(bool(term.get('matchExpressions') or term.get('matchFields')) and
        all(expression_matches(e, node['labels']) for e in term.get('matchExpressions', [])) and
        all(expression_matches(e, {'metadata.name': node['name']}) for e in term.get('matchFields', []))
        for term in terms)


def tolerates(taint, tolerations):
    for tolerance in tolerations:
        if tolerance.get('effect') not in {None, '', taint['effect']}:
            continue
        if tolerance.get('key', '') not in {'', taint['key']}:
            continue
        if tolerance.get('operator', 'Equal') == 'Exists':
            # A finite NoExecute tolerance cannot promise a durable server.
            if taint['effect'] == 'NoExecute' and 'tolerationSeconds' in tolerance:
                continue
            return True
        if tolerance.get('key') == taint['key'] and tolerance.get('value', '') == taint.get('value', ''):
            return True
    return False


def allocation(snapshot, settings, claim, allowed):
    selector = settings.get('home_node_selector', {})
    volume = snapshot['claims'].get(claim)
    blocked = []
    if not volume or not volume.get('bound'):
        blocked.append('personal_volume_not_bound')
    elif volume.get('local_without_affinity') and not selector:
        blocked.append('local_volume_node_not_configured')
    mode = settings.get('gpu_mode', 'auto')
    if not allowed:
        blocked.append('gpu_not_authorized')
    if mode == 'disabled':
        blocked.append('gpu_disabled_by_policy')
    groups = {}
    totals = {}
    node_rows = []
    for node in snapshot['nodes']:
        reasons = list(blocked)
        if not node['ready']:
            reasons.append('node_not_ready')
        if node['unschedulable']:
            reasons.append('node_cordoned')
        if any(node['labels'].get(k) != v for k, v in selector.items()):
            reasons.append('personal_storage_node_selector')
        if any(node['labels'].get(k) != v for k,v in runtime_selector(settings).items()):
            reasons.append('runtime_image_node_selector')
        if volume and not affinity_matches(node, volume.get('node_affinity', {})):
            reasons.append('personal_volume_node_affinity')
        if any(t['effect'] in {'NoSchedule', 'NoExecute'} and not tolerates(t, settings.get('gpu_tolerations', []))
               for t in node['taints']):
            reasons.append('untolerated_node_taint')
        for resource, counts in node['resources'].items():
            if counts['capacity'] == counts['allocatable'] == 0:
                continue
            entry = totals.setdefault(resource, dict(capacity=0, allocatable=0, requested=0, free=0))
            for key in entry:
                entry[key] += counts[key]
            row_reasons = list(reasons)
            if not counts['supported']:
                row_reasons.append('runtime_image_not_supported')
            usable = not row_reasons
            # Partition by resource and real model label, never by user input.
            group_key = (resource, node['model'])
            group = groups.setdefault(group_key, {'resource': resource, 'model': node['model'],
                'selector': {}, 'eligible_free': 0, 'eligible_allocatable': 0, 'nodes': []})
            if usable:
                group['eligible_free'] += counts['free']
                group['eligible_allocatable'] += counts['allocatable']
                group['nodes'].append(node['name'])
            node_rows.append({'name': node['name'], 'model': node['model'],
                'memory_mib_hint': node.get('memory_mib_hint'), 'sharing_strategy': node['sharing_strategy'],
                'resource': resource, **counts, 'eligible': usable, 'excluded_reasons': row_reasons})
    quotas = snapshot['quotas']
    profiles = []
    for group in groups.values():
        resource = group['resource']
        remaining = min((max(q['hard'][resource] - q['used'].get(resource, 0), 0)
                         for q in quotas if resource in q['hard']), default=None)
        group['quota_remaining'] = remaining
        group['available'] = min(group['eligible_free'], remaining) if remaining is not None else group['eligible_free']
        group['slug'] = 'gpu-' + hashlib.sha256((resource + '\0' + group['model']).encode()).hexdigest()[:16]
        if group['eligible_allocatable'] and allowed and mode != 'disabled':
            profiles.append(group)
    profiles.sort(key=lambda g: (g['resource'], g['model']))
    # Model groups share one quota: sum by resource first, apply quota only once.
    available_by_resource = {}
    for group in profiles:
        available_by_resource[group['resource']] = available_by_resource.get(group['resource'], 0) + group['eligible_free']
    for resource in available_by_resource:
        remaining = min((max(q['hard'][resource] - q['used'].get(resource, 0), 0)
                         for q in quotas if resource in q['hard']), default=None)
        if remaining is not None:
            available_by_resource[resource] = min(available_by_resource[resource], remaining)
    return {'resources': totals, 'nodes': node_rows, 'namespace_quota': quotas,
        'pending_requested': snapshot['pending_requested'],
        'allocation': {'allowed': allowed, 'mode': mode, 'blocked_reasons': blocked,
                       'available': sum(available_by_resource.values()), 'profiles': profiles}}
