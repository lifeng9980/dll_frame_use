"""S03: real Windows mutex, pending/open/unknown lifetime and process handoff.

The OS mutex is never mocked. Child processes run only ownership/SDK-open
substitutes; no instrument, camera or GUI IO is performed.
"""
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import uuid

import pytest

from irworkbench.station_ownership import MutexBroker, OwnershipBusy, StationOwnership


def unique_name():
    return 'Global'+chr(92)+'IRWorkbench.S03.Test.' + uuid.uuid4().hex


def scope_for(name):
    return StationOwnership(broker=MutexBroker(name=name))


def test_delayed_broker_reserve_cannot_timeout_and_leave_orphan_pending(monkeypatch):
    name=unique_name();broker=MutexBroker(name=name);scope=StationOwnership(broker=broker)
    entered=threading.Event();gate=threading.Event();results=[];sdk_opens=[]
    dispatch=broker._dispatch
    def delayed(operation,*args):
        if operation=='reserve':entered.set();assert gate.wait(8)
        return dispatch(operation,*args)
    monkeypatch.setattr(broker,'_dispatch',delayed)
    def request():
        try:
            r=scope.reserve('instrument');results.append(r)
            # Simulate a signed open failure (out=0), not an orphaned pending.
            r.failed();scope.finish()
        except Exception as error:results.append(error)
    thread=threading.Thread(target=request);thread.start()
    assert entered.wait(1)
    try:
        assert not threading.Event().wait(5.1)
        assert thread.is_alive() and not results and not sdk_opens
    finally:gate.set()
    thread.join(3)
    assert not thread.is_alive() and len(results)==1 and not isinstance(results[0],Exception)
    contender=scope_for(name);r=contender.reserve('fx3');r.failed();contender.finish()


def test_pending_scope_end_cannot_release_before_open_settlement():
    name=unique_name();scope=scope_for(name);r=scope.reserve('instrument:power')
    scope.finish()
    assert scope.snapshot()['pending']==1
    contender=scope_for(name)
    with pytest.raises(OwnershipBusy):contender.reserve('fx3')
    r.failed()
    next_r=contender.reserve('fx3');next_r.opened();next_r.released();contender.finish()


def test_last_handle_disconnect_does_not_end_the_station_session():
    name=unique_name();scope=scope_for(name)
    first=scope.reserve('instrument:power');first.opened()
    second=scope.reserve('detector');second.opened()
    first.released();second.released()
    assert scope.snapshot()['live']==0
    contender=scope_for(name)
    with pytest.raises(OwnershipBusy):contender.reserve('fx3')
    scope.finish()
    r=contender.reserve('fx3');r.failed();contender.finish()


def test_multiple_owner_threads_share_one_mutex_and_finish_on_stable_owner():
    name=unique_name();scope=scope_for(name);tokens=[];errors=[]
    def open_from_worker(resource):
        try:
            r=scope.reserve(resource);r.opened();tokens.append(r)
        except Exception as error:errors.append(error)
    threads=[threading.Thread(target=open_from_worker,args=(kind,)) for kind in ('instrument:p','detector','fx3')]
    for t in threads:t.start()
    for t in threads:t.join(3)
    assert not errors and len(tokens)==3
    assert scope.snapshot()['live']==3
    contender=scope_for(name)
    scope.finish()
    for r in tokens[:-1]:r.released()
    with pytest.raises(OwnershipBusy):contender.reserve('instrument:other')
    tokens[-1].released()
    r=contender.reserve('instrument:other');r.failed();contender.finish()


def test_open_failure_without_resource_does_not_lock_out_later_attempt():
    name=unique_name();scope=scope_for(name)
    r=scope.reserve('instrument:p');r.failed()
    assert scope.snapshot()['pending']==0
    contender=scope_for(name);next_r=contender.reserve('fx3');next_r.failed();contender.finish();scope.finish()


def test_windows_global_default_key_is_configuration_independent():
    from irworkbench.station_ownership import MUTEX_NAME
    assert MUTEX_NAME==('Global'+chr(92)+'IRWorkbench.V5.RealStation.v1')


@pytest.fixture
def app():
    from PySide6 import QtCore
    return QtCore.QCoreApplication.instance() or QtCore.QCoreApplication([])


class CallError(RuntimeError):
    def __init__(self,status):self.status=status;super().__init__('injected SDK status '+str(status))


