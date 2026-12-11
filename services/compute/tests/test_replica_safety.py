from types import SimpleNamespace

import pytest

from compute.runtime import RuntimeMissing
from compute.settings import Settings
from compute.worker import assert_gateway_owner


def test_gateway_reconfiguration_does_not_adopt_live_bindings():
    for state in ['RESERVED', 'CREATING', 'ACTIVE', 'CLOSING']:
        with pytest.raises(RuntimeMissing, match='GATEWAY_OWNERSHIP_MISMATCH'):
            assert_gateway_owner(SimpleNamespace(state=state, gateway_id='original'), {'gateway_id': 'different'})
    assert_gateway_owner(SimpleNamespace(state='CLOSED', gateway_id='original'), {'gateway_id': 'new'})
    assert_gateway_owner(None, {'gateway_id': 'new'})
    assert_gateway_owner(SimpleNamespace(state='ACTIVE', gateway_id='original'), {'gateway_id': 'original'})


@pytest.mark.parametrize('config', [dict(worker_threads=0), dict(worker_threads=33),
    dict(db_pool_overflow=-1), dict(db_pool_size=65), dict(worker_threads=4),
    dict(worker_threads=2, db_pool_size=4, db_pool_overflow=0)])
def test_pool_budget_refuses_heartbeat_starvation(config):
    with pytest.raises(ValueError):
        Settings(**config)


def test_pool_budget_can_scale_with_worker_threads():
    settings = Settings(worker_threads=4, db_pool_size=12, db_pool_overflow=4)
    assert settings.worker_threads == 4
