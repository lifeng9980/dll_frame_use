"""Capture controller contracts: synthetic cameras plus the frozen SDK RAW backend."""

from concurrent.futures import CancelledError
from contextlib import nullcontext
from dataclasses import replace
import csv
import json
import os
from pathlib import Path
from threading import Event, Thread, get_ident
from time import monotonic, sleep
from types import SimpleNamespace

import numpy as np
import pytest
from PySide6 import QtCore, QtTest, QtWidgets

from irworkbench.capture import CapturedBatch, FrameStamp
from irworkbench.config import CaptureConfig, StationConfig, PowerChannel, PowerConfig
from irworkbench.power import PowerEvidence
from irworkbench.gui import capture_worker as module
from irworkbench.sdk import DEFAULT_SDK_PREFIX, load_installed_sdk


BINDING = SimpleNamespace(IR_HAS_SEQUENCE=1, IR_HAS_DRIVER_SEQUENCE=2, IR_HAS_LOSS=4,
                          IR_SEQUENCE_IS_CALLBACK=8, IR_PIXELS_INVERTED=16,
                          IR_TIME_UNKNOWN=0, IR_TIME_SOURCE=1, IR_TIME_HOST=2,
                          IR_TIME_RECORDED_MONOTONIC=3, IR_TIME_RECORDED_RELATIVE=4, IR_CANCELLED=8)
SDK = SimpleNamespace(binding=BINDING, build_id='test-sdk')


def healthy_power(*, clock=monotonic, max_age_ms=60000):
    role = PowerChannel('supply', 1, 12, 2, .15, .1, 1.9, .01)
    power = PowerConfig(role, replace(role, channel=2), 0, max_age_ms, 10, .3, 1, .3, 1, .02)
    evidence = PowerEvidence(power, clock=clock)
    for channel in (1, 2):
        evidence.observe('supply', channel, dict(output_enabled=True, setpoint_v=12.,
                         current_limit_a=2., measured_v=12., measured_a=.1))
    evidence.set_initialized(True)
    return evidence


class ArchiveTransaction:
    def batch_transaction(self):
        return nullcontext()


def config(backend='fx3', name='fake', stale_ms=1000):
    return StationConfig('capture-test', Path('unused'), {}, stale_ms=stale_ms,
                         capture=CaptureConfig(backend, name, 14, 2, 100, 0))


def frame(sequence=1, *, timestamp=None, fields=1, origin=1, driver=0, lost=0):
    pixels = np.full((1, 2, 3), sequence, dtype=np.uint16)
    pixels.flags.writeable = False
    stamp = FrameStamp(sequence, driver, sequence * 100 if timestamp is None else timestamp,
                       lost, fields, origin, 0)
    return CapturedBatch(pixels, (stamp,), 14)


def wait_for(condition, timeout=4):
    deadline = monotonic() + timeout
    while not condition() and monotonic() < deadline:
        QtTest.QTest.qWait(5)
    assert condition()


@pytest.fixture(scope='module')
def app():
    return QtWidgets.QApplication.instance() or QtWidgets.QApplication([])


class Camera:
    def __init__(self, sdk=SDK, source=None):
        self.calls = []
        self.on_open = self.on_stop = self.on_read = self.on_request_stop = None
        self.close_error = None

    def open(self):
        self.calls.append('open')
        if self.on_open:
            self.on_open()

    def start(self):
        self.calls.append('start')

    def preview(self):
        self.calls.append('preview')
        return None

    def read_batch(self, *args):
        self.calls.append('read')
        if self.on_read:
            return self.on_read()
        return frame(50)

    def request_stop(self):
        self.calls.append('request_stop')
        if self.on_request_stop:
            self.on_request_stop()

    def stop(self):
        self.calls.append('stop')
        if self.on_stop:
            self.on_stop()

    def close(self):
        self.calls.append('close')
        if self.close_error:
            raise self.close_error


