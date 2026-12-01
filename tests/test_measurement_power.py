"""S02 supply evidence and the live measurement publication boundary."""
from concurrent.futures import CancelledError
from dataclasses import replace
import json
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest
from PySide6 import QtWidgets

from irworkbench.gui import capture_worker as module
from irworkbench.power import MeasurementPowerError
from irworkbench import storage
from test_capture_worker import Camera, SDK, config, feed, frame, healthy_power, wait_for
from test_capture import NativeCapture, sdk
from irworkbench.capture import CaptureSession


@pytest.fixture
def live():
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    controllers = []
    def make(power, backend='fx3'):
        camera = Camera()
        controller = module.CaptureController(config(backend), sdk_loader=lambda _: SDK,
                   session_factory=lambda *_: camera, power_evidence=power)
        stopped, failures, completed = [], [], []
        controller.stopped.connect(lambda: stopped.append(True))
        controller.failed.connect(lambda *args: failures.append(args))
        controller.completed.connect(lambda *args: completed.append(args))
        controllers.append((controller, stopped))
        wait_for(lambda: controller._source_opened)
        controller._set_preview_enabled(False)
        feed(controller, 1, 2, 3)
        return controller, camera, failures, completed
    yield make
    for controller, stopped in controllers:
        controller.close()
        wait_for(lambda: stopped)
        controller.deleteLater()
    app.processEvents()


def reading(**changes):
    return {"output_enabled": True, "setpoint_v": 12., "current_limit_a": 2.,
            "measured_v": 12., "measured_a": .1, **changes}


def failed_record(root, stage=None):
    [path] = root.rglob('record.json')
    record = json.loads(path.read_text(encoding='utf-8'))
    assert record['status'] == 'failed'
    assert record['batches'] == []
    assert set(p.name for p in path.parent.iterdir()) == {'record.json'}
    fault = record['power_evidence']['fault']
    assert fault['reason']
    assert record['power_evidence']['units'] == {'voltage': 'V', 'current': 'A'}
    if stage:
        assert fault['stage'] == stage
    return record


@pytest.mark.parametrize('bad', ['expired', 'uninitialized', 'off', 'setpoint', 'current', 'nan'])
def test_invalid_evidence_never_reads(live, tmp_path, bad):
    now = [100.]
    power = healthy_power(clock=lambda: now[0], max_age_ms=200)
    if bad == 'expired':
        now[0] += .201
    elif bad == 'uninitialized':
        power.set_initialized(False)
    else:
        changes = {'off': {'output_enabled': False}, 'setpoint': {'setpoint_v': 13.},
                   'current': {'measured_a': 5.}, 'nan': {'measured_v': float('nan')}}
        power.observe('supply', 2, reading(**changes[bad]))
    controller, camera, failures, completed = live(power)
    assert controller.acquire(tmp_path, {})
    wait_for(lambda: failures)
    assert 'read' not in camera.calls and not completed
    failed_record(tmp_path, 'pre-read')


@pytest.mark.parametrize('kind', ['unhealthy', 'expired', 'expired_recovered'])
@pytest.mark.parametrize('sdk_cancelled', [False, True])
def test_fault_during_native_read_stops_once_even_without_gui(live, tmp_path, kind, sdk_cancelled):
    now = [100.]
    power = healthy_power(clock=lambda: now[0], max_age_ms=200)
    controller, camera, failures, completed = live(power)
    entered, release, stop = Event(), Event(), Event()
    def read():
        entered.set()
        assert release.wait(3)
        if sdk_cancelled:
            raise CancelledError('native stopped')
        return frame(50)
    camera.on_read = read
    camera.on_request_stop = stop.set
    try:
        assert controller.acquire(tmp_path, {})
        wait_for(entered.is_set)
        if kind == 'unhealthy':
            power.observe('supply', 1, reading(measured_a=5.))
        else:
            now[0] += .201
            if kind == 'expired_recovered':
                for channel in (1, 2):
                    power.observe('supply', channel, reading())
        # No Qt event pumping here: the independent deadline observer must stop.
        assert stop.wait(1)
        assert camera.calls.count('request_stop') == 1
    finally:
        release.set()
    wait_for(lambda: failures)
    assert not completed
    failed_record(tmp_path, 'reading')
    assert camera.calls.count('request_stop') == 1
    # A new validated round can succeed; the old observer cannot stop it.
    for channel in (1, 2):
        power.observe('supply', channel, reading())
    power.set_initialized(True)
    camera.on_read = lambda: frame(100)
    wait_for(lambda: controller._source_opened)
    feed(controller, 60, 61, 62)
    next_root = tmp_path / 'next'
    assert controller.acquire(next_root, {})
    wait_for(lambda: completed)
    assert camera.calls.count('request_stop') == 1


@pytest.mark.parametrize('hook', ['index', 'terminal_json'])
def test_staging_and_prepublication_failures_are_record_only(live, tmp_path, monkeypatch, hook):
    now = [100.]
    power = healthy_power(clock=lambda: now[0], max_age_ms=200)
    controller, camera, failures, completed = live(power)
    entered, release = Event(), Event()
    def barrier():
        entered.set()
        assert release.wait(3)
    if hook == 'index':
        original = storage._write_frame_index
        def write_index(*args):
            original(*args)
            barrier()
        monkeypatch.setattr(storage, '_write_frame_index', write_index)
    else:
        original = Path.write_text
        def write_text(path, text, *args, **kwargs):
            result = original(path, text, *args, **kwargs)
            if path.name == '.record.json.tmp' and json.loads(text)['status'] == 'completed':
                barrier()
            return result
        monkeypatch.setattr(Path, 'write_text', write_text)
    try:
        assert controller.acquire(tmp_path, {})
        wait_for(entered.is_set)
        [path] = tmp_path.rglob('record.json')
        running = json.loads(path.read_text(encoding='utf-8'))
        assert running['status'] == 'running' and running['batches'] == []
        assert not path.with_name('frames.raw').exists()
        assert not path.with_name('frames.csv').exists()
        now[0] += .201
        for channel in (1, 2):
            power.observe('supply', channel, reading())
    finally:
        release.set()
    wait_for(lambda: failures)
    assert not completed and 'request_stop' not in camera.calls
    failed_record(tmp_path, 'staging' if hook == 'index' else 'publishing')