def fake_sdk():
    from types import SimpleNamespace
    return SimpleNamespace(build_id='test',binding=SimpleNamespace(SdkCallError=CallError,
        IR_OK=0,IR_IO_ERROR=5,IR_INVALID_HANDLE=2,IR_BUSY=9,IR_BAD_ARGUMENT=3,IR_CANCELLED=8))


def test_instrument_and_fx3_share_scope_and_reject_before_first_open(app):
    from types import SimpleNamespace
    from irworkbench.config import DeviceConfig,StationConfig,CaptureConfig
    from irworkbench.gui.station_worker import _StationWorker
    from irworkbench.gui.capture_worker import _CaptureWorker
    name=unique_name();scope=scope_for(name);calls=[]
    class Instrument:
        connected=False
        def __init__(self,*args):pass
        def connect(self,key):calls.append('instrument-open');self.connected=True
        def is_connected(self,key):return self.connected
        def disconnect(self,key):self.connected=False
        def close(self):self.connected=False
    class Camera:
        def __init__(self,*args):pass
        def open(self):calls.append('fx3-open')
        def start(self):pass
        def close(self):calls.append('fx3-close')
    cfg=StationConfig('first',Path('unused'),{'p':DeviceConfig('dmm6500',{},dmm_mode='dcv')},
                      capture=CaptureConfig('fx3','mock',14,2,100,0))
    station=_StationWorker(cfg,lambda _:fake_sdk(),Instrument,ownership=scope)
    capture=_CaptureWorker(cfg,lambda _:fake_sdk(),Camera,ownership=scope,owns_ownership=False)
    station._connect('p');capture.open()
    assert calls[:2]==['instrument-open','fx3-open']
    assert scope.snapshot()['live']==2
    station._disconnect('p')
    assert scope.snapshot()['live']==1
    contender=scope_for(name)
    with pytest.raises(OwnershipBusy):contender.reserve('detector')
    capture.close()
    # Closing only camera cannot release a shared station session.
    with pytest.raises(OwnershipBusy):contender.reserve('detector')
    station._close()
    r=contender.reserve('detector');r.failed();contender.finish()


def test_consumed_instrument_io_error_retains_unknown_after_worker_closed(app):
    from irworkbench.config import DeviceConfig,StationConfig
    from irworkbench.gui.station_worker import _StationWorker
    name=unique_name();scope=scope_for(name)
    class Instrument:
        connected=False
        def __init__(self,*args):pass
        def connect(self,key):self.connected=True
        def is_connected(self,key):return self.connected
        def close(self):self.connected=False;raise CallError(5)
    cfg=StationConfig('x',Path('unused'),{'p':DeviceConfig('dmm6500',{})})
    worker=_StationWorker(cfg,lambda _:fake_sdk(),Instrument,ownership=scope)
    worker._connect('p');worker._close()
    assert scope.snapshot()['unknown']==1
    assert worker._closing
    contender=scope_for(name)
    with pytest.raises(OwnershipBusy):contender.reserve('fx3')


@pytest.mark.parametrize('backend',['raw_replay','fx3'])
def test_offline_camera_bypasses_mutex_but_fx3_is_refused_before_open(app,backend):
    from irworkbench.config import StationConfig,CaptureConfig
    from irworkbench.gui.capture_worker import _CaptureWorker
    name=unique_name();owner=scope_for(name);r=owner.reserve('instrument');r.opened()
    scope=scope_for(name);calls=[]
    class Camera:
        def __init__(self,*args):pass
        def open(self):calls.append('open')
        def start(self):calls.append('start')
        def close(self):calls.append('close')
    cfg=StationConfig('changed-id',Path('unused'),{},capture=CaptureConfig(backend,'mock',14,2,100,0))
    worker=_CaptureWorker(cfg,lambda _:fake_sdk(),Camera,ownership=scope)
    errors=[];worker.failed.connect(lambda *args:errors.append(args))
    worker.open()
    if backend=='raw_replay':assert calls[:2]==['open','start'] and not errors
    else:assert not calls and errors and 'owned' in errors[0][1]
    worker.close();r.released();owner.finish()


