"""Offline RAW replay through the frozen SDK, plus native-call failure injection."""
import csv
import ctypes as c
import os
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import numpy as np
import pytest

from irworkbench.capture import CaptureSession, CaptureSource, CaptureIntegrityError
from irworkbench.sdk import DEFAULT_SDK_PREFIX, load_installed_sdk


@pytest.fixture
def sdk():
    explicit_prefix = os.environ.get("IRWORKBENCH_TEST_SDK")
    if explicit_prefix is not None:
        return load_installed_sdk(explicit_prefix)
    if not DEFAULT_SDK_PREFIX.is_dir():
        pytest.skip("frozen SDK not installed")
    return load_installed_sdk(DEFAULT_SDK_PREFIX)


def raw_fixture(path, dtype=np.uint16, sequences=(10, 11, 12), lost=None):
    path.mkdir()
    pixels = (np.arange(len(sequences) * 6, dtype=dtype) + 10).reshape(-1, 2, 3)
    if dtype == np.uint32:
        pixels += 100000
    pixels.tofile(path / "frames.raw")
    with (path / "frames.csv").open("w", newline="", encoding="utf-8") as stream:
        writer = csv.writer(stream)
        writer.writerow(["width", "height", "pixel_format", "bit_depth", "application_sequence",
                         "driver_sequence", "source_timestamp_ns", "lost_frames"])
        for index, sequence in enumerate(sequences):
            writer.writerow([3, 2, "RAW32_LE" if dtype == np.uint32 else "RAW16_LE",
                             24 if dtype == np.uint32 else 14, sequence, sequence + 100,
                             1000000000 + index * 1000000, (lost or {}).get(index, 0)])
    return pixels


@pytest.mark.parametrize("dtype", [np.uint16, np.uint32])
def test_real_replay_preserves_raw_axes_dtype_and_stamps(sdk, tmp_path, dtype):
    expected = raw_fixture(tmp_path / "RAW 回放", dtype)
    with CaptureSession(sdk, CaptureSource.raw_replay(tmp_path / "RAW 回放")) as capture:
        capture.start()
        assert capture.preview() is None  # RAW has no producer until formal read.
        batch = capture.read_batch(3)
        np.testing.assert_array_equal(batch.pixels, expected)
        assert batch.pixels.dtype == dtype and batch.pixels.shape == (3, 2, 3)
        assert batch.valid_bits == (24 if dtype == np.uint32 else 14)
        assert [s.sequence for s in batch.stamps] == [10, 11, 12]
        assert [s.driver_sequence for s in batch.stamps] == [110, 111, 112]
        assert batch.stamps[0].timestamp_ns == 1000000000
        assert batch.stamps[0].time_origin == sdk.binding.IR_TIME_SOURCE
        preview = capture.preview()
        np.testing.assert_array_equal(preview.pixels, expected[-1:])
        assert capture.preview() is None  # retained stale snapshot isn't emitted twice.
        assert batch.pixels.flags.writeable is False


def test_preview_does_not_consume_measurement_frames(sdk, tmp_path):
    expected = raw_fixture(tmp_path / "raw")
    with CaptureSession(sdk, CaptureSource.raw_replay(tmp_path / "raw")) as capture:
        capture.start()
        first = capture.read_batch(1)
        capture.preview()
        second = capture.read_batch(2)
        np.testing.assert_array_equal(first.pixels, expected[:1])
        np.testing.assert_array_equal(second.pixels, expected[1:])


def test_preview_reuses_sdk_buffer_and_publishes_independent_frames(sdk, tmp_path, monkeypatch):
    expected = raw_fixture(tmp_path / "raw")
    with CaptureSession(sdk, CaptureSource.raw_replay(tmp_path / "raw")) as capture:
        capture.start()
        allocate = capture._allocate
        allocations = []

        def track(frames):
            allocation = allocate(frames)
            allocations.append(allocation[0])
            return allocation

        monkeypatch.setattr(capture, "_allocate", track)
        assert capture.preview() is None
        capture.read_batch(1)
        first = capture.preview()
        assert capture.preview() is None
        capture.read_batch(1)
        second = capture.preview()

        assert len(allocations) == 3  # One preview buffer and two independent batch reads.
        assert not np.shares_memory(first.pixels, second.pixels)
        assert not first.pixels.flags.writeable
        np.testing.assert_array_equal(first.pixels, expected[:1])
        np.testing.assert_array_equal(second.pixels, expected[1:2])