@pytest.fixture
def controller_factory(app):
    controllers = []
    def create(backend='fx3', stale_ms=1000):
        camera = Camera()
        # Feed readiness tests explicitly; real owner ticks return no synthetic evidence.
        camera.preview = lambda: None
        controller = module.CaptureController(config(backend, stale_ms=stale_ms),
            sdk_loader=lambda prefix: SDK, session_factory=lambda sdk, source: camera,
            power_evidence=healthy_power())
        readiness, stopped, failures = [], [], []
        controller.ready.connect(readiness.append)
        controller.stopped.connect(lambda: stopped.append(True))
        controller.failed.connect(lambda op, text: failures.append((op, text)))
        controllers.append((controller, stopped))
        wait_for(lambda: readiness)
        controller._set_preview_enabled(False)
        return controller, camera, readiness, stopped, failures
    yield create
    for controller, stopped in controllers:
        controller.close()
        wait_for(lambda: stopped)
        controller.deleteLater()
    app.processEvents()


def feed(controller, *sequences):
    for sequence in sequences:
        controller._preview_result(frame(sequence))


def test_fx3_requires_three_advancing_snapshots_and_acquire_enforces_readiness(controller_factory, tmp_path):
    controller, camera, ready, _, _ = controller_factory()
    assert ready[-1] is False
    assert controller.acquire(tmp_path, {}) is False
    feed(controller, 1)
    assert ready[-1] is False
    assert controller.acquire(tmp_path, {}) is False
    feed(controller, 8)  # Latest-frame snapshots can skip callback sequence numbers.
    assert ready[-1] is False
    feed(controller, 15)
    assert ready[-1] is True
    assert controller.acquire(tmp_path, {}) is True
    assert controller.acquire(tmp_path, {}) is False


@pytest.mark.parametrize('bad', [frame(3), frame(2), frame(4, timestamp=300),
    frame(4, fields=0), frame(4, fields=1 | 4, lost=1)])
def test_regressing_or_invalid_new_preview_revokes_readiness(controller_factory, tmp_path, bad):
    controller, _, ready, _, _ = controller_factory()
    feed(controller, 1, 2, 3)
    assert ready[-1]
    controller._preview_result(bad)
    assert ready[-1] is False
    assert controller.acquire(tmp_path, {}) is False
    feed(controller, 10, 11)
    assert ready[-1] is False
    feed(controller, 12)
    assert ready[-1] is True


def test_fx3_polling_samples_faster_than_the_50_hz_source(controller_factory):
    controller, camera, _, _, _ = controller_factory()
    samples = []
    def observe_tick():
        # Inspect Qt timer properties on its owner thread, never mutate it from GUI.
        timer = controller._worker._preview_timer
        samples.append((monotonic(), get_ident(),
                        QtCore.QThread.currentThread() == timer.thread(),
                        timer.interval(), timer.timerType()))
    camera.preview = observe_tick
    controller._set_preview_enabled(True)
    try:
        deadline = monotonic() + 4
        while len(samples) < 12 and monotonic() < deadline:
            QtWidgets.QApplication.processEvents()
            sleep(.002)
        assert len(samples) >= 12
    finally:
        controller._set_preview_enabled(False)
    assert len({sample[1] for sample in samples}) == 1
    assert samples[0][1] != get_ident()
    assert all(sample[2] and 0 < sample[3] <= 10
               and sample[4] == QtCore.Qt.TimerType.PreciseTimer for sample in samples)
    assert np.median(np.diff([sample[0] for sample in samples])) < .020


def test_unchanged_snapshot_neither_displays_nor_renews_readiness(controller_factory, monkeypatch):
    controller, _, ready, _, _ = controller_factory(stale_ms=80)
    clock = [10.]
    monkeypatch.setattr(module, "monotonic", lambda: clock[0])
    previews = []
    controller.previewed.connect(previews.append)
    feed(controller, 1, 2, 3)
    assert ready[-1]

    clock[0] += 0.04
    controller._preview_result(None)
    assert ready[-1]
    assert len(previews) == 3

    clock[0] += 0.05
    controller._preview_result(None)
    assert not ready[-1]
    assert len(previews) == 3


