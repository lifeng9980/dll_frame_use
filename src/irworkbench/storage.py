"""Read source data without conversion and archive individual experiments."""

import csv
from contextlib import ExitStack, contextmanager, nullcontext
from datetime import datetime, timezone
from decimal import Decimal
import json
from pathlib import Path
import re
import tempfile
from typing import TYPE_CHECKING, BinaryIO
from zipfile import ZipFile, ZipInfo

import numpy as np
from numpy.lib import format as npy_format
from numpy.typing import NDArray
from tifffile import TiffFile

if TYPE_CHECKING:
    from .capture import CapturedBatch
    from .sdk import InstalledSdk


_RAW_TYPES = {"u16": np.dtype("<u2"), "u32": np.dtype("<u4")}


def _image_shape(shape: tuple[int, ...], dtype: np.dtype) -> bool:
    return len(shape) in (2, 3) and all(shape) and dtype.kind in "buif"


def _npy_is_image(stream: BinaryIO) -> bool:
    version = npy_format.read_magic(stream)
    if version == (1, 0):
        shape, _, dtype = npy_format.read_array_header_1_0(stream)
    elif version in ((2, 0), (3, 0)):
        # Version 3 adds UTF-8 field names. Images here use scalar dtypes.
        shape, _, dtype = npy_format.read_array_header_2_0(stream)
    else:
        return False
    return _image_shape(shape, dtype)


def _npz_members(archive: ZipFile) -> dict[str, ZipInfo]:
    members = {}
    for member in archive.infolist():
        if not member.filename.endswith(".npy"):
            continue
        key = member.filename[:-4]
        if key in members:
            raise ValueError(f"NPZ contains a duplicate image key: {key}")
        members[key] = member
    return members


def _npz_image_keys(archive: ZipFile, members: dict[str, ZipInfo]) -> tuple[str, ...]:
    keys = []
    for key, member in members.items():
        with archive.open(member) as stream:
            if _npy_is_image(stream):
                keys.append(key)
    return tuple(keys)


def dataset_keys(path: Path | str) -> tuple[str, ...]:
    """List numeric image members of an NPZ using their headers."""
    with ZipFile(path) as archive:
        return _npz_image_keys(archive, _npz_members(archive))


def _load_raw(path: Path, width: int | None, height: int | None, data_type: str) -> NDArray:
    if type(width) is not int or type(height) is not int or width <= 0 or height <= 0:
        raise ValueError("RAW requires a positive integer width and height")
    try:
        dtype = _RAW_TYPES[data_type]
    except KeyError as error:
        raise ValueError("RAW pixel type must be u16 or u32") from error

    frame_bytes = width * height * dtype.itemsize
    with path.open("rb") as stream:
        byte_count = stream.seek(0, 2)
        if byte_count == 0 or byte_count % frame_bytes:
            raise ValueError("RAW must contain a whole frame and no trailing bytes")
        stream.seek(0)
        data = np.fromfile(stream, dtype=dtype)
    if data.nbytes != byte_count:
        raise ValueError("RAW size changed while reading the file")
    return data.reshape(-1, height, width)


def _load_tiff(path: Path) -> NDArray:
    with TiffFile(path) as source:
        if not source.series:
            raise ValueError("TIFF contains no image series")
        series = source.series[0]
        if not series.axes.endswith("YX") or any(axis in series.axes for axis in "SC"):
            raise ValueError("TIFF must contain a grayscale image or frame stack")
        if not _image_shape(series.shape, series.dtype):
            raise ValueError("TIFF must contain a nonempty two-dimensional image or three-dimensional stack")
        return series.asarray()


def _load_npz(path: Path, key: str | None) -> NDArray:
    with ZipFile(path) as archive:
        members = _npz_members(archive)
        if key is None:
            keys = _npz_image_keys(archive, members)
            if not keys:
                raise ValueError("NPZ contains no numeric images")
            if len(keys) != 1:
                raise ValueError("Choose an NPZ image key")
            key = keys[0]
        if key not in members:
            raise ValueError(f"NPZ image key does not exist: {key}")
        # An NPZ logical key can also spell another member's ZIP filename.
        with archive.open(members[key]) as stream:
            data = npy_format.read_array(stream, allow_pickle=False)
    if not _image_shape(data.shape, data.dtype):
        raise ValueError(f"NPZ member is not a numeric image: {key}")
    return data


def load_dataset(
    path: Path | str,
    *,
    key: str | None = None,
    width: int | None = None,
    height: int | None = None,
    data_type: str = "u16",
) -> NDArray:
    """Open a grayscale image (Y, X) or a frame stack (N, Y, X)."""
    path = Path(path)
    suffix = path.suffix.lower()
    if suffix == ".raw":
        return _load_raw(path, width, height, data_type)
    if suffix in (".tif", ".tiff"):
        return _load_tiff(path)
    if suffix == ".npz":
        return _load_npz(path, key)
    raise ValueError(f"Unsupported data file: {path.name}")