@pytest.mark.parametrize("sequences,lost", [((10, 12, 13), None), ((10, 11, 12), {1: 1})])
def test_gap_never_returns_formal_batch(sdk, tmp_path, sequences, lost):
    expected = raw_fixture(tmp_path / "raw", sequences=sequences, lost=lost)
    with CaptureSession(sdk, CaptureSource.raw_replay(tmp_path / "raw")) as capture:
        capture.start()
        with pytest.raises(sdk.binding.SdkCallError) as error:
            capture.read_batch(3)
        assert error.value.status == sdk.binding.IR_FRAME_GAP
        diagnostic = error.value.diagnostics
        assert diagnostic is capture.last_diagnostics
        assert diagnostic.completed_frames == 1
        assert diagnostic.discarded_frames == 0
        assert [stamp.sequence for stamp in diagnostic.stamps] == [10]
        np.testing.assert_array_equal(diagnostic.pixels, expected[:1])
        # The rejected frame/stamp is not part of the SDK's completed prefix.
        assert not diagnostic.pixels.flags.writeable


def test_end_of_stream_partial_batch_is_failure(sdk, tmp_path):
    expected = raw_fixture(tmp_path / "raw")
    with CaptureSession(sdk, CaptureSource.raw_replay(tmp_path / "raw")) as capture:
        capture.start()
        with pytest.raises(sdk.binding.SdkCallError) as error:
            capture.read_batch(3, discard_frames=1)
        assert error.value.status == sdk.binding.IR_END_OF_STREAM
        diagnostic = error.value.diagnostics
        assert diagnostic.stage == "read"
        assert diagnostic.requested_frames == 3 and diagnostic.completed_frames == 2
        assert diagnostic.requested_discard_frames == diagnostic.discarded_frames == 1
        assert [stamp.sequence for stamp in diagnostic.stamps] == [11, 12]
        np.testing.assert_array_equal(diagnostic.pixels, expected[1:])


def test_real_flush_partial_end_of_stream_keeps_discard_count_and_no_pixels(sdk, tmp_path):
    raw_fixture(tmp_path / "raw")
    with CaptureSession(sdk, CaptureSource.raw_replay(tmp_path / "raw")) as capture:
        capture.start()
        with pytest.raises(sdk.binding.SdkCallError) as error:
            capture.read_batch(1, discard_frames=4)
        assert error.value.status == sdk.binding.IR_END_OF_STREAM
        diagnostic = error.value.diagnostics
        assert diagnostic.stage == "flush"
        assert diagnostic.completed_frames == 0 and diagnostic.discarded_frames == 3
        assert diagnostic.requested_discard_frames == 4
        assert diagnostic.pixels.shape == (0, 2, 3) and diagnostic.stamps == ()


def test_discard_and_restart_clear_preview_and_sequence_history(sdk, tmp_path):
    expected = raw_fixture(tmp_path / "raw")
    with CaptureSession(sdk, CaptureSource.raw_replay(tmp_path / "raw")) as capture:
        capture.start()
        batch = capture.read_batch(2, discard_frames=1)
        np.testing.assert_array_equal(batch.pixels, expected[1:])
        capture.preview()
        capture.stop()
        capture.start()
        assert capture.preview() is None
        np.testing.assert_array_equal(capture.read_batch(1).pixels, expected[:1])