def test_sequence_validity_bits_and_unknown_clock_follow_sdk_contract(controller_factory):
    controller, _, ready, _, _ = controller_factory()
    for i in range(3):
        controller._preview_result(frame(0, fields=2, driver=i+1, timestamp=0, origin=0))
    assert ready[-1] is True  # Driver-only evidence is valid; unknown time adds no constraint.
    controller._preview_result(frame(0, fields=2, driver=3, timestamp=100, origin=0))
    assert ready[-1] is False  # Timestamp changes cannot rescue a repeated valid sequence.


def test_clock_origin_change_rebuilds_readiness_without_cross_clock_comparison(controller_factory):
    controller, _, ready, _, _ = controller_factory()
    feed(controller, 1, 2, 3)
    controller._preview_result(frame(4, timestamp=1, origin=2))
    assert ready[-1] is False
    controller._preview_result(frame(5, timestamp=2, origin=2))
    assert ready[-1] is False
    controller._preview_result(frame(6, timestamp=3, origin=2))
    assert ready[-1] is True


def test_ready_evidence_expires_even_without_another_preview_callback(controller_factory, tmp_path):
    controller, _, ready, _, _ = controller_factory(stale_ms=80)
    feed(controller, 1, 2, 3)
    assert ready[-1]
    QtTest.QTest.qWait(120)
    assert ready[-1] is False
    assert controller.acquire(tmp_path, {}) is False
    feed(controller, 4, 5)
    assert ready[-1] is False
    feed(controller, 6)
    assert ready[-1] is True


def test_acquire_checks_age_without_relying_on_qt_timer_delivery(controller_factory, tmp_path, monkeypatch):
    controller, _, ready, _, _ = controller_factory()
    clock = [10.]
    monkeypatch.setattr(module, 'monotonic', lambda: clock[0], raising=False)
    feed(controller, 1, 2, 3)
    assert ready[-1]
    clock[0] += 2
    assert controller.acquire(tmp_path, {}) is False
    assert ready[-1] is False


def test_preview_error_and_restart_each_revoke_fx3_readiness(controller_factory):
    controller, _, ready, _, _ = controller_factory()
    feed(controller, 1, 2, 3)
    controller._failed('preview', 'snapshot error')
    assert ready[-1] is False
    feed(controller, 4, 5, 6)
    assert ready[-1]
    controller._opened()  # A new start creates a new stamp epoch.
    assert ready[-1] is False
    feed(controller, 1, 2)
    assert ready[-1] is False
    feed(controller, 3)
    assert ready[-1]


def test_configuration_barrier_rejects_acquire_old_inflight_and_ack_baseline(controller_factory,tmp_path,monkeypatch):
    controller,camera,ready,_,_=controller_factory()
    clock=[10.]
    monkeypatch.setattr(module,'monotonic',lambda:clock[0])
    feed(controller,1,2,3)
    assert ready[-1]
    assert controller.set_configuration_active(True) is True
    assert controller.set_configuration_active(True) is False
    assert ready[-1] is False
    assert controller.acquire(tmp_path,{}) is False
    feed(controller,4,5,6)
    assert ready[-1] is False
    clock[0]=11.
    assert controller.set_configuration_active(False) is True
    controller._set_preview_enabled(False)
    for seq in (7,8,9):
        controller._preview_result(frame(seq),10.5)  # started before the final ACK
    assert ready[-1] is False
    controller._preview_result(frame(10),11.)  # baseline, not a new-frame proof
    feed(controller,11,12)
    assert ready[-1] is False
    feed(controller,13)
    assert ready[-1] is True
    assert camera.calls==['open','start']


