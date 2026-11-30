from pathlib import Path
import csv
import json
import os

import numpy as np
import pytest

from irworkbench.capture import CapturedBatch, CaptureSession, CaptureSource, FrameStamp
from irworkbench.sdk import DEFAULT_SDK_PREFIX, load_installed_sdk
from irworkbench.storage import RunArchive, load_dataset


@pytest.fixture
def sdk():
    requested = os.environ.get("IRWORKBENCH_TEST_SDK")
    if not requested and not DEFAULT_SDK_PREFIX.is_dir():
        pytest.skip("frozen SDK not installed")
    return load_installed_sdk(requested or DEFAULT_SDK_PREFIX)


@pytest.mark.parametrize(("stem", "dtype", "bits", "time_column", "origin"), [
    ("frames", np.uint16, 16, "source_timestamp_ns", "IR_TIME_SOURCE"),
    ("point_002", np.uint32, 26, "received_monotonic_ns", "IR_TIME_HOST"),
])
def test_archive_records_replayable_raw_and_terminal_state(tmp_path, sdk, stem, dtype, bits, time_column, origin):
    ir = sdk.binding
    start = 50000 if dtype == np.uint16 else 2**24
    frames = (start + np.arange(12, dtype=dtype)).reshape(2, 2, 3)
    fields = ir.IR_HAS_SEQUENCE | ir.IR_HAS_LOSS | ir.IR_PIXELS_INVERTED
    fields |= ir.IR_SEQUENCE_IS_CALLBACK if origin == "IR_TIME_HOST" else ir.IR_HAS_DRIVER_SEQUENCE
    stamps = tuple(
        FrameStamp(index + 4, index + 90 if fields & ir.IR_HAS_DRIVER_SEQUENCE else 0,
                   100 + index, 0, fields, getattr(ir, origin), 0)
        for index in range(2)
    )
    run = RunArchive(tmp_path, "acquisition", {
        "source": "raw_replay", "measurement_class": "offline", "dut_id": "example",
        "sdk_build_id": sdk.build_id, "integration_us": 1000, "frame_hz": 50,
        "discard": 12, "thermal_conditions": {"source": "unmeasured", "actual_c": None},
    })

    run.add_batch(CapturedBatch(frames, stamps, bits), sdk=sdk, stem=stem)
    run.finish("completed")

    directory = run.directory if stem == "frames" else run.directory / stem
    with CaptureSession(sdk, CaptureSource.raw_replay(directory)) as capture:
        capture.start()
        replay = capture.read_batch(2)
    assert replay.valid_bits == bits
    assert replay.pixels.dtype == frames.dtype
    assert replay.stamps == stamps
    np.testing.assert_array_equal(replay.pixels, frames)

    record = json.loads((run.directory / "record.json").read_text(encoding="utf-8"))
    assert record["status"] == "completed"
    assert record["sdk_build_id"] == sdk.build_id
    assert record["thermal_conditions"]["actual_c"] is None
    data_type = "u16" if dtype == np.uint16 else "u32"
    assert record["batches"][0] == {
        "observed_frame_hz": 1e9, "observed_time_origin": getattr(ir, origin),
        "frames": 2, "width": 3, "height": 2, "data_type": data_type, "valid_bits": bits,
        "raw": (directory / "frames.raw").relative_to(run.directory).as_posix(),
        "stamps": (directory / "frames.csv").relative_to(run.directory).as_posix(),
        "lost_frames_reported": 0,
        "sdk_replay_timestamp_rounding_possible": False,
    }
    np.testing.assert_array_equal(
        load_dataset(directory / "frames.raw", width=3, height=2, data_type=data_type), frames,
    )
    with (directory / "frames.csv").open(newline="", encoding="utf-8") as stream:
        rows = list(csv.DictReader(stream))
    assert [int(row["application_sequence"]) for row in rows] == [4, 5]
    assert [int(row[time_column]) for row in rows] == [100, 101]


@pytest.mark.parametrize("origin", ["IR_TIME_RECORDED_MONOTONIC", "IR_TIME_RECORDED_RELATIVE"])
def test_recorded_millisecond_clock_keeps_exact_archive_timestamp_and_flags_replay_rounding(tmp_path, sdk, origin):
    ir = sdk.binding
    time_origin = getattr(ir, origin)
    timestamps = [2**53 + 1, 2**53 + 1_000_001]
    stamps = tuple(FrameStamp(index, 0, timestamp, 0, ir.IR_HAS_SEQUENCE, time_origin, 0)
                   for index, timestamp in enumerate(timestamps))
    frames = np.arange(12, dtype=np.uint16).reshape(2, 2, 3)
    run = RunArchive(tmp_path, "acquisition", {})
    run.add_batch(CapturedBatch(frames, stamps, 16), sdk=sdk)
    run.finish("completed")

    file = run.directory / "frames.csv"
    with file.open(newline="", encoding="utf-8") as stream:
        assert [int(row["timestamp_ns"]) for row in csv.DictReader(stream)] == timestamps
    with CaptureSession(sdk, CaptureSource.raw_replay(run.directory)) as capture:
        capture.start()
        replay = capture.read_batch(2)
    np.testing.assert_array_equal(replay.pixels, frames)
    assert [stamp.time_origin for stamp in replay.stamps] == [time_origin, time_origin]
    assert all(abs(stamp.timestamp_ns - expected) <= 2 for stamp, expected in zip(replay.stamps, timestamps))
    record = json.loads((run.directory / "record.json").read_text(encoding="utf-8"))
    assert record["batches"][0]["sdk_replay_timestamp_rounding_possible"] is True