def test_cross_thread_cancel_then_owner_cleanup_allows_reopen(sdk, tmp_path):
    raw_fixture(tmp_path / "raw")
    capture = CaptureSession(sdk, CaptureSource.raw_replay(tmp_path / "raw"))
    capture.open()
    capture.start()
    with ThreadPoolExecutor(1) as pool:
        pool.submit(capture.request_stop).result()
    with pytest.raises(sdk.binding.SdkCallError) as error:
        capture.read_batch(1)
    assert error.value.status == sdk.binding.IR_CANCELLED
    capture.close()
    capture.close()
    with CaptureSession(sdk, CaptureSource.raw_replay(tmp_path / "raw")) as reopened:
        reopened.start()
        assert len(reopened.read_batch(1).stamps) == 1


def test_lifecycle_rejects_foreign_thread(sdk, tmp_path):
    raw_fixture(tmp_path / "raw")
    with CaptureSession(sdk, CaptureSource.raw_replay(tmp_path / "raw")) as capture:
        with ThreadPoolExecutor(1) as pool:
            with pytest.raises(RuntimeError, match="thread"):
                pool.submit(capture.start).result()


class NativeCapture:
    """Returns SDK statuses and fills official ABI views, without hardware access."""
    def __init__(self, binding):
        self.binding = binding
        self.calls = []
        self.sequences = [10, 11]
        self.completed = 2
        self.close_status = 0
        self.stop_status = 0
        self.read_status = 0
        self.active = False
        self.close_consumes_on_error = True

    def IR_OpenFrames(self, backend, name, valid_bits, actual, err, size):
        self.calls.append(("open", backend, name, valid_bits))
        if self.active:
            return self.binding.IR_BUSY
        self.active = True
        actual._obj.geometry.width = 3
        actual._obj.geometry.height = 2
        actual._obj.geometry.valid_bits = 14
        actual._obj.data_type = self.binding.IR_TYPE_U16
        return 0

    def IR_StartFrames(self, err, size):
        self.calls.append(("start",))
        return 0

    def IR_FlushFrames(self, count, timeout, discarded, err, size):
        self.calls.append(("flush", count, timeout))
        discarded._obj.value = count
        return 0

    def IR_ReadFrames(self, timeout, batch_ptr, err, size):
        self.calls.append(("read", timeout))
        batch = batch_ptr._obj
        batch.pixels.frames = self.completed
        output = c.cast(batch.pixels.data, c.POINTER(c.c_uint16))
        for i in range(self.completed * 6):
            output[i] = i + 20
        for i in range(self.completed):
            batch.stamps[i].fields = self.binding.IR_HAS_SEQUENCE
            batch.stamps[i].sequence = self.sequences[i]
        if self.read_status:
            err.value = b"native read failure"
        return self.read_status

    def IR_RequestStop(self):
        self.calls.append(("cancel",))

    def IR_StopFrames(self, err, size):
        self.calls.append(("stop",))
        return self.stop_status

    def IR_CloseFrames(self, err, size):
        self.calls.append(("close",))
        if self.close_status == 0 or self.close_consumes_on_error:
            self.active = False
        return self.close_status


@pytest.fixture
def native(sdk):
    station = NativeCapture(sdk.binding)
    return SimpleNamespace(binding=sdk.binding, libraries=SimpleNamespace(station=station)), station


def test_fx3_uses_same_sdk_navigation_and_flushes_before_batch(native):
    sdk, station = native
    with CaptureSession(sdk, CaptureSource.fx3("FX3", valid_bits=14)) as capture:
        capture.start()
        capture.read_batch(2, timeout_ms=250, discard_frames=3)
    assert station.calls == [("open", sdk.binding.IR_DIRECTSHOW, b"FX3", 14),
                             ("start",), ("flush", 3, 250), ("read", 250),
                             ("stop",), ("close",)]


@pytest.mark.parametrize("completed,sequences", [(1, [10]), (2, [10, 12]), (2, [10, 10])])
def test_success_status_with_invalid_batch_is_rejected(native, completed, sequences):
    sdk, station = native
    station.completed, station.sequences = completed, sequences
    with CaptureSession(sdk, CaptureSource.fx3("FX3")) as capture:
        capture.start()
        with pytest.raises(CaptureIntegrityError):
            capture.read_batch(2)