def test_configuration_barrier_cannot_enter_during_round_or_close(controller_factory,tmp_path):
    controller,_,_,_,_=controller_factory('raw_replay')
    assert controller.acquire(tmp_path,{})
    assert controller.set_configuration_active(True) is False
    controller.close()
    assert controller.set_configuration_active(True) is False
    assert controller.set_configuration_active(False) is False


def test_raw_configuration_barrier_restores_direct_acquisition(controller_factory,tmp_path):
    controller,_,ready,_,_=controller_factory('raw_replay')
    assert controller.set_configuration_active(True)
    assert ready[-1] is False
    assert not controller.acquire(tmp_path,{})
    assert controller.set_configuration_active(False)
    assert ready[-1] is True
    assert controller.acquire(tmp_path,{})


def test_configuration_barrier_preserves_per_round_discard(controller_factory,tmp_path):
    controller,camera,_,_,_=controller_factory('raw_replay')
    from dataclasses import replace
    controller._worker._options = replace(config('raw_replay').capture,discard_frames=7)
    calls=[]
    def read(*args):
        calls.append(args)
        return frame(100)
    camera.read_batch=read
    assert controller.set_configuration_active(True)
    assert controller.set_configuration_active(False)
    assert controller.acquire(tmp_path,{})
    wait_for(lambda:calls)
    assert calls==[(2,100,7)]


def test_completed_batch_rejects_older_or_equal_previews_before_rebuilding_ready(controller_factory,tmp_path):
    controller,_,ready,_,_=controller_factory()
    previews=[]
    controller.previewed.connect(previews.append)
    feed(controller,1,2,3)
    previews.clear()
    controller._completed(tmp_path,frame(50))
    controller._set_preview_enabled(False)
    feed(controller,4,5,6,50)
    assert previews==[]
    assert ready[-1] is False
    feed(controller,51,52)
    assert ready[-1] is False
    feed(controller,53)
    assert ready[-1] is True
    assert [int(p[0,0]) for p in previews]==[51,52,53]


@pytest.mark.parametrize('snapshot', [frame(0, fields=2, driver=100), frame(51, timestamp=5000)])
def test_completed_floor_requires_comparable_sequence_and_newer_same_clock(controller_factory,tmp_path,snapshot):
    controller,_,ready,_,_=controller_factory()
    previews=[]
    controller.previewed.connect(previews.append)
    controller._completed(tmp_path,frame(50))
    controller._set_preview_enabled(False)
    controller._preview_result(snapshot)
    assert previews==[]
    assert ready[-1] is False


def test_restart_clears_completed_batch_floor_for_new_sequence_epoch(controller_factory,tmp_path):
    controller,_,ready,_,_=controller_factory()
    controller._completed(tmp_path,frame(50))
    controller._opened()
    controller._set_preview_enabled(False)
    feed(controller,1,2,3)
    assert ready[-1] is True


def test_raw_completed_batch_does_not_display_retained_older_snapshot(controller_factory,tmp_path):
    controller,_,ready,_,_=controller_factory('raw_replay')
    previews=[]
    controller.previewed.connect(previews.append)
    controller._completed(tmp_path,frame(50))
    controller._preview_result(frame(40))
    controller._preview_result(frame(50))
    assert previews==[]
    assert ready[-1] is True
    controller._preview_result(frame(51))
    assert int(previews[-1][0,0])==51


def test_delayed_preview_delivery_cannot_count_as_fresh_evidence(controller_factory):
    controller,_,ready,_,_=controller_factory(stale_ms=1000)
    feed(controller,1,2,3)
    assert ready[-1]
    controller._preview_result(frame(4),monotonic()-2)
    assert ready[-1] is False
    feed(controller,5,6)
    assert ready[-1] is False
    feed(controller,7)
    assert ready[-1] is True


