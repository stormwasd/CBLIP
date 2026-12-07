import importlib.util
from pathlib import Path

import pytest


spec=importlib.util.spec_from_file_location('compute_deployment_prepare',Path(__file__).parents[3]/'deploy/compute/prepare.py')
prepare=importlib.util.module_from_spec(spec);spec.loader.exec_module(prepare)


def base():
    return {'policy':{'max_active_kernels':4,'lease_seconds':20,'heartbeat_seconds':3,'max_output_bytes':262144},
            'checkpoint_limits':{'max_archive_bytes':33554432,'max_file_bytes':8388608,'max_business_bytes':16384}}


def test_operational_limits_are_configurable_without_changing_resource_ownership():
    result=prepare.apply_overrides(base(),{'policy':{'max_active_kernels':2},'checkpoint_limits':{'max_operation_seconds':90}})
    assert result['policy']['max_active_kernels']==2 and result['checkpoint_limits']['max_operation_seconds']==90


@pytest.mark.parametrize('override',[{'projects':[]},{'policy':{'backend_url':'http://other'}},
    {'policy':{'max_active_kernels':True}},{'policy':{'lease_seconds':10,'heartbeat_seconds':5}},
    {'checkpoint_limits':{'max_archive_bytes':1048576,'max_file_bytes':8388608}}])
def test_invalid_or_identity_changing_overrides_are_rejected(override):
    with pytest.raises(ValueError):prepare.apply_overrides(base(),override)
