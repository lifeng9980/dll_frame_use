"""L2 detector / FPA feature-descriptor driven wire encoder.

The TC002A register protocol used to be hard-coded in :mod:`bench` (``VOLTAGES`` +
``commands()``).  This module turns that protocol into data: every conversion, register code,
bit-field blob shape and timing frame width is read from the GenICam-lite feature descriptor in
``config/features/*.jsonc`` (see :func:`config_loader.load_feature_table`), so a second focal
plane array only needs a new descriptor instead of a new encoder.

Descriptor contract
-------------------
``features[]`` keeps its documented GenICam-lite meaning (Category / Type / Access / Visibility /
Unit / Min-Max-Inc / LockedWhileStreaming / Invalidates / ``binding``).  Two bindings drive the
encoder:

* ``binding.transport == "detector_cmd"`` with ``binding.setting`` names the register code used for
  a setting (``clock_mhz``, ``sample``, ``phase_ns``, ``integration_us``, ``empty_us``); the
  ``CommitConfigBits`` node contributes the configuration-blob command and byte length.
* ``binding.transport == "bitfield_blob"`` describes the ROIC shadow-configuration bit fields.

A descriptor additionally carries one ``detector_encoding`` object with the numeric/formula parts
that GenICam has no vocabulary for: DAC conversion per voltage group, phase code scaling, clock
divider base, timing frame widths and the response polarity (``response_slope_sign``).

Layering
--------
``detector_adapter`` only depends on L0 (``include/IR_*.h`` semantics via the descriptors) and on the
L1 configuration loader; it never touches hardware, Qt or the SDK.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import math
from pathlib import Path

USE_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_FEATURE_DIR = USE_ROOT / "config" / "features"
DEFAULT_FEATURE_NAME = "tc002a"

VOLTAGE_MIN_V = 0.0
VOLTAGE_MAX_V = 5.0
DAC_MAX_CODE = 65535
BIT_ORDER_LSB0 = "lsb0"
RESPONSE_SLOPE_SIGNS = (-1, 1)

# Settings a descriptor must be able to encode; ``commit_config`` is the configuration blob.
REQUIRED_SETTINGS = ("clock_mhz", "sample", "phase_ns", "integration_us", "empty_us")
REQUIRED_FRAME_SETTINGS = ("integration_us", "frame_hz", "empty_us")


class DetectorDescriptorError(ValueError):
    """Feature descriptor cannot drive the detector wire encoder."""


# --------------------------------------------------------------------------- helpers


def _as_code(value, label):
    """``0x65`` / ``"0x65"`` / ``101`` -> ``int``."""
    if isinstance(value, bool) or value is None:
        raise DetectorDescriptorError(f"{label} 必须为整数寄存器码，当前为 {value!r}")
    if isinstance(value, str):
        try:
            return int(value, 0)
        except ValueError as error:
            raise DetectorDescriptorError(f"{label} 必须为整数寄存器码，当前为 {value!r}") from error
    if isinstance(value, int):
        return value
    if isinstance(value, float) and math.isfinite(value) and value.is_integer():
        return int(value)
    raise DetectorDescriptorError(f"{label} 必须为整数寄存器码，当前为 {value!r}")


def _as_number(value, label, *, default=None, minimum=None, maximum=None):
    if value is None:
        if default is None:
            raise DetectorDescriptorError(f"{label} 缺失")
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
        raise DetectorDescriptorError(f"{label} 必须为有限数值，当前为 {value!r}")
    out = float(value)
    if minimum is not None and out < minimum:
        raise DetectorDescriptorError(f"{label} 不能小于 {minimum}，当前为 {out}")
    if maximum is not None and out > maximum:
        raise DetectorDescriptorError(f"{label} 不能大于 {maximum}，当前为 {out}")
    return out


def _as_int(value, label, *, default=None, minimum=None, maximum=None):
    number = _as_number(value, label, default=default, minimum=minimum, maximum=maximum)
    if not float(number).is_integer():
        raise DetectorDescriptorError(f"{label} 必须为整数，当前为 {number}")
    return int(number)


def _as_bytes(value, label):
    if value is None:
        return b""
    if isinstance(value, bytes):
        return value
    if isinstance(value, (bytearray, memoryview)):
        return bytes(value)
    if isinstance(value, str):
        text = value.strip().replace(" ", "").replace("_", "")
        if text[:2].lower() == "0x":
            text = text[2:]
        if len(text) % 2:
            raise DetectorDescriptorError(f"{label} 十六进制字节串长度必须为偶数，当前为 {value!r}")
        try:
            return bytes.fromhex(text)
        except ValueError as error:
            raise DetectorDescriptorError(f"{label} 必须为十六进制字节串，当前为 {value!r}") from error
    if isinstance(value, (list, tuple)):
        out = bytearray()
        for index, item in enumerate(value):
            out.append(_as_int(item, f"{label}[{index}]", minimum=0, maximum=255))
        return bytes(out)
    raise DetectorDescriptorError(f"{label} 必须为十六进制字节串，当前为 {value!r}")


def _config_number(value):
    """Kept name-compatible with :func:`bench.config_number` (``"0x20"`` -> ``32``)."""
    return int(value, 0) if isinstance(value, str) else value


def normalize_detector_name(name):
    return str(name).strip().lower().replace("-", "_").replace(" ", "_")


# --------------------------------------------------------------------------- specs


@dataclass(frozen=True)
class DacSpec:
    """Analog voltage -> 16-bit DAC code conversion: ``(value - offset) * gain / divisor``."""

    offset_v: float = 0.0
    gain: float = 1.0
    divisor: float = 1.0

    def convert(self, value):
        """Raw (unclamped, unrounded) conversion, byte-identical with the legacy ``VOLTAGES`` lambdas."""
        number = float(value)
        if self.offset_v:
            number = number - self.offset_v
        number = number * self.gain
        if self.divisor != 1.0:
            number = number / self.divisor
        return number

    def code(self, value):
        return min(DAC_MAX_CODE, max(0, math.floor(self.convert(value) + 0.5)))

    def to_dict(self):
        return {"offset_v": self.offset_v, "gain": self.gain, "divisor": self.divisor}


@dataclass(frozen=True)
class VoltageGroupSpec:
    group: str
    codes: tuple[int, ...]
    dac: DacSpec = field(default_factory=DacSpec)

    def encode(self, values):
        if len(values) != len(self.codes) or any(
            type(v) not in (int, float) or not math.isfinite(v) or not VOLTAGE_MIN_V <= v <= VOLTAGE_MAX_V
            for v in values
        ):
            raise ValueError(f"{self.group} 需要 {len(self.codes)} 路 0–5 V 有限电压")
        return [(code, self.dac.code(v).to_bytes(2, "little")) for code, v in zip(self.codes, values)]

    def to_dict(self):
        return {"group": self.group, "codes": [f"0x{code:02X}" for code in self.codes], "dac": self.dac.to_dict()}


@dataclass(frozen=True)
class ClockSpec:
    min_mhz: int = 2
    max_mhz: int = 320
    divider_base: int = 320
    bytes: int = 1

    def encode(self, frequency_mhz):
        if not self.min_mhz <= frequency_mhz <= self.max_mhz:
            raise ValueError(f"时钟频率须介于 {self.min_mhz}–{self.max_mhz} MHz")
        return (self.divider_base // frequency_mhz).to_bytes(self.bytes, "little")

    def to_dict(self):
        return {"min_mhz": self.min_mhz, "max_mhz": self.max_mhz,
                "divider_base": self.divider_base, "bytes": self.bytes}


@dataclass(frozen=True)
class SampleSpec:
    min_index: int = 0
    max_index: int = 255
    bytes: int = 1

    def encode(self, sample):
        if not self.min_index <= sample <= self.max_index:
            raise ValueError(f"采样点须介于 {self.min_index}–{self.max_index}")
        return int(sample).to_bytes(self.bytes, "little")

    def to_dict(self):
        return {"min_index": self.min_index, "max_index": self.max_index, "bytes": self.bytes}


@dataclass(frozen=True)
class PhaseSpec:
    ns_per_code: float = 35.84
    code_bytes: int = 2
    suffix: bytes = b"\x01"

    def encode(self, phase_ns):
        code = math.floor(float(phase_ns) * self.ns_per_code + 0.5)
        return code.to_bytes(self.code_bytes, "little") + self.suffix

    def to_dict(self):
        return {"ns_per_code": self.ns_per_code, "code_bytes": self.code_bytes,
                "suffix": f"0x{self.suffix.hex().upper()}" if self.suffix else ""}


@dataclass(frozen=True)
class TimingSpec:
    frame_period_us: int = 1_000_000
    max_frame_hz: int = 1_000_000
    max_integration_us: int = 1_000_000
    max_empty_us: int = 0xFFFFFF
    bytes: int = 3

    def encode(self, integration_us, frame_hz, empty_us):
        if (not 1 <= frame_hz <= self.max_frame_hz
                or not 1 <= integration_us <= min(self.max_integration_us, self.frame_period_us // frame_hz)
                or not 0 <= empty_us <= self.max_empty_us):
            raise ValueError("积分时间、帧频或空白时间超出 SDK 范围")
        width = int(self.bytes)
        return [(int(integration_us).to_bytes(width, "little")), (int(empty_us).to_bytes(width, "little"))]

    def to_dict(self):
        return {"frame_period_us": self.frame_period_us, "max_frame_hz": self.max_frame_hz,
                "max_integration_us": self.max_integration_us, "max_empty_us": self.max_empty_us,
                "bytes": self.bytes}


@dataclass(frozen=True)
class ConfigBlobSpec:
    command: int = 0x52
    byte_length: int = 32
    undefined_bit_value: int = 0
    bit_order: str = BIT_ORDER_LSB0

    def to_dict(self):
        return {"command": f"0x{self.command:02X}", "byte_length": self.byte_length,
                "undefined_bit_value": self.undefined_bit_value, "bit_order": self.bit_order}


@dataclass(frozen=True)
class DetectorEncoding:
    """Numeric/formula half of a focal plane array descriptor."""

    model: str = ""
    response_slope_sign: int = 1
    valid_bits: int | None = None
    clock: ClockSpec = field(default_factory=ClockSpec)
    sample: SampleSpec = field(default_factory=SampleSpec)
    phase: PhaseSpec = field(default_factory=PhaseSpec)
    timing: TimingSpec = field(default_factory=TimingSpec)
    config_blob: ConfigBlobSpec = field(default_factory=ConfigBlobSpec)
    voltage_groups: tuple[VoltageGroupSpec, ...] = ()

    def to_dict(self):
        return {
            "model": self.model,
            "response_slope_sign": self.response_slope_sign,
            "valid_bits": self.valid_bits,
            "clock": self.clock.to_dict(),
            "sample": self.sample.to_dict(),
            "phase": self.phase.to_dict(),
            "timing": self.timing.to_dict(),
            "config_blob": self.config_blob.to_dict(),
            "voltage_groups": [group.to_dict() for group in self.voltage_groups],
        }


def _parse_voltage_groups(raw):
    items = raw.get("voltage_groups")
    if not isinstance(items, list) or not items:
        raise DetectorDescriptorError("detector_encoding.voltage_groups 必须为非空列表")
    groups = []
    seen = set()
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            raise DetectorDescriptorError(f"detector_encoding.voltage_groups[{index}] 必须为对象")
        name = str(item.get("group") or "").strip()
        if not name:
            raise DetectorDescriptorError(f"detector_encoding.voltage_groups[{index}] 缺少 group")
        if name in seen:
            raise DetectorDescriptorError(f"detector_encoding.voltage_groups 重复分组 {name!r}")
        seen.add(name)
        codes = item.get("codes")
        if not isinstance(codes, (list, tuple)) or not codes:
            raise DetectorDescriptorError(f"电压分组 {name} 的 codes 必须为非空列表")
        parsed = tuple(_as_code(code, f"电压分组 {name}.codes[{pos}]") for pos, code in enumerate(codes))
        if any(not 0 <= code <= 0xFF for code in parsed):
            raise DetectorDescriptorError(f"电压分组 {name} 的寄存器码必须落在 0x00–0xFF")
        if len(set(parsed)) != len(parsed):
            raise DetectorDescriptorError(f"电压分组 {name} 的寄存器码重复")
        dac_raw = item.get("dac") or {}
        if not isinstance(dac_raw, dict):
            raise DetectorDescriptorError(f"电压分组 {name} 的 dac 必须为对象")
        dac = DacSpec(
            offset_v=_as_number(dac_raw.get("offset_v"), f"电压分组 {name}.dac.offset_v", default=0.0),
            gain=_as_number(dac_raw.get("gain"), f"电压分组 {name}.dac.gain", default=1.0, minimum=0.0),
            divisor=_as_number(dac_raw.get("divisor"), f"电压分组 {name}.dac.divisor", default=1.0),
        )
        if dac.divisor == 0.0:
            raise DetectorDescriptorError(f"电压分组 {name}.dac.divisor 不能为 0")
        groups.append(VoltageGroupSpec(group=name, codes=parsed, dac=dac))
    return tuple(groups)


def parse_detector_encoding(raw, *, default_model=""):
    """Validate the ``detector_encoding`` object of a feature descriptor."""
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise DetectorDescriptorError("detector_encoding 必须为对象")
    allowed = {"model", "response_slope_sign", "valid_bits", "clock", "sample", "phase", "timing",
               "config_blob", "voltage_groups"}
    unknown = sorted(set(raw) - allowed)
    if unknown:
        raise DetectorDescriptorError(f"detector_encoding 存在未知字段: {', '.join(unknown)}")
    slope = _as_int(raw.get("response_slope_sign"), "detector_encoding.response_slope_sign", default=1)
    if slope not in RESPONSE_SLOPE_SIGNS:
        raise DetectorDescriptorError("detector_encoding.response_slope_sign 只能为 +1 或 -1")
    clock_raw = raw.get("clock") or {}
    sample_raw = raw.get("sample") or {}
    phase_raw = raw.get("phase") or {}
    timing_raw = raw.get("timing") or {}
    blob_raw = raw.get("config_blob") or {}
    for name, value in (("clock", clock_raw), ("sample", sample_raw), ("phase", phase_raw),
                        ("timing", timing_raw), ("config_blob", blob_raw)):
        if not isinstance(value, dict):
            raise DetectorDescriptorError(f"detector_encoding.{name} 必须为对象")
    clock = ClockSpec(
        min_mhz=_as_int(clock_raw.get("min_mhz"), "clock.min_mhz", default=2, minimum=1),
        max_mhz=_as_int(clock_raw.get("max_mhz"), "clock.max_mhz", default=320, minimum=1),
        divider_base=_as_int(clock_raw.get("divider_base"), "clock.divider_base", default=320, minimum=1),
        bytes=_as_int(clock_raw.get("bytes"), "clock.bytes", default=1, minimum=1, maximum=4),
    )
    if clock.min_mhz > clock.max_mhz:
        raise DetectorDescriptorError("clock.min_mhz 不能大于 clock.max_mhz")
    sample = SampleSpec(
        min_index=_as_int(sample_raw.get("min_index"), "sample.min_index", default=0, minimum=0),
        max_index=_as_int(sample_raw.get("max_index"), "sample.max_index", default=255, minimum=0),
        bytes=_as_int(sample_raw.get("bytes"), "sample.bytes", default=1, minimum=1, maximum=4),
    )
    if sample.min_index > sample.max_index:
        raise DetectorDescriptorError("sample.min_index 不能大于 sample.max_index")
    phase = PhaseSpec(
        ns_per_code=_as_number(phase_raw.get("ns_per_code"), "phase.ns_per_code", default=35.84, minimum=0.0),
        code_bytes=_as_int(phase_raw.get("code_bytes"), "phase.code_bytes", default=2, minimum=1, maximum=4),
        suffix=_as_bytes(phase_raw.get("suffix", "0x01"), "phase.suffix"),
    )
    if phase.ns_per_code <= 0:
        raise DetectorDescriptorError("phase.ns_per_code 必须为正数")
    timing = TimingSpec(
        frame_period_us=_as_int(timing_raw.get("frame_period_us"), "timing.frame_period_us",
                                default=1_000_000, minimum=1),
        max_frame_hz=_as_int(timing_raw.get("max_frame_hz"), "timing.max_frame_hz", default=1_000_000, minimum=1),
        max_integration_us=_as_int(timing_raw.get("max_integration_us"), "timing.max_integration_us",
                                   default=1_000_000, minimum=1),
        max_empty_us=_as_int(timing_raw.get("max_empty_us"), "timing.max_empty_us", default=0xFFFFFF, minimum=0),
        bytes=_as_int(timing_raw.get("bytes"), "timing.bytes", default=3, minimum=1, maximum=4),
    )
    if timing.max_empty_us >= 1 << (8 * timing.bytes):
        raise DetectorDescriptorError("timing.max_empty_us 超出 timing.bytes 表示范围")
    bit_order = str(blob_raw.get("bit_order") or BIT_ORDER_LSB0).strip().lower()
    if bit_order != BIT_ORDER_LSB0:
        raise DetectorDescriptorError(f"config_blob.bit_order 仅支持 {BIT_ORDER_LSB0}，当前为 {bit_order!r}")
    undefined = _as_int(blob_raw.get("undefined_bit_value"), "config_blob.undefined_bit_value", default=0,
                        minimum=0, maximum=1)
    config_blob = ConfigBlobSpec(
        command=_as_code(blob_raw["command"], "config_blob.command") if blob_raw.get("command") is not None else 0x52,
        byte_length=_as_int(blob_raw.get("byte_length"), "config_blob.byte_length", default=32, minimum=1, maximum=255),
        undefined_bit_value=undefined,
        bit_order=bit_order,
    )
    valid_bits = raw.get("valid_bits")
    valid_bits = None if valid_bits is None else _as_int(valid_bits, "detector_encoding.valid_bits", minimum=1, maximum=64)
    return DetectorEncoding(
        model=str(raw.get("model") or default_model or ""),
        response_slope_sign=slope,
        valid_bits=valid_bits,
        clock=clock,
        sample=sample,
        phase=phase,
        timing=timing,
        config_blob=config_blob,
        voltage_groups=_parse_voltage_groups(raw),
    )


# --------------------------------------------------------------------------- feature bindings


def command_codes(table):
    """Register codes per setting, taken from ``detector_cmd`` feature bindings."""
    codes = {}
    config = {}
    for spec in table.features:
        binding = spec.binding or {}
        if binding.get("transport") != "detector_cmd":
            continue
        if binding.get("cmd") is None:
            continue
        code = _as_code(binding["cmd"], f"feature {spec.name}.binding.cmd")
        setting = binding.get("setting")
        if setting:
            codes.setdefault(str(setting), code)
        if spec.type == "command" or binding.get("byte_length") is not None:
            config["command"] = code
            if binding.get("byte_length") is not None:
                config["byte_length"] = _as_int(binding["byte_length"], f"feature {spec.name}.binding.byte_length",
                                                minimum=1, maximum=255)
    return codes, config


@dataclass(frozen=True)
class DetectorAdapter:
    """Feature-descriptor driven detector wire encoder (no hardware, no SDK, no Qt)."""

    model: str
    source: str
    encoding: DetectorEncoding
    codes: dict
    byte_length: int
    features: tuple = ()

    # ---- construction
    @classmethod
    def from_feature_table(cls, table, *, source=None):
        codes, config = command_codes(table)
        missing = [key for key in REQUIRED_SETTINGS if key not in codes]
        if "command" not in config:
            missing.append("commit_config")
        if missing:
            raise DetectorDescriptorError(
                f"feature 描述符 {getattr(table, 'model', '')!r} 缺少寄存器绑定: {', '.join(missing)}"
            )
        encoding = parse_detector_encoding(getattr(table, "detector_encoding", None),
                                           default_model=str(getattr(table, "model", "") or ""))
        declared = getattr(table, "detector_encoding", None) or {}
        if declared.get("response_slope_sign") is None:
            raise DetectorDescriptorError(
                "feature 描述符缺少 detector_encoding.response_slope_sign（+1 递增 / -1 递减）"
            )
        blob = encoding.config_blob
        if blob.command != config["command"]:
            raise DetectorDescriptorError(
                f"config_blob.command 0x{blob.command:02X} 与 feature 绑定的 commit 命令 "
                f"0x{config['command']:02X} 不一致"
            )
        byte_length = int(config.get("byte_length") or blob.byte_length)
        if byte_length != blob.byte_length:
            raise DetectorDescriptorError(
                f"config_blob.byte_length {blob.byte_length} 与 feature 绑定的 {byte_length} 不一致"
            )
        return cls(
            model=encoding.model or str(getattr(table, "model", "") or ""),
            source=str(source or getattr(table, "model", "") or ""),
            encoding=encoding,
            codes=dict(codes),
            byte_length=byte_length,
            features=tuple(table.features),
        )

    @classmethod
    def from_feature_path(cls, path):
        from config_loader import load_feature_table  # lazy: bench <-> config_loader 循环隔离

        path = Path(path)
        table = load_feature_table(path)
        return cls.from_feature_table(table, source=str(path))

    # ---- introspection
    @property
    def response_slope_sign(self):
        return int(self.encoding.response_slope_sign)

    slope_sign = response_slope_sign

    @property
    def valid_bits(self):
        return self.encoding.valid_bits

    @property
    def voltage_groups(self):
        return self.encoding.voltage_groups

    def code(self, setting):
        try:
            return int(self.codes[str(setting)])
        except KeyError as error:
            raise DetectorDescriptorError(f"feature 描述符未绑定 {setting} 寄存器码") from error

    def voltage_table(self):
        """Legacy ``bench.VOLTAGES`` view: ``(group, codes, convert)`` triples."""
        return tuple((group.group, group.codes, group.dac.convert) for group in self.voltage_groups)

    def describe(self):
        return {
            "model": self.model,
            "source": self.source,
            "response_slope_sign": self.response_slope_sign,
            "valid_bits": self.valid_bits,
            "codes": {key: f"0x{value:02X}" for key, value in sorted(self.codes.items())},
            "byte_length": self.byte_length,
            "encoding": self.encoding.to_dict(),
        }

    # ---- wire encoding (byte-identical with the historical bench.commands)
    def commands(self, step, settings, profile):
        if step == "voltage":
            result = []
            groups = profile["voltage_config"]
            for group in self.voltage_groups:
                if group.group not in groups:
                    raise ValueError(f"探测器配置缺少 {group.group} 电压分组")
                result.extend(group.encode(groups[group.group]))
            return result
        if step == "config":
            return self._config(profile)
        if step == "clock":
            frequency = settings["clock_mhz"]
            return [(self.code("clock_mhz"), self.encoding.clock.encode(frequency))]
        if step == "sample":
            return [(self.code("sample"), self.encoding.sample.encode(settings["sample"]))]
        if step == "phase":
            return [(self.code("phase_ns"), self.encoding.phase.encode(settings["phase_ns"]))]
        if step == "timing":
            integration, hz, empty = (settings[key] for key in REQUIRED_FRAME_SETTINGS)
            payloads = self.encoding.timing.encode(integration, hz, empty)
            return [(self.code("integration_us"), payloads[0]), (self.code("empty_us"), payloads[1])]
        raise ValueError(f"未知操作 {step}")

    def _config(self, profile):
        spec = profile["config_data"]
        size = _config_number(spec["byte_length"])
        fill = spec.get("undefined_bit_value", self.encoding.config_blob.undefined_bit_value)
        if _config_number(spec["command"]) != self.encoding.config_blob.command or not 1 <= size <= 255 or fill not in (0, 1):
            raise ValueError("配置位命令、字节长度或填充值无效")
        payload = bytearray([255 * fill] * size)
        used = set()
        for field_spec in spec["fields"]:
            start, length, value = field_spec["start_bit"], field_spec["bit_length"], field_spec["value"]
            positions = range(start, start + length)
            if (start < 0 or length < 1 or start + length > size * 8 or
                    len(value) != length or set(value) - {"0", "1"} or used.intersection(positions)):
                raise ValueError(f"配置位字段无效或重叠：{field_spec['id']}")
            used.update(positions)
            for bit, digit in zip(positions, value):
                mask = 1 << (bit % 8)
                payload[bit // 8] = (payload[bit // 8] & ~mask) | (int(digit) * mask)
        return [(self.encoding.config_blob.command, bytes(payload))]


# --------------------------------------------------------------------------- registry


_ADAPTER_CACHE = {}


def feature_path_for(name, directory=None):
    """Resolve ``tc002a`` / ``s07_h1a`` / an explicit path to a feature descriptor file."""
    candidate = Path(name)
    if candidate.is_file():
        return candidate
    directory = Path(directory or DEFAULT_FEATURE_DIR)
    key = normalize_detector_name(Path(str(name)).stem)
    for path in sorted(directory.glob("*.jsonc")):
        if normalize_detector_name(path.stem) == key:
            return path
    available = ", ".join(sorted(path.stem for path in directory.glob("*.jsonc"))) or "（空）"
    raise FileNotFoundError(f"未找到探测器特性描述符 {name!r}（{directory} 可用: {available}）")


def load_adapter(target=None, *, directory=None, cache=True):
    """Load (and memoise) a :class:`DetectorAdapter` from a name or a descriptor path."""
    path = Path(target) if target is not None else feature_path_for(DEFAULT_FEATURE_NAME, directory)
    if target is not None and not path.is_file():
        path = feature_path_for(target, directory)
    path = path.resolve()
    if cache and path in _ADAPTER_CACHE:
        return _ADAPTER_CACHE[path]
    adapter = DetectorAdapter.from_feature_path(path)
    if cache:
        _ADAPTER_CACHE[path] = adapter
    return adapter


def default_adapter():
    return load_adapter()


def commands(step, settings, profile, *, adapter=None):
    """Compatibility entry point for :func:`bench.commands`."""
    return (adapter or default_adapter()).commands(step, settings, profile)


def voltage_table(adapter=None):
    """Compatibility entry point for ``bench.VOLTAGES``."""
    return (adapter or default_adapter()).voltage_table()


def slope_sign_for(target=None):
    """``response_slope_sign`` of a descriptor name/path or of an already built adapter."""
    if isinstance(target, DetectorAdapter):
        return target.response_slope_sign
    return load_adapter(target).response_slope_sign