def test_async_cancel_restarts_on_owner_thread_and_rebuilds_readiness(app,tmp_path):
    cameras=[]
    entered,release=Event(),Event()
    class StreamingCamera(Camera):
        def __init__(self,sdk,source):
            super().__init__(sdk,source)
            self.owner=get_ident()
            self.sequence=0
            self.rounds=0
            cameras.append(self)
        def start(self):
            assert get_ident()==self.owner
            self.sequence=0
            super().start()
        def preview(self):
            assert get_ident()==self.owner
            self.sequence+=1
            self.calls.append('preview')
            return frame(self.sequence)
        def read_batch(self,*args):
            assert get_ident()==self.owner
            self.calls.append('read')
            self.rounds+=1
            if self.rounds==1:
                entered.set()
                if not release.wait(3):
                    raise TimeoutError('test did not cancel active read')
                raise CancelledError('controlled native cancellation')
            return frame(self.sequence+10)
        def request_stop(self):
            assert get_ident()!=self.owner
            super().request_stop()
            release.set()
        def stop(self):
            assert get_ident()==self.owner
            super().stop()
        def close(self):
            assert get_ident()==self.owner
            super().close()
    controller=module.CaptureController(config(),sdk_loader=lambda prefix:SDK,session_factory=StreamingCamera,
                                        power_evidence=healthy_power())
    ready,failures,done,stopped=[],[],[],[]
    controller.ready.connect(ready.append)
    controller.failed.connect(lambda op,text:failures.append((op,text)))
    controller.completed.connect(lambda path,batch:done.append((path,batch)))
    controller.stopped.connect(lambda:stopped.append(True))
    try:
        wait_for(lambda:ready and ready[-1])
        assert len([c for c in cameras[0].calls if c=='preview'])>=3
        assert controller.acquire(tmp_path,{})
        wait_for(entered.is_set)
        assert controller.cancel() is True
        assert controller.cancel() is False
        wait_for(lambda:failures)
        assert failures[-1][0]=='cancel'
        assert ready[-1] is False
        assert controller.acquire(tmp_path,{}) is False
        # The new start reset preview sequence to one; three new observations
        # must be collected, independent of the original source epoch.
        wait_for(lambda:ready[-1])
        camera=cameras[0]
        assert camera.calls.count('start')==2
        assert camera.calls.count('stop')==1
        assert camera.calls.count('request_stop')==1
        assert controller.acquire(tmp_path,{})
        wait_for(lambda:done or len(failures)>1)
        assert len(failures)==1,failures
        assert controller.cancel() is False
        assert camera.calls.count('start')==2
        records=[json.loads(p.read_text(encoding='utf-8')) for p in tmp_path.glob('*/record.json')]
        assert sorted(r['status'] for r in records)==['cancelled','completed']
    finally:
        release.set()
        controller.close()
        wait_for(lambda:stopped)
        assert controller.native_released is True
        controller.deleteLater()


def test_raw_replay_can_acquire_without_preview(controller_factory, tmp_path):
    controller, _, ready, _, _ = controller_factory('raw_replay')
    assert ready[-1] is True
    controller._preview_result(None)
    assert ready[-1] is True
    assert controller.acquire(tmp_path, {}) is True


def test_controller_rejects_acquire_before_open_completes_and_after_stop(app, tmp_path):
    entered, release = Event(), Event()
    camera = Camera()
    camera.on_open = lambda: (entered.set(), release.wait(3))
    controller = module.CaptureController(config('raw_replay'), sdk_loader=lambda prefix: SDK,
                                          session_factory=lambda sdk, source: camera)
    stopped = []
    controller.stopped.connect(lambda: stopped.append(True))
    try:
        wait_for(entered.is_set)
        assert controller.acquire(tmp_path, {}) is False
        controller.close()
        release.set()
        wait_for(lambda: stopped)
        assert 'start' not in camera.calls
        assert controller.acquire(tmp_path, {}) is False
    finally:
        release.set()
        controller.close()
        wait_for(lambda: stopped)
        controller.deleteLater()


