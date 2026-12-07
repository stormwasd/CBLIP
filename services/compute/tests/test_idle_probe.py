"""Protocol ambiguity cannot become a fresh idle observation."""
import json
import threading

import pytest
import websocket

from compute.runtime import Jupyter,RuntimeUnavailable


@pytest.mark.parametrize('messages,valid',[
    (['reply','idle'],True),(['idle','reply'],True),
    (['foreign-idle','reply'],False),(['idle'],False),(['reply'],False),
    (['foreign-busy','reply'],False)])
def test_probe_requires_its_own_reply_and_idle(monkeypatch,messages,valid):
    class Socket:
        closed=False
        def send(self,raw):
            request=json.loads(raw);self.id=request['header']['msg_id']
            assert request['header']['msg_type']=='kernel_info_request'
            assert request['content']=={} and request['channel']=='shell'
        def settimeout(self,value):pass
        def recv(self):
            if not self.events:raise websocket.WebSocketTimeoutException()
            kind=self.events.pop(0)
            return json.dumps({'header':{'msg_type':'kernel_info_reply' if kind=='reply' else 'status'},
                'parent_header':{'msg_id':'foreign' if kind.startswith('foreign-') else self.id},
                'content':{'execution_state':'busy' if kind=='foreign-busy' else 'idle'}})
        def close(self):self.closed=True
    socket=Socket();socket.events=list(messages)
    monkeypatch.setattr(websocket,'create_connection',lambda *a,**k:socket)
    runtime=object.__new__(Jupyter);runtime.base='http://owned-runtime';runtime.token='test-only'
    if valid:runtime.confirm_idle('session','kernel',threading.Event(),timeout=.01)
    else:
        with pytest.raises(RuntimeUnavailable):runtime.confirm_idle('session','kernel',threading.Event(),timeout=.01)
    assert socket.closed
