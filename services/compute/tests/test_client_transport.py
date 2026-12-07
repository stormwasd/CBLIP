"""Read retries must never turn a failed mutation into a second dispatch."""
import importlib.util
import io
from pathlib import Path
import urllib.error
import urllib.request

import pytest

spec=importlib.util.spec_from_file_location('compute_service_client',Path(__file__).parents[1]/'client.py')
client=importlib.util.module_from_spec(spec);spec.loader.exec_module(client)


@pytest.mark.parametrize('method,expected',[('GET',2),('POST',1)])
def test_transport_read_can_retry_but_post_never_does(monkeypatch,method,expected):
    class Opener:
        calls=0
        def open(self,request,timeout):
            self.calls+=1
            if self.calls==1:raise urllib.error.URLError('owned connection interruption')
            return io.BytesIO(b'{"status":"confirmed"}')
    monkeypatch.setattr(client.time,'sleep',lambda _:None)
    opener=Opener();request=urllib.request.Request('http://owned-task',method=method)
    if method=='GET':assert client.request_json(opener,request)=={'status':'confirmed'}
    else:
        with pytest.raises(urllib.error.URLError):client.request_json(opener,request)
    assert opener.calls==expected
