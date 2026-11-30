from dataclasses import replace

import pytest

from irworkbench.config import PowerChannel, PowerConfig
from irworkbench.power import PowerInterlock, PowerInterlockError


class Supplies:
    def __init__(self):
        self.outputs = {1: False, 2: False}
        self.current = {1: 0.0, 2: 0.0}
        self.writes = []
        self.lost_write = None
        self.unreadable = None
        self.on_readback = {}

    def read(self, device_id, channel):
        if channel == self.unreadable:
            raise TimeoutError("read timeout")
        return {"output_enabled": self.outputs[channel], "setpoint_v": 12.0, "current_limit_a": 2.0,
                "measured_v": 12.0 if self.outputs[channel] else 0.0, "measured_a": self.current[channel],
                **(self.on_readback.get(channel, {}) if self.outputs[channel] else {})}

    def set_power_output(self, device_id, channel, enabled):
        self.writes.append((channel, enabled))
        self.outputs[channel] = enabled
        if self.lost_write == (channel, enabled):
            raise TimeoutError("write reply lost")
        return self.read(device_id, channel)


@pytest.fixture
def rig():
    cooler = PowerChannel("power", 1, 12, 2, 0.15, 0.1, 1.9, 0.01)
    detector = PowerChannel("power", 2, 12, 2, 0.15, 0.1, 1.9, 0.01)
    config = PowerConfig(detector, cooler, 5000, 2000, 1000, 0.3, 2, 0.3, 2, 0.02)
    supplies = Supplies()
    clock = [0.0]
    return PowerInterlock(supplies, config, monotonic=lambda: clock[0]), supplies, clock


def sample(interlock, supplies, clock, channel, time, current):
    clock[0] = time
    supplies.current[channel] = current
    interlock.observe("power", channel, supplies.read("power", channel))


def start_and_stabilize(rig):
    interlock, supplies, clock = rig
    interlock.set_output("power", 1, True)
    for time, amps in ((1, 0.6), (2, 0.5), (3, 0.2), (4, 0.21)):
        sample(interlock, supplies, clock, 1, time, amps)


def test_detector_waits_for_cooler_and_two_stable_samples(rig):
    interlock, supplies, _ = rig
    with pytest.raises(PowerInterlockError):
        interlock.set_output("power", 2, True)
    assert supplies.writes == []
    start_and_stabilize(rig)
    interlock.set_output("power", 2, True)
    assert supplies.writes == [(1, True), (2, True)]


def test_stale_cooler_evidence_does_not_enable_detector(rig):
    interlock, supplies, clock = rig
    start_and_stabilize(rig)
    clock[0] += 3
    with pytest.raises(PowerInterlockError):
        interlock.set_output("power", 2, True)
    assert supplies.writes == [(1, True)]


def test_rapid_reads_cannot_accelerate_stability_window(rig):
    interlock, supplies, clock = rig
    interlock.set_output("power", 1, True)
    for time, amps in ((1, 0.5), (2, 0.5), (3, 0.2), (3.1, 0.2), (3.2, 0.2)):
        sample(interlock, supplies, clock, 1, time, amps)
    with pytest.raises(PowerInterlockError):
        interlock.set_output("power", 2, True)
    assert supplies.writes == [(1, True)]


def test_lost_detector_on_reply_does_not_permit_cooler_off(rig):
    interlock, supplies, clock = rig
    start_and_stabilize(rig)
    supplies.lost_write = (2, True)
    with pytest.raises(TimeoutError, match="reply lost"):
        interlock.set_output("power", 2, True)
    assert supplies.outputs == {1: True, 2: True}
    clock[0] = 10
    with pytest.raises(PowerInterlockError, match="OFF"):
        interlock.set_output("power", 1, False)
    assert (1, False) not in supplies.writes


def test_shutdown_requires_current_off_read_and_protection_delay(rig):
    interlock, supplies, clock = rig
    start_and_stabilize(rig)
    interlock.set_output("power", 2, True)
    interlock.set_output("power", 2, False)
    for time in (5, 6, 7, 8):
        sample(interlock, supplies, clock, 2, time, 0.0)
    supplies.current[2] = 0.2
    with pytest.raises(PowerInterlockError, match="OFF"):
        interlock.set_output("power", 1, False)
    for time in range(9, 14):
        sample(interlock, supplies, clock, 2, time, 0.0)
    with pytest.raises(PowerInterlockError, match="delay"):
        interlock.set_output("power", 1, False)
    clock[0] = 14
    supplies.unreadable = 2
    with pytest.raises(TimeoutError):
        interlock.set_output("power", 1, False)
    assert (1, False) not in supplies.writes
    supplies.unreadable = None
    for time in range(14, 20):
        sample(interlock, supplies, clock, 2, time, 0.0)
    supplies.current[1] = 0.0
    interlock.set_output("power", 1, False)
    assert supplies.writes[-2:] == [(2, False), (1, False)]


def test_lost_cooler_on_reply_never_arms_detector_gate(rig):
    interlock, supplies, clock = rig
    supplies.lost_write = (1, True)
    with pytest.raises(TimeoutError):
        interlock.set_output("power", 1, True)
    for time, amps in ((1, 0.6), (2, 0.5), (3, 0.2), (4, 0.21)):
        sample(interlock, supplies, clock, 1, time, amps)
    with pytest.raises(PowerInterlockError):
        interlock.set_output("power", 2, True)
    assert supplies.writes == [(1, True)]


