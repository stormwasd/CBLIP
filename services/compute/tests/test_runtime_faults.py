import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from compute.runtime import Jupyter, MutationUnknown, RuntimeUnavailable


@pytest.fixture
def runtime(tmp_path):
    (tmp_path/'project-a').write_text('test-only-not-a-real-token')
    settings=SimpleNamespace(backend_token_dir=str(tmp_path),project=lambda _:{'backend_url':os.environ['SIM_JUPYTER_URL'],'kernel_name':'project_a'})
    instance=Jupyter(settings,'project-a')
    yield instance
    instance.close()


def test_read_unavailability_never_means_code_should_be_replayed(runtime):
    with pytest.raises(RuntimeUnavailable):runtime.matching_sessions('tasks/sample/task.ipynb')


def test_failed_session_post_is_mutation_unknown_not_safe_retry(runtime):
    with pytest.raises(MutationUnknown):runtime.create_session('tasks/sample/task.ipynb')