def test_detector_scope_and_consumed_close_unknown_pin(app,monkeypatch):
    from dataclasses import replace
    from types import SimpleNamespace
    from irworkbench.config import StationConfig
    from irworkbench.gui.station_worker import _StationWorker
    name=unique_name();scope=scope_for(name);calls=[]
    class Detector:
        is_open=False;state='closed';ack_history=()
        def __init__(self,*args,**kwargs):pass
        def open(self):calls.append('detector-open');self.is_open=True
        def close(self):self.is_open=False;raise CallError(5)
    cfg=StationConfig('id',Path('unused'),{})
    cfg=replace(cfg,detector=SimpleNamespace(profile=Path('p'),features=Path('f'),connection={}))
    worker=_StationWorker(cfg,lambda _:fake_sdk(),None,detector_factory=Detector,
                          profile_loader=lambda *_:None,ownership=scope)
    monkeypatch.setattr(worker,'_check_detector_power',lambda **_:True)
    worker._detector_command('detector_open')
    assert calls==['detector-open'] and scope.snapshot()['live']==1
    worker._close()
    assert scope.snapshot()['unknown']==1
    with pytest.raises(OwnershipBusy):scope_for(name).reserve('fx3')


def test_busy_instrument_close_retains_then_owner_retry_handoffs(app):
    from irworkbench.config import StationConfig,DeviceConfig
    from irworkbench.gui.station_worker import _StationWorker
    name=unique_name();scope=scope_for(name)
    class Instrument:
        connected=False;busy=True
        def __init__(self,*args):pass
        def connect(self,key):self.connected=True
        def is_connected(self,key):return self.connected
        def close(self):
            if self.busy:raise CallError(9)
            self.connected=False
    worker=_StationWorker(StationConfig('id',Path('unused'),{'p':DeviceConfig('dmm6500',{})}),
                          lambda _:fake_sdk(),Instrument,ownership=scope)
    worker._connect('p')
    with pytest.raises(CallError):worker._close()
    assert not worker._closing and scope.snapshot()['live']==1
    contender=scope_for(name)
    with pytest.raises(OwnershipBusy):contender.reserve('fx3')
    worker._station.busy=False;worker._close()
    r=contender.reserve('fx3');r.failed();contender.finish()


@pytest.mark.parametrize('close_error',[False,True])
def test_fx3_open_failure_and_native_release_unknown_are_distinct(app,close_error):
    from irworkbench.config import StationConfig,CaptureConfig
    from irworkbench.gui.capture_worker import _CaptureWorker
    name=unique_name();scope=scope_for(name)
    class Camera:
        native_released=True
        def __init__(self,*args):pass
        def open(self):
            if not close_error:
                error=CallError(3);error.function='IR_OpenFrames';raise error
            self.native_released=False
        def start(self):pass
        def close(self):
            if close_error:raise RuntimeError('driver release unknown')
    cfg=StationConfig('id',Path('unused'),{},capture=CaptureConfig('fx3','mock',14,1,100,0))
    worker=_CaptureWorker(cfg,lambda _:fake_sdk(),Camera,ownership=scope)
    worker.open();worker.close()
    contender=scope_for(name)
    if close_error:
        assert scope.snapshot()['unknown']==1
        with pytest.raises(OwnershipBusy):contender.reserve('instrument')
    else:
        assert not scope.snapshot()['held']
        r=contender.reserve('instrument');r.failed();contender.finish()


def test_scope_finishing_rejects_fresh_real_open_but_allows_cleanup():
    from irworkbench.station_ownership import OwnershipError
    scope=scope_for(unique_name());r=scope.reserve('fx3');r.opened();scope.finish()
    with pytest.raises(OwnershipError):scope.reserve('detector')
    r.released();assert not scope.snapshot()['held']