def _write_frame_index(stream, batch: "CapturedBatch", sdk: "InstalledSdk") -> None:
    ir = sdk.binding
    _, height, width = batch.pixels.shape
    storage_bits = batch.pixels.dtype.itemsize * 8
    clocks = {
        ir.IR_TIME_SOURCE: "source_timestamp_ns",
        ir.IR_TIME_HOST: "received_monotonic_ns",
        ir.IR_TIME_RECORDED_MONOTONIC: "monotonic_ms",
        ir.IR_TIME_RECORDED_RELATIVE: "relative_time_ms",
    }
    columns = (
        "frame_index", "width", "height", "pixel_format", "storage_bits", "bit_depth",
        "application_sequence", "driver_frame_number", "lost_frames", "callback_sequence",
        "pixels_inverted", *clocks.values(), "timestamp_ns", "time_origin", "fields", "reserved",
    )
    writer = csv.DictWriter(stream, fieldnames=columns)
    writer.writeheader()
    for index, stamp in enumerate(batch.stamps):
        row = {
            "frame_index": index, "width": width, "height": height,
            "pixel_format": f"RAW{storage_bits}_LE", "storage_bits": storage_bits,
            "bit_depth": batch.valid_bits,
            "application_sequence": stamp.sequence if stamp.fields & ir.IR_HAS_SEQUENCE else "",
            "driver_frame_number": stamp.driver_sequence if stamp.fields & ir.IR_HAS_DRIVER_SEQUENCE else "",
            "lost_frames": stamp.lost_frames if stamp.fields & ir.IR_HAS_LOSS else "",
            "callback_sequence": int(bool(stamp.fields & ir.IR_SEQUENCE_IS_CALLBACK)),
            "pixels_inverted": int(bool(stamp.fields & ir.IR_PIXELS_INVERTED)),
            "timestamp_ns": stamp.timestamp_ns, "time_origin": stamp.time_origin,
            "fields": stamp.fields, "reserved": stamp.reserved,
        }
        clock = clocks.get(stamp.time_origin)
        if clock:
            row[clock] = (format(Decimal(stamp.timestamp_ns).scaleb(-6), "f")
                          if clock.endswith("_ms") else stamp.timestamp_ns)
        writer.writerow(row)


def _observed_frame_rate(stamps, ir):
    """Mean rate from one comparable SDK clock, independently of requested settings."""
    if len(stamps) < 2 or stamps[0].time_origin == ir.IR_TIME_UNKNOWN:
        return None, None
    origin = stamps[0].time_origin
    sequence_fields = ir.IR_HAS_SEQUENCE | ir.IR_HAS_DRIVER_SEQUENCE
    for previous, current in zip(stamps, stamps[1:]):
        if (current.time_origin != origin or current.timestamp_ns <= previous.timestamp_ns
                or not previous.fields & current.fields & sequence_fields):
            return None, None
    return 1e9 * (len(stamps) - 1) / (stamps[-1].timestamp_ns - stamps[0].timestamp_ns), origin


