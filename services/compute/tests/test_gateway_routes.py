import pytest
from compute.gateway_routes import resolve, GatewayRouteError


def project():
    return {'gateway_id': 'a1', 'backend_url': 'http://jupyter-a1:8888', 'kernel_project': 'a',
            'additional_gateways': [{'gateway_id': 'a2', 'backend_url': 'http://jupyter-a2:8888'}]}


def test_initial_assignment_is_stable_and_uses_both_dedicated_backends():
    p = project()
    choices = [resolve(p, 'task_' + str(i)) for i in range(50)]
    assert {r['gateway_id'] for r in choices} == {'a1', 'a2'}
    assert choices == [resolve(p, 'task_' + str(i)) for i in range(50)]
    assert all(r['kernel_project'] == 'a' for r in choices)
    assert p['backend_url'] == 'http://jupyter-a1:8888'


def test_live_binding_is_pinned_even_if_assignment_pool_changes():
    p = project()
    p['additional_gateways'].append({'gateway_id': 'a3', 'backend_url': 'http://jupyter-a3:8888'})
    assert resolve(p, 'task_1', 'a2')['backend_url'] == 'http://jupyter-a2:8888'
    with pytest.raises(GatewayRouteError, match='refuse reassignment'):
        resolve(p, 'task_1', 'removed-gateway')


@pytest.mark.parametrize('route', [
    {'gateway_id': 'a1', 'backend_url': 'http://different'},
    {'gateway_id': 'bad id', 'backend_url': 'http://different'},
    {'gateway_id': 'a2', 'backend_url': 'http://name:secret@different'},
    {'gateway_id': 'a2', 'backend_url': 'http://different?token=bad'},
    {'gateway_id': 'a2', 'backend_url': 'file:///tmp/unsafe'},
    {'gateway_id': 'a2', 'backend_url': 'http://different', 'mount_override': '/other'},
])
def test_ambiguous_or_credential_bearing_route_config_is_rejected(route):
    p = project()
    p['additional_gateways'] = [route]
    with pytest.raises(GatewayRouteError):
        resolve(p, 'task_1')