# stdin/stdout JSON protocol keeps the winner alive until its peer has inspected
# the native boundary. Parent never holds or inherits the station mutex handle.
CHILD=r'''
import json,sys,os
from pathlib import Path
from types import SimpleNamespace
from PySide6 import QtCore
from irworkbench.config import CaptureConfig,DeviceConfig,StationConfig
from irworkbench.gui.station_worker import _StationWorker
from irworkbench.gui.capture_worker import _CaptureWorker
from irworkbench.station_ownership import MutexBroker,StationOwnership
name,station_id,resource,mode=sys.argv[1:]
app=QtCore.QCoreApplication([])
scope=StationOwnership(broker=MutexBroker(name=name))
class Error(RuntimeError):
    def __init__(self,status):self.status=status;super().__init__('injected close failure')
sdk=SimpleNamespace(build_id='test',binding=SimpleNamespace(SdkCallError=Error,
    IR_IO_ERROR=5,IR_BUSY=9,IR_BAD_ARGUMENT=3,IR_INVALID_HANDLE=2,IR_CANCELLED=8))
def boundary():
    print(json.dumps({'event':'sdk_open_enter','pid':os.getpid(),'station_id':station_id,'resource':resource}),flush=True)
class Instrument:
    connected=False
    def __init__(self,*args):pass
    def connect(self,key):boundary();self.connected=True
    def is_connected(self,key):return self.connected
    def close(self):
        self.connected=False
        if mode=='unknown':raise Error(5)
class Camera:
    def __init__(self,*args):pass
    def open(self):boundary()
    def start(self):pass
    def close(self):
        if mode=='unknown':raise Error(5)
cfg=StationConfig(station_id,Path('unused'),{'p':DeviceConfig('dmm6500',{})},
                  capture=CaptureConfig('fx3','mock',14,2,100,0))
if resource=='fx3':
    worker=_CaptureWorker(cfg,lambda _:sdk,Camera,ownership=scope)
else:
    worker=_StationWorker(cfg,lambda _:sdk,Instrument,ownership=scope)
errors=[]
worker.failed.connect(lambda *args:errors.append(args))
print(json.dumps({'event':'ready','pid':os.getpid()}),flush=True)
assert sys.stdin.readline().strip()=='go'
try:
    if resource=='fx3':worker.open()
    else:worker._connect('p')
except Exception as error:errors.append(('open',str(error)))
if errors:
    print(json.dumps({'event':'denied','reason':errors}),flush=True)
else:
    command=sys.stdin.readline().strip()
    if command=='crash':os._exit(71)
    assert command=='finish'
    if resource=='fx3':worker.close()
    else:worker._close()
    print(json.dumps({'event':'finished','state':scope.snapshot()}),flush=True)
    sys.stdin.readline()
'''


def child(name,station_id='same-station',resource='instrument:power',mode='normal'):
    return subprocess.Popen([sys.executable,'-B','-u','-c',CHILD,name,station_id,resource,mode],
                            stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,
                            text=True,env={**os.environ,'PYTHONDONTWRITEBYTECODE':'1'})


def recv(proc):
    line=proc.stdout.readline()
    assert line,proc.stderr.read()
    return json.loads(line)


def send(proc,value):proc.stdin.write(value+'\n');proc.stdin.flush()


def stop_child(proc):
    if proc.poll() is None:
        try:send(proc,'crash')
        except (BrokenPipeError,OSError):pass
    # uv's venv executable can be a launcher: use IPC to exit the actual Python
    # interpreter, rather than terminating only the Popen launcher PID.
    proc.wait(timeout=5)


@pytest.mark.parametrize('other_id',['same-station','renamed-and-moved-config'])
def test_simultaneous_two_processes_only_one_reaches_sdk_open(other_id):
    name=unique_name();a=child(name);b=child(name,other_id,'fx3')
    try:
        assert recv(a)['event']==recv(b)['event']=='ready'
        send(a,'go');send(b,'go')
        results=[recv(a),recv(b)]
        assert sorted(r['event'] for r in results)==['denied','sdk_open_enter']
        winner=(a,b)[next(i for i,r in enumerate(results) if r['event']=='sdk_open_enter')]
        send(winner,'finish');assert recv(winner)['event']=='finished'
    finally:
        stop_child(a);stop_child(b)


@pytest.mark.parametrize('mode',['normal','unknown','killed'])
def test_two_process_normal_unknown_and_crash_handoff(mode):
    name=unique_name();owner=child(name,mode='unknown' if mode=='unknown' else 'normal')
    try:
        assert recv(owner)['event']=='ready';send(owner,'go');assert recv(owner)['event']=='sdk_open_enter'
        contender=scope_for(name)
        with pytest.raises(OwnershipBusy):contender.reserve('fx3')
        if mode=='killed':
            stop_child(owner)
        else:
            send(owner,'finish');state=recv(owner)
            if mode=='unknown':
                assert state['state']['unknown']==1
                with pytest.raises(OwnershipBusy):contender.reserve('fx3')
                stop_child(owner)
            # For normal mode owner process intentionally stays alive after releasing.
        # Windows can signal process termination before the owner's thread/object
        # teardown is observable to a zero-time wait. Each retry is a new explicit
        # nonblocking acquisition, never a waiting/fallback implementation.
        from time import monotonic, sleep
        deadline=monotonic()+2
        while True:
            try:
                r=contender.reserve('fx3');break
            except OwnershipBusy:
                if monotonic()>=deadline:raise
                sleep(.01)
        r.opened();r.released();contender.finish()
    finally:stop_child(owner)