class RunArchive:
    """One single-writer experiment directory with an atomic terminal record."""

    def __init__(self, root: Path | str, experiment: str, metadata: dict):
        if not re.fullmatch(r"[a-z][a-z0-9_]*", experiment):
            raise ValueError("Invalid experiment name")
        started = datetime.now(timezone.utc)
        root = Path(root)
        root.mkdir(parents=True, exist_ok=True)
        prefix = f"{started:%Y%m%d_%H%M%S}_{experiment}_"
        self.directory = Path(tempfile.mkdtemp(prefix=prefix, dir=root))
        self._record = {
            **metadata, "experiment": experiment, "started_utc": started.isoformat(),
            "status": "running", "batches": [],
        }
        self._curve_fields: tuple[str, ...] = ()
        self._batch_rollback = None
        self._batch_staging = None
        self._batch_promotions = []
        self._save_record(self._record)

    def _check_open(self) -> None:
        if self._record["status"] != "running":
            raise RuntimeError("The experiment archive is closed")

    def _save_record(self, record: dict, *, publication=None) -> None:
        record_path = self.directory / "record.json"
        temporary = self.directory / ".record.json.tmp"
        try:
            temporary.write_text(json.dumps(record, ensure_ascii=False, allow_nan=False, indent=2) + "\n", encoding="utf-8")
            with nullcontext() if publication is None else publication():
                if record["status"] == "completed" and self._batch_staging is not None:
                    for staged, target in self._batch_promotions:
                        if not target.parent.exists():
                            target.parent.mkdir()
                            self._batch_rollback.callback(target.parent.rmdir)
                        self._batch_rollback.callback(target.unlink, missing_ok=True)
                        staged.replace(target)
                    for child in self._batch_staging.iterdir():
                        child.rmdir()
                    self._batch_staging.rmdir()
                temporary.replace(record_path)
        finally:
            temporary.unlink(missing_ok=True)

    @contextmanager
    def batch_transaction(self):
        """Keep owned-file rollback armed through the terminal publication boundary."""
        self._check_open()
        if self._batch_rollback is not None:
            raise RuntimeError("A batch transaction is already active")
        original = self._record
        with ExitStack() as rollback:
            self._batch_rollback = rollback
            self._batch_staging = Path(tempfile.mkdtemp(prefix=".batch-", dir=self.directory))
            rollback.callback(lambda path=self._batch_staging: path.exists() and path.rmdir())
            try:
                yield
            except BaseException:
                self._record = original
                raise
            else:
                rollback.pop_all()
            finally:
                self._batch_rollback = None
                self._batch_staging = None
                self._batch_promotions = []

    def add_batch(
        self, batch: "CapturedBatch", *, sdk: "InstalledSdk", stem: str = "frames", save_pixels: bool = True,
    ) -> None:
        """Save the tight little-endian stack and its native SDK replay index."""
        self._check_open()
        if not re.fullmatch(r"[a-z][a-z0-9_]*", stem):
            raise ValueError("Invalid batch file stem")
        pixels = batch.pixels
        if pixels.ndim != 3 or not pixels.size or pixels.shape[0] != len(batch.stamps):
            raise ValueError("Recording a batch requires one frame stamp per pixel frame")
        if pixels.dtype.kind != "u" or pixels.dtype.itemsize not in (2, 4):
            raise ValueError("Raw recordings require U16 or U32 detector pixels")
        if not 0 <= batch.valid_bits <= pixels.dtype.itemsize * 8:
            raise ValueError("Frame valid bits exceed the RAW pixel width")
        if self._record.get("sdk_build_id", sdk.build_id) != sdk.build_id:
            raise ValueError("Captured batch SDK Build ID differs from the archive")

        frames, height, width = pixels.shape
        data_type = "u16" if pixels.dtype.itemsize == 2 else "u32"
        # The SDK reads a fixed frames.csv beside each RAW file.
        public_directory = self.directory if stem == "frames" else self.directory / stem
        base = self.directory if self._batch_staging is None else self._batch_staging
        directory = base if stem == "frames" else base / stem
        raw_path = directory / "frames.raw"
        index_path = directory / "frames.csv"
        ir = sdk.binding
        observed_hz, observed_origin = _observed_frame_rate(batch.stamps, ir)
        entry = {
            "observed_frame_hz": observed_hz, "observed_time_origin": observed_origin,
            "frames": frames, "width": width, "height": height, "data_type": data_type,
            "valid_bits": batch.valid_bits,
            "raw": (public_directory / raw_path.name).relative_to(self.directory).as_posix() if save_pixels else None,
            "stamps": (public_directory / index_path.name).relative_to(self.directory).as_posix(),
            "lost_frames_reported": sum(stamp.lost_frames for stamp in batch.stamps
                                        if stamp.fields & ir.IR_HAS_LOSS),
            "sdk_replay_timestamp_rounding_possible": save_pixels and any(
                stamp.time_origin in (ir.IR_TIME_RECORDED_MONOTONIC, ir.IR_TIME_RECORDED_RELATIVE)
                for stamp in batch.stamps
            ),
        }
        record = {**self._record, "sdk_build_id": sdk.build_id,
                  "batches": [*self._record["batches"], entry]}
        with ExitStack() as cleanup:
            if directory != base:
                directory.mkdir()
                cleanup.callback(lambda path=directory: path.exists() and path.rmdir())
            if save_pixels:
                with raw_path.open("xb") as stream:
                    cleanup.callback(raw_path.unlink, missing_ok=True)
                    pixels.astype(_RAW_TYPES[data_type], copy=False).tofile(stream)
            with index_path.open("x", encoding="utf-8", newline="") as stream:
                cleanup.callback(index_path.unlink, missing_ok=True)
                _write_frame_index(stream, batch, sdk)
            if self._batch_staging is None:
                self._save_record(record)
            else:
                if save_pixels:
                    self._batch_promotions.append((raw_path, public_directory / raw_path.name))
                self._batch_promotions.append((index_path, public_directory / index_path.name))
            self._record = record
            if self._batch_rollback is not None:
                self._batch_rollback.callback(cleanup.pop_all().close)
            else:
                cleanup.pop_all()

    def append_curve(self, values: dict) -> None:
        self._check_open()
        fields = self._curve_fields or tuple(values)
        if not fields or set(fields) != values.keys():
            raise ValueError("Each curve row must use the same columns")
        with (self.directory / "curves.csv").open("a", encoding="utf-8", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=fields)
            if not self._curve_fields:
                writer.writeheader()
            writer.writerow(values)
        self._curve_fields = fields

    def finish(self, status: str, *, diagnostic: str | None = None, details: dict | None = None,
               publication=None) -> dict:
        self._check_open()
        if status not in ("completed", "failed", "cancelled"):
            raise ValueError("Invalid terminal experiment status")
        record = {
            **self._record, **(details or {}),
            "status": status, "finished_utc": datetime.now(timezone.utc).isoformat(),
        }
        if diagnostic is not None:
            record["diagnostic"] = diagnostic
        if publication is None:
            self._save_record(record)
        else:
            self._save_record(record, publication=publication)
        self._record = record
        return record