def test_old_frames_across_batches_are_rejected(native):
    sdk, station = native
    with CaptureSession(sdk, CaptureSource.fx3("FX3")) as capture:
        capture.start()
        capture.read_batch(2)
        with pytest.raises(CaptureIntegrityError, match="stale|sequence"):
            capture.read_batch(2)


@pytest.mark.parametrize("status_name", ["IR_IO_ERROR", "IR_BUSY", "IR_BAD_ARGUMENT"])
def test_close_error_consumed_source_never_retries_against_new_source(native, status_name):
    sdk, station = native
    capture = CaptureSession(sdk, CaptureSource.fx3("FX3"))
    capture.open()
    capture.start()
    station.close_status = getattr(sdk.binding, status_name)
    with pytest.raises(sdk.binding.SdkCallError) as error:
        capture.close()
    assert error.value.status == station.close_status
    station.close_status = 0
    with CaptureSession(sdk, CaptureSource.fx3("new source")) as new_source:
        new_source.start()
        previous_calls = list(station.calls)
        capture.close()
        capture.stop()
        capture.request_stop()
        assert station.calls == previous_calls
        assert station.active
        assert len(new_source.read_batch(2).stamps) == 2
    assert any("retired" in note for note in error.value.__notes__)


def test_close_busy_before_consumption_retires_locally_without_blind_retry(native):
    sdk, station = native
    capture = CaptureSession(sdk, CaptureSource.fx3("FX3"))
    capture.open()
    capture.start()
    station.close_status = sdk.binding.IR_BUSY
    station.close_consumes_on_error = False
    with pytest.raises(sdk.binding.SdkCallError):
        capture.close()
    previous_calls = list(station.calls)
    capture.close()
    capture.request_stop()
    assert station.calls == previous_calls
    with pytest.raises(sdk.binding.SdkCallError) as error:
        CaptureSession(sdk, CaptureSource.fx3("new source")).open()
    assert error.value.status == sdk.binding.IR_BUSY


def test_close_is_attempted_even_when_stop_fails_and_both_statuses_survive(native):
    sdk, station = native
    capture = CaptureSession(sdk, CaptureSource.fx3("FX3"))
    capture.open()
    capture.start()
    station.stop_status = sdk.binding.IR_BUSY
    station.close_status = sdk.binding.IR_IO_ERROR
    with pytest.raises(ExceptionGroup) as error:
        capture.close()
    assert [failure.status for failure in error.value.exceptions] == [sdk.binding.IR_BUSY,
                                                                     sdk.binding.IR_IO_ERROR]
    assert station.calls[-2:] == [("stop",), ("close",)]
    previous_calls = list(station.calls)
    capture.close()
    assert station.calls == previous_calls


@pytest.mark.parametrize("count,timeout,discard", [(0, 1, 0), (1, -1, 0), (1, 1, -1)])
def test_bad_batch_arguments_fail_without_native_read(native, count, timeout, discard):
    sdk, station = native
    with CaptureSession(sdk, CaptureSource.fx3("FX3")) as capture:
        capture.start()
        with pytest.raises(ValueError):
            capture.read_batch(count, timeout_ms=timeout, discard_frames=discard)
    assert not any(call[0] in ("read", "flush") for call in station.calls)