def test_distinct_runs_preserve_cancelled_diagnostics(tmp_path):
    first = RunArchive(tmp_path, "tint_scan", {"source": "fx3", "dut_id": "dut-1"})
    second = RunArchive(tmp_path, "tint_scan", {"source": "fx3", "dut_id": "dut-1"})

    first.append_curve({"tint_us": 1000, "mean_dn": 120.5})
    first.finish("cancelled", diagnostic="Stopped from workbench")

    assert first.directory != second.directory
    record = json.loads((first.directory / "record.json").read_text(encoding="utf-8"))
    assert record["status"] == "cancelled"
    assert record["diagnostic"] == "Stopped from workbench"
    assert (first.directory / "curves.csv").is_file()
    with pytest.raises(RuntimeError, match="closed"):
        first.finish("completed")


@pytest.mark.parametrize('origin', ['IR_TIME_SOURCE','IR_TIME_HOST','IR_TIME_RECORDED_MONOTONIC','IR_TIME_RECORDED_RELATIVE'])
def test_archive_observed_rate_uses_stamp_time_not_requested_settings(tmp_path,sdk,origin):
    ir=sdk.binding
    stamps=tuple(FrameStamp(i+10,0,1000000000+i*20000000,0,ir.IR_HAS_SEQUENCE,getattr(ir,origin),0)
                 for i in range(3))
    batch=CapturedBatch(np.ones((3,2,3),dtype=np.uint16),stamps,14)
    run=RunArchive(tmp_path,'acquisition',{'frame_hz':73.,'empty_us':12.})
    run.add_batch(batch,sdk=sdk)
    run.finish('completed')
    record=json.loads((run.directory/'record.json').read_text(encoding='utf-8'))
    assert record['frame_hz']==73. and record['empty_us']==12.
    assert record['batches'][0]['observed_frame_hz']==pytest.approx(50.)
    assert record['batches'][0]['observed_time_origin']==getattr(ir,origin)


@pytest.mark.parametrize('case',['single','unknown','mixed','equal','regressing','incomparable'])
def test_archive_observed_rate_is_null_without_comparable_advancing_time(tmp_path,sdk,case):
    ir=sdk.binding
    stamps=[FrameStamp(1,0,100,0,ir.IR_HAS_SEQUENCE,ir.IR_TIME_SOURCE,0),
            FrameStamp(2,0,200,0,ir.IR_HAS_SEQUENCE,ir.IR_TIME_SOURCE,0)]
    from dataclasses import replace
    if case=='single':
        stamps=stamps[:1]
    elif case=='unknown':
        stamps=[replace(s,time_origin=ir.IR_TIME_UNKNOWN) for s in stamps]
    elif case=='mixed':
        stamps[1]=replace(stamps[1],time_origin=ir.IR_TIME_HOST)
    elif case=='equal':
        stamps[1]=replace(stamps[1],timestamp_ns=100)
    elif case=='regressing':
        stamps[1]=replace(stamps[1],timestamp_ns=50)
    else:
        stamps[1]=replace(stamps[1],fields=ir.IR_HAS_DRIVER_SEQUENCE,driver_sequence=2)
    batch=CapturedBatch(np.ones((len(stamps),2,3),dtype=np.uint16),tuple(stamps),14)
    run=RunArchive(tmp_path,'acquisition',{})
    run.add_batch(batch,sdk=sdk)
    run.finish('completed')
    record=json.loads((run.directory/'record.json').read_text(encoding='utf-8'))
    assert record['batches'][0]['observed_frame_hz'] is None
    assert record['batches'][0]['observed_time_origin'] is None


def archive_batch(sdk):
    fields = sdk.binding.IR_HAS_SEQUENCE
    stamps = tuple(FrameStamp(i + 1, 0, i + 100, 0, fields, sdk.binding.IR_TIME_SOURCE, 0)
                   for i in range(2))
    return CapturedBatch(np.arange(12, dtype=np.uint16).reshape(2, 2, 3), stamps, 14)