def test_final_publication_decision_is_not_rewritten_by_later_expiry(live, tmp_path, monkeypatch):
    now = [100.]
    power = healthy_power(clock=lambda: now[0], max_age_ms=200)
    controller, camera, failures, completed = live(power)
    original = Path.replace
    visible = []
    def replace(path, target):
        if path.name == '.record.json.tmp' and json.loads(path.read_text())['status'] == 'completed':
            now[0] += .201  # After the final decision, just before the OS rename.
        result = original(path, target)
        if Path(target).name == 'record.json':
            visible.append(json.loads(Path(target).read_text())['status'])
        return result
    monkeypatch.setattr(Path, 'replace', replace)
    assert controller.acquire(tmp_path, {})
    wait_for(lambda: completed or failures)
    assert completed and not failures
    assert visible == ['running', 'completed']
    [path] = tmp_path.rglob('record.json')
    assert json.loads(path.read_text())['status'] == 'completed'


def test_peek_is_nonconsuming_and_recovery_does_not_heal_active_round():
    now = [100.]
    power = healthy_power(clock=lambda: now[0], max_age_ms=200)
    before = power.peek()['channels']
    token = power.begin()
    try:
        now[0] += .2
        token.check()  # Existing station semantics include the exact deadline.
        assert power.peek()['channels'] == before
        now[0] += .001
        for channel in (1, 2):
            power.observe('supply', channel, reading())
        with pytest.raises(MeasurementPowerError, match='expired'):
            token.check()
        next_round = power.begin()
        next_round.check()
        next_round.close()
    finally:
        token.close()


def test_raw_replay_does_not_require_supply_evidence(live, tmp_path):
    controller, camera, failures, completed = live(None, backend='raw_replay')
    assert controller.acquire(tmp_path, {})
    wait_for(lambda: completed or failures)
    assert completed and not failures and 'read' in camera.calls


@pytest.mark.parametrize('failure_point', ['pre-read', 'native-read'])
@pytest.mark.parametrize('native_cancelled', [False, True])
def test_real_capture_session_mock_abi_has_no_invalid_delivery(tmp_path, live, sdk, failure_point, native_cancelled):
    native = NativeCapture(sdk.binding)
    mock_sdk = SimpleNamespace(binding=sdk.binding, libraries=SimpleNamespace(station=native),
                               build_id=sdk.build_id)
    power = healthy_power()
    actual_read = native.IR_ReadFrames
    stopped = Event()
    if failure_point == 'pre-read':
        power.observe('supply', 1, None, error='lost supply')
    else:
        def fail_during_read(*args):
            result = actual_read(*args)
            power.observe('supply', 2, reading(measured_a=5.))
            assert stopped.wait(1)
            return sdk.binding.IR_CANCELLED if native_cancelled else result
        native.IR_ReadFrames = fail_during_read
    actual_stop = native.IR_RequestStop
    def request_stop():
        actual_stop()
        stopped.set()
    native.IR_RequestStop = request_stop
    worker = module._CaptureWorker(config(), lambda _: mock_sdk, CaptureSession, power_evidence=power)
    completed, failures = [], []
    worker.completed.connect(lambda *args: completed.append(args))
    worker.failed.connect(lambda *args: failures.append(args))
    worker.open()
    try:
        worker.record(module._Round(tmp_path, {}))
        assert failures and not completed
        failed_record(tmp_path, 'pre-read' if failure_point == 'pre-read' else 'reading')
        names = [call[0] for call in native.calls]
        assert names.count('read') == (failure_point == 'native-read')
        assert names.count('cancel') == (failure_point == 'native-read')
    finally:
        worker.close()
    assert not native.active


def test_live_missing_power_fails_without_read_and_has_only_record(tmp_path):
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    camera = Camera()
    controller = module.CaptureController(config(), sdk_loader=lambda _: SDK,
                                         session_factory=lambda *_: camera)
    stopped, failures, completed = [], [], []
    controller.stopped.connect(lambda: stopped.append(True))
    controller.failed.connect(lambda *args: failures.append(args))
    controller.completed.connect(lambda *args: completed.append(args))
    try:
        wait_for(lambda: controller._source_opened)
        controller._set_preview_enabled(False)
        feed(controller, 1, 2, 3)
        assert controller.acquire(tmp_path, {})
        wait_for(lambda: failures or completed)
        assert 'read' not in camera.calls
        assert not completed
        records = list(tmp_path.rglob('record.json'))
        assert len(records) == 1
        record = json.loads(records[0].read_text(encoding='utf-8'))
        assert record['status'] == 'failed'
        assert record['batches'] == []
        assert record['power_evidence']['fault']['stage'] == 'pre-read'
        assert set(path.name for path in records[0].parent.iterdir()) == {'record.json'}
    finally:
        controller.close()
        wait_for(lambda: stopped)
        controller.deleteLater()
        app.processEvents()