@pytest.mark.parametrize("when", ["native_read", "validation"])
def test_cancel_before_commit_rejects_success_without_locking_native_read(native, monkeypatch, when):
    sdk, station = native
    with ThreadPoolExecutor(1) as pool:
        with CaptureSession(sdk, CaptureSource.fx3("FX3")) as capture:
            capture.start()
            if when == "native_read":
                original = station.IR_ReadFrames

                def read_then_cancel(*args):
                    status = original(*args)
                    # A held read lock would block request_stop and time out this rendezvous.
                    pool.submit(capture.request_stop).result(timeout=2)
                    return status

                monkeypatch.setattr(station, "IR_ReadFrames", read_then_cancel)
            else:
                original = capture._validate_stamps

                def validate_then_cancel(stamps):
                    original(stamps)
                    pool.submit(capture.request_stop).result(timeout=2)

                monkeypatch.setattr(capture, "_validate_stamps", validate_then_cancel)
            with pytest.raises(sdk.binding.SdkCallError) as error:
                capture.read_batch(2, discard_frames=3)
            assert error.value.status == sdk.binding.IR_CANCELLED
            assert error.value.diagnostics.stage == "commit"
            assert error.value.diagnostics.completed_frames == 2
            assert error.value.diagnostics.discarded_frames == 3
            assert [s.sequence for s in error.value.diagnostics.stamps] == [10, 11]
            assert capture._last_batch is None
            previous_calls = list(station.calls)
            with pytest.raises(sdk.binding.SdkCallError):
                capture.read_batch(2)
            assert station.calls == previous_calls  # cancellation stays latched until restart.
            if when == "native_read":
                monkeypatch.setattr(station, "IR_ReadFrames", original)
            else:
                monkeypatch.setattr(capture, "_validate_stamps", original)
            capture.stop()
            capture.start()
            assert len(capture.read_batch(2).stamps) == 2
            assert capture.last_diagnostics is None


def test_cancel_racing_native_failure_preserves_original_non_cancel_status(native, monkeypatch):
    sdk, station = native
    station.completed = 1
    station.read_status = sdk.binding.IR_FRAME_GAP
    original = station.IR_ReadFrames
    with ThreadPoolExecutor(1) as pool:
        with CaptureSession(sdk, CaptureSource.fx3("FX3")) as capture:
            capture.start()

            def failed_read_and_cancel(*args):
                status = original(*args)
                pool.submit(capture.request_stop).result(timeout=2)
                return status

            monkeypatch.setattr(station, "IR_ReadFrames", failed_read_and_cancel)
            with pytest.raises(sdk.binding.SdkCallError) as error:
                capture.read_batch(2)
            assert error.value.status == sdk.binding.IR_FRAME_GAP
            assert error.value.text == "native read failure"
            assert error.value.diagnostics.completed_frames == 1
            assert error.value.diagnostics.stage == "read"


@pytest.mark.parametrize("status_name", ["IR_TIMEOUT", "IR_CANCELLED", "IR_FRAME_GAP"])
def test_native_partial_error_retains_status_and_owned_diagnostic_prefix(native, status_name):
    sdk, station = native
    station.completed = 1
    station.read_status = getattr(sdk.binding, status_name)
    with CaptureSession(sdk, CaptureSource.fx3("FX3")) as capture:
        capture.start()
        with pytest.raises(sdk.binding.SdkCallError) as error:
            capture.read_batch(2, discard_frames=2)
        assert error.value.status == station.read_status
        assert error.value.function == "IR_ReadFrames" and error.value.text == "native read failure"
        diagnostic = error.value.diagnostics
        assert diagnostic is capture.last_diagnostics
        assert diagnostic.requested_frames == 2 and diagnostic.completed_frames == 1
        assert diagnostic.discarded_frames == 2
        assert [stamp.sequence for stamp in diagnostic.stamps] == [10]
        np.testing.assert_array_equal(diagnostic.pixels, np.arange(20, 26, dtype=np.uint16).reshape(1, 2, 3))
        assert diagnostic.pixels.flags.owndata and not diagnostic.pixels.flags.writeable
        station.read_status = 0
        assert capture.read_batch(1).pixels.shape == (1, 2, 3)
        assert capture.last_diagnostics is None
    np.testing.assert_array_equal(diagnostic.pixels, np.arange(20, 26, dtype=np.uint16).reshape(1, 2, 3))


def test_invalid_success_keeps_diagnostics_without_publishing_formal_batch(native):
    sdk, station = native
    station.completed = 1
    with CaptureSession(sdk, CaptureSource.fx3("FX3")) as capture:
        capture.start()
        with pytest.raises(CaptureIntegrityError) as error:
            capture.read_batch(2)
        assert error.value.diagnostics.completed_frames == 1
        assert capture._last_batch is None