@pytest.mark.parametrize('stem', ['frames', 'point_001'])
@pytest.mark.parametrize('save_pixels', [True, False])
def test_add_batch_persists_registration_before_terminal_write(tmp_path, sdk, monkeypatch, stem, save_pixels):
    run = RunArchive(tmp_path, 'acquisition', {})
    run.add_batch(archive_batch(sdk), sdk=sdk, stem=stem, save_pixels=save_pixels)
    original = (run.directory / 'record.json').read_bytes()
    record = json.loads(original)
    assert record['status'] == 'running'
    assert len(record['batches']) == 1
    assert (record['batches'][0]['raw'] is not None) == save_pixels
    def fail(record):
        raise OSError('terminal record write failed')
    monkeypatch.setattr(run, '_save_record', fail)
    with pytest.raises(OSError, match='terminal record'):
        run.finish('completed')
    assert (run.directory / 'record.json').read_bytes() == original
    assert run._record['status'] == 'running'
    assert (run.directory / record['batches'][0]['stamps']).is_file()


@pytest.mark.parametrize('stem', ['frames', 'point_002'])
@pytest.mark.parametrize('stage', ['csv', 'record_write', 'record_publish'])
def test_batch_failure_rolls_back_only_new_files_and_keeps_prior_registration(tmp_path, sdk, monkeypatch, stem, stage):
    import irworkbench.storage as storage
    run = RunArchive(tmp_path, 'acquisition', {})
    run.add_batch(archive_batch(sdk), sdk=sdk, stem='prior')
    original = (run.directory / 'record.json').read_bytes()
    prior = {p.relative_to(run.directory).as_posix(): p.read_bytes()
             for p in (run.directory / 'prior').iterdir()}
    expected = OSError(f'injected {stage}')
    if stage == 'csv':
        def fail_csv(stream, *args):
            stream.write('partial csv')
            raise expected
        monkeypatch.setattr(storage, '_write_frame_index', fail_csv)
    elif stage == 'record_write':
        write_text = Path.write_text
        def fail_write(path, data, *args, **kwargs):
            if path.name == '.record.json.tmp':
                write_text(path, 'partial record', encoding='utf-8')
                raise expected
            return write_text(path, data, *args, **kwargs)
        monkeypatch.setattr(Path, 'write_text', fail_write)
    else:
        replace = Path.replace
        def fail_replace(path, destination):
            if path.name == '.record.json.tmp':
                raise expected
            return replace(path, destination)
        monkeypatch.setattr(Path, 'replace', fail_replace)
    with pytest.raises(OSError) as caught:
        run.add_batch(archive_batch(sdk), sdk=sdk, stem=stem)
    assert caught.value is expected
    assert (run.directory / 'record.json').read_bytes() == original
    assert len(run._record['batches']) == 1
    assert not (run.directory / '.record.json.tmp').exists()
    target = run.directory if stem == 'frames' else run.directory / stem
    assert not (target / 'frames.raw').exists()
    assert not (target / 'frames.csv').exists()
    if stem != 'frames':
        assert not target.exists()
    assert {p.relative_to(run.directory).as_posix(): p.read_bytes()
            for p in (run.directory / 'prior').iterdir()} == prior


def test_raw_write_failure_removes_partial_file_and_keeps_record(tmp_path, sdk):
    run = RunArchive(tmp_path, 'acquisition', {})
    original = (run.directory / 'record.json').read_bytes()
    class BrokenPixels(np.ndarray):
        def astype(self, *args, **kwargs):
            return self
        def tofile(self, stream):
            stream.write(b'partial pixels')
            raise OSError('raw write failed')
    batch = archive_batch(sdk)
    broken = CapturedBatch(batch.pixels.view(BrokenPixels), batch.stamps, batch.valid_bits)
    with pytest.raises(OSError, match='raw write failed'):
        run.add_batch(broken, sdk=sdk)
    assert (run.directory / 'record.json').read_bytes() == original
    assert not (run.directory / 'frames.raw').exists()
    assert not (run.directory / 'frames.csv').exists()
    assert run._record['batches'] == []


def test_existing_batch_collision_never_removes_or_replaces_committed_files(tmp_path, sdk):
    run = RunArchive(tmp_path, 'acquisition', {})
    batch = archive_batch(sdk)
    run.add_batch(batch, sdk=sdk)
    original = {p.name: p.read_bytes() for p in run.directory.iterdir()}
    with pytest.raises(FileExistsError):
        run.add_batch(batch, sdk=sdk)
    assert {p.name: p.read_bytes() for p in run.directory.iterdir()} == original
    assert len(run._record['batches']) == 1


def test_runs_reject_absolute_or_parent_experiment_names(tmp_path):
    with pytest.raises(ValueError, match="experiment"):
        RunArchive(tmp_path, str(Path("..", "outside")), {})