@pytest.mark.parametrize("channel", [1, 2], ids=["cooler", "detector"])
@pytest.mark.parametrize("field,value", [("measured_a", 5.0), ("measured_v", 3.0), ("setpoint_v", 9.0)])
def test_on_readback_outside_limits_is_a_failure_without_a_second_write(rig, channel, field, value):
    interlock, supplies, _ = rig
    if channel == 2:
        start_and_stabilize(rig)
    supplies.on_readback[channel] = {field: value}

    with pytest.raises(PowerInterlockError, match="ON readback"):
        interlock.set_output("power", channel, True)

    assert supplies.outputs[channel] is True
    expected_writes = [(1, True)] if channel == 1 else [(1, True), (2, True)]
    assert supplies.writes == expected_writes


@pytest.fixture
def settling_interlock(rig, monkeypatch):
    original, supplies, clock = rig
    config = original._config
    config = replace(config, cooler=replace(config.cooler, output_settle_ms=1000),
                     detector=replace(config.detector, output_settle_ms=1000))

    def create(on_wait):
        def wait(seconds):
            clock[0] += seconds
            on_wait()

        monkeypatch.setattr("irworkbench.power.sleep", wait, raising=False)
        return PowerInterlock(supplies, config, monotonic=lambda: clock[0])

    return create


def test_cooler_on_waits_for_voltage_without_repeating_the_write(rig, settling_interlock):
    _, supplies, clock = rig
    supplies.on_readback[1] = {"measured_v": 0.0}
    interlock = settling_interlock(lambda: supplies.on_readback.pop(1))

    reading = interlock.set_output("power", 1, True)

    assert reading["measured_v"] == 12.0
    assert clock[0] > 0
    assert supplies.writes == [(1, True)]
    with pytest.raises(PowerInterlockError, match="stable current"):
        interlock.set_output("power", 2, True)


def test_unsettled_voltage_expires_with_one_write_and_detector_stays_disabled(rig, settling_interlock):
    _, supplies, clock = rig
    supplies.on_readback[1] = {"measured_v": 0.0}
    interlock = settling_interlock(lambda: None)

    with pytest.raises(PowerInterlockError, match="ON readback"):
        interlock.set_output("power", 1, True)

    assert clock[0] == pytest.approx(1.0)
    assert supplies.writes == [(1, True)]
    assert supplies.outputs == {1: True, 2: False}


@pytest.mark.parametrize("field,value", [("measured_a", 5.0), ("measured_v", 13.0), ("setpoint_v", 11.0)])
def test_dangerous_on_readback_rejects_without_using_settle_window(rig, settling_interlock, field, value):
    _, supplies, clock = rig
    supplies.on_readback[1] = {field: value}
    interlock = settling_interlock(lambda: pytest.fail("Unsafe ON feedback must not settle"))

    with pytest.raises(PowerInterlockError, match="ON readback"):
        interlock.set_output("power", 1, True)

    assert clock[0] == 0
    assert supplies.writes == [(1, True)]


def test_detector_off_waits_for_residual_before_starting_cooler_protection_delay(rig, settling_interlock):
    _, supplies, clock = rig
    supplies.outputs = {1: True, 2: True}
    supplies.current[2] = 0.2
    interlock = settling_interlock(lambda: supplies.current.__setitem__(2, 0.0))

    reading = interlock.set_output("power", 2, False)

    assert reading["measured_a"] == 0.0
    assert clock[0] > 0
    for moment in (1, 2, 3, 4, 5):
        sample(interlock, supplies, clock, 2, moment, 0.0)
    with pytest.raises(PowerInterlockError, match="delay"):
        interlock.set_output("power", 1, False)
    sample(interlock, supplies, clock, 2, 6, 0.0)
    interlock.set_output("power", 1, False)
    assert supplies.writes == [(2, False), (1, False)]


@pytest.mark.parametrize("channel,enabled", [(1, True), (2, False)], ids=["on", "off"])
def test_settle_read_returning_after_deadline_is_rejected(rig, settling_interlock, monkeypatch, channel, enabled):
    _, supplies, clock = rig
    if enabled:
        supplies.on_readback[channel] = {"measured_v": 0.0}
    else:
        supplies.outputs = {1: True, 2: True}
        supplies.current[channel] = 0.2
    read = supplies.read
    confirm = False

    def begin_confirmation():
        nonlocal confirm
        confirm = True

    def slow_read(device_id, port):
        if confirm:
            clock[0] += 2.0
            supplies.on_readback.pop(port, None)
            supplies.current[port] = 0.0
        return read(device_id, port)

    monkeypatch.setattr(supplies, "read", slow_read)
    interlock = settling_interlock(begin_confirmation)
    with pytest.raises(PowerInterlockError, match="confirmation window"):
        interlock.set_output("power", channel, enabled)

    assert supplies.writes == [(channel, enabled)]
    assert not interlock._cooler_armed
    if not enabled:
        assert interlock._detector_off_since is None