@pytest.fixture
def worker(app, monkeypatch):
    camera = Camera()
    instance = module._CaptureWorker(config(), lambda prefix: SDK, lambda sdk, source: camera,
                                     power_evidence=healthy_power())
    instance.open()
    terminals, failures = [], []
    class Archive(ArchiveTransaction):
        def __init__(self, destination, kind, metadata):
            self.directory = Path(destination)
        def add_batch(self, batch, sdk):
            pass
        def finish(self, status, **kwargs):
            terminals.append(status)
    monkeypatch.setattr(module, 'RunArchive', Archive)
    instance.failed.connect(lambda op, text: failures.append((op,text)))
    yield instance, camera, terminals, failures
    instance.close()


def test_cancel_before_read_does_not_stop_or_restart_camera(worker, tmp_path):
    instance, camera, terminals, failures = worker
    request = module._Round(tmp_path, {})
    assert instance.cancel(request)
    instance.record(request)
    assert terminals == ['cancelled']
    assert failures[-1][0] == 'cancel'
    assert camera.calls == ['open', 'start']
    assert instance.cancel(request) is False


def test_cancel_after_read_failure_freezes_terminal_before_archive_io(worker, tmp_path, monkeypatch):
    instance, camera, terminals, failures = worker
    request = module._Round(tmp_path, {})
    cancellations = []
    class Archive:
        directory = tmp_path
        def __init__(self, *args):
            pass
        def finish(self, status, **kwargs):
            terminals.append(status)
            cancellations.append(instance.cancel(request))
    monkeypatch.setattr(module, 'RunArchive', Archive)
    def fail():
        raise TimeoutError('native timeout')
    camera.on_read = fail
    instance.record(request)
    assert cancellations == [False]
    assert terminals == ['failed']
    assert failures[-1][0] == 'record'
    assert 'native timeout' in failures[-1][1]
    assert camera.calls == ['open','start','read']
    assert instance.cancel(request) is False


def test_latched_native_cancel_stops_and_restarts_once_then_rejects_repeat(worker, tmp_path):
    instance, camera, terminals, failures = worker
    request = module._Round(tmp_path,{})
    def read():
        assert instance.cancel(request) is True
        assert instance.cancel(request) is False
        raise CancelledError('native read stopped')
    camera.on_read = read
    instance.record(request)
    assert terminals == ['cancelled']
    assert failures[-1][0] == 'cancel'
    assert camera.calls == ['open','start','read','request_stop','stop','start']
    assert instance.cancel(request) is False


def test_unrequested_native_cancel_does_not_restart_source(worker, tmp_path):
    instance,camera,terminals,failures=worker
    def fail():
        raise CancelledError('external operation cancelled')
    camera.on_read=fail
    instance.record(module._Round(tmp_path,{}))
    assert terminals==['cancelled']
    assert camera.calls==['open','start','read']


def test_close_arriving_during_cancel_stop_prevents_restart(worker, tmp_path):
    instance,camera,terminals,failures=worker
    request=module._Round(tmp_path,{})
    def read():
        assert instance.cancel(request)
        raise CancelledError('cancelled')
    camera.on_read=read
    camera.on_stop=lambda:instance.request_close(request)
    instance.record(request)
    assert camera.calls==['open','start','read','request_stop','stop']
    instance.close()
    assert camera.calls[-1]=='close'


def test_close_arriving_before_native_request_stop_returns_prevents_restart(worker, tmp_path):
    instance,camera,terminals,failures=worker
    request=module._Round(tmp_path,{})
    # The native request is allowed from another thread; close intent must latch
    # before it waits for that short cancellation critical section.
    def request_stop():
        thread=Thread(target=lambda:instance.request_close(request))
        thread.start()
        assert instance._closing.wait(1)
        return thread
    threads=[]
    camera.on_request_stop=lambda:threads.append(request_stop())
    def read():
        assert instance.cancel(request)
        raise CancelledError('cancelled')
    camera.on_read=read
    instance.record(request)
    for thread in threads:
        thread.join(1)
        assert not thread.is_alive()
    assert camera.calls==['open','start','read','request_stop']


def test_archive_commit_and_failure_terminal_both_reject_cancel(worker,tmp_path,monkeypatch):
    instance,camera,terminals,failures=worker
    request=module._Round(tmp_path,{})
    attempts=[]
    class Archive(ArchiveTransaction):
        directory=tmp_path
        def __init__(self,*args):
            pass
        def add_batch(self,batch,sdk):
            attempts.append(instance.cancel(request))
            raise OSError('disk full during archive')
        def finish(self,status,**kwargs):
            terminals.append(status)
            attempts.append(instance.cancel(request))
    monkeypatch.setattr(module,'RunArchive',Archive)
    instance.record(request)
    assert attempts==[False,False]
    assert terminals==['failed']
    assert camera.calls==['open','start','read']


def test_close_error_explicitly_reports_uncertain_release_and_stops_thread(controller_factory):
    controller,camera,ready,stopped,failures=controller_factory('raw_replay')
    camera.close_error=RuntimeError('native CloseFrames failed')
    controller.close()
    wait_for(lambda:stopped)
    assert len(stopped)==1
    assert controller.native_released is False
    assert failures[-1][0]=='close'
    assert 'native CloseFrames failed' in failures[-1][1]
    assert 'uncertain' in failures[-1][1].lower() or 'unknown' in failures[-1][1].lower()
    assert ready[-1] is False
    assert camera.calls.count('close')==1


def test_successful_close_reports_release_before_stopped(controller_factory):
    controller,camera,_,stopped,_=controller_factory('raw_replay')
    assert controller.native_released is False
    release_at_stop=[]
    controller.stopped.connect(lambda:release_at_stop.append(controller.native_released))
    controller.close()
    wait_for(lambda:stopped)
    assert release_at_stop==[True]
    assert camera.calls.count('close')==1


def test_frozen_sdk_raw_rounds_use_one_session_without_preview_or_restart(app,tmp_path):
    prefix=Path(os.environ.get('IRWORKBENCH_TEST_SDK',DEFAULT_SDK_PREFIX))
    if 'IRWORKBENCH_TEST_SDK' not in os.environ and not prefix.is_dir():
        pytest.skip('Frozen SDK install is unavailable')
    sdk=load_installed_sdk(prefix)
    replay=tmp_path/'input'
    replay.mkdir()
    pixels=np.arange(4*2*3,dtype=np.uint16).reshape(4,2,3)
    pixels.tofile(replay/'frames.raw')
    with (replay/'frames.csv').open('w',newline='',encoding='utf-8') as stream:
        writer=csv.writer(stream)
        writer.writerow(('frame_index','width','height','pixel_format','storage_bits','bit_depth',
                         'application_sequence','source_timestamp_ns','lost_frames'))
        for i in range(4):
            writer.writerow((i,3,2,'RAW16_LE',16,14,10+i,1000+i,0))
    controller=module.CaptureController(config('raw_replay',str(replay)),sdk_loader=lambda path:sdk)
    ready,done,failures,stopped=[],[],[],[]
    controller.ready.connect(ready.append)
    controller.completed.connect(lambda path,batch:done.append((path,batch)))
    controller.failed.connect(lambda op,msg:failures.append((op,msg)))
    controller.stopped.connect(lambda:stopped.append(True))
    try:
        wait_for(lambda:ready and ready[-1])
        for index in range(2):
            assert controller.acquire(tmp_path,{'round':index})
            wait_for(lambda:len(done)==index+1 or failures)
            assert failures==[]
            np.testing.assert_array_equal(done[-1][1].pixels,pixels[index*2:index*2+2])
            record=json.loads((done[-1][0]/'record.json').read_text(encoding='utf-8'))
            assert record['status']=='completed'
            assert record['measurement_class']=='replay'
            assert record['sdk_build_id']==sdk.build_id
            assert controller.cancel() is False
    finally:
        controller.close()
        wait_for(lambda:stopped)
        controller.deleteLater()
