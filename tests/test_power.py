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


def test_explicit_on_adopts_running_cooler_without_writing_or_inventing_history(rig):
    interlock, supplies, clock = rig
    supplies.outputs[1] = True
    supplies.current[1] = 0.5

    interlock.set_output("power", 1, True)

    assert supplies.writes == []
    with pytest.raises(PowerInterlockError):
        interlock.set_output("power", 2, True)
    for when, amps in ((1, .5), (2, .2), (3, .21)):
        sample(interlock, supplies, clock, 1, when, amps)
    interlock.set_output("power", 2, True)
    assert interlock.cooler_status["startup_samples"] == 2
    assert interlock.cooler_status["stable_samples"] == 2
    assert supplies.writes == [(2, True)]


def test_explicit_adoption_of_low_current_still_requires_real_startup_samples(rig):
    interlock, supplies, clock = rig
    supplies.outputs[1] = True
    supplies.current[1] = .2
    interlock.set_output("power", 1, True)
    for when in range(1, 8):
        sample(interlock, supplies, clock, 1, when, .2)
    with pytest.raises(PowerInterlockError):
        interlock.set_output("power", 2, True)
    assert interlock.cooler_status["startup_samples"] == 0
    assert interlock.cooler_status["stable_samples"] == 0
    assert supplies.writes == []


def test_repeated_on_keeps_existing_startup_and_stable_progress(rig):
    interlock, supplies, clock = rig
    interlock.set_output("power", 1, True)
    for when, amps in ((1, .5), (2, .5), (3, .2)):
        sample(interlock, supplies, clock, 1, when, amps)
    interlock.set_output("power", 1, True)
    assert interlock.cooler_status["startup_samples"] == 2
    assert interlock.cooler_status["stable_samples"] == 1
    sample(interlock, supplies, clock, 1, 4, .21)
    interlock.set_output("power", 1, True)
    interlock.set_output("power", 2, True)
    assert supplies.writes == [(1, True), (2, True)]


@pytest.mark.parametrize("fault", ["disconnect", "overcurrent", "stale"])
def test_invalid_evidence_requires_new_validation_and_explicit_on_can_restart(rig, fault):
    interlock, supplies, clock = rig
    start_and_stabilize(rig)
    if fault == "disconnect":
        interlock.observe("power", 1, None)
    elif fault == "overcurrent":
        sample(interlock, supplies, clock, 1, 4.1, 2.1)
    else:
        clock[0] = 7
    supplies.current[1] = .5
    with pytest.raises(PowerInterlockError):
        interlock.set_output("power", 2, True)
    assert interlock.cooler_status["startup_samples"] == 0
    assert interlock.cooler_status["stable_samples"] == 0
    interlock.set_output("power", 1, True)
    assert interlock.cooler_status["startup_samples"] == 1
    start = clock[0]
    for offset, amps in ((1, .5), (2, .2), (3, .21)):
        sample(interlock, supplies, clock, 1, start + offset, amps)
    interlock.set_output("power", 2, True)
    assert supplies.writes == [(1, True), (2, True)]


def test_observed_manual_off_to_on_starts_validation_without_output_command(rig):
    interlock, supplies, clock = rig
    interlock.observe("power", 2, supplies.read("power", 2))
    interlock.observe("power", 1, supplies.read("power", 1))
    supplies.outputs[1] = True
    sample(interlock, supplies, clock, 1, 1, .5)
    assert interlock.cooler_status["armed"]
    assert interlock.cooler_status["startup_samples"] == 1
    for when, amps in ((2, .5), (3, .2), (4, .21)):
        sample(interlock, supplies, clock, 1, when, amps)
    interlock.set_output("power", 2, True)
    assert supplies.writes == [(2, True)]


@pytest.mark.parametrize("gap", ["no_off", "stale_off", "disconnect", "detector_unknown", "detector_stale"])
def test_untrusted_manual_transition_does_not_arm(rig, gap):
    interlock, supplies, clock = rig
    if gap != "detector_unknown":
        interlock.observe("power", 2, supplies.read("power", 2))
    if gap != "no_off":
        interlock.observe("power", 1, supplies.read("power", 1))
    if gap == "disconnect":
        interlock.observe("power", 1, None)
    if gap in ("stale_off", "detector_stale"):
        clock[0] = 3
        if gap == "stale_off":
            interlock.observe("power", 2, supplies.read("power", 2))
        else:
            interlock.observe("power", 1, supplies.read("power", 1))
    supplies.outputs[1] = True
    supplies.current[1] = .5
    interlock.observe("power", 1, supplies.read("power", 1))
    assert not interlock.cooler_status["armed"]
    assert supplies.writes == []


def test_lost_write_requires_explicit_acceptance_even_after_polling_off_to_on(rig):
    interlock, supplies, clock = rig
    supplies.lost_write = (1, True)
    with pytest.raises(TimeoutError):
        interlock.set_output("power", 1, True)
    supplies.outputs[1] = False
    interlock.observe("power", 1, supplies.read("power", 1))
    interlock.observe("power", 2, supplies.read("power", 2))
    supplies.outputs[1] = True
    for when, amps in ((1, .5), (2, .5), (3, .2), (4, .21)):
        sample(interlock, supplies, clock, 1, when, amps)
    with pytest.raises(PowerInterlockError):
        interlock.set_output("power", 2, True)
    supplies.current[1] = .5
    interlock.set_output("power", 1, True)
    assert interlock.cooler_status["startup_samples"] == 1
    assert interlock.cooler_status["stable_samples"] == 0
    for when, amps in ((5, .5), (6, .2), (7, .21)):
        sample(interlock, supplies, clock, 1, when, amps)
    interlock.set_output("power", 2, True)
    assert supplies.writes == [(1, True), (2, True)]


@pytest.mark.parametrize("invalid", ["detector_on", "cooler_bad_voltage", "cooler_bad_setting"])
def test_explicit_adoption_requires_detector_off_and_healthy_cooler(rig, invalid):
    interlock, supplies, _ = rig
    supplies.outputs[1] = True
    supplies.current[1] = .5
    if invalid == "detector_on":
        supplies.outputs[2] = True
    else:
        key = "measured_v" if invalid == "cooler_bad_voltage" else "setpoint_v"
        supplies.on_readback[1] = {key: 3.0}
    with pytest.raises(PowerInterlockError):
        interlock.set_output("power", 1, True)
    assert not interlock.cooler_status["armed"]
    assert supplies.writes == []


def test_cooler_status_is_detached_and_reports_expiry_without_claiming_stable(rig):
    interlock, _, clock = rig
    start_and_stabilize(rig)
    status = interlock.cooler_status
    assert status["phase"] == "stable"
    assert status["stable_samples"] == 2
    assert status["startup_min_a"] == .3
    assert status["stable_max_a"] == .3
    status["stable_samples"] = 999
    assert interlock.cooler_status["stable_samples"] == 2
    clock[0] = 7
    assert interlock.cooler_status["phase"] == "stale"
    assert not interlock.cooler_status["armed"]
    assert interlock.cooler_status["stable_samples"] == 0
    assert interlock.cooler_status["sample_age_s"] == 3
    with pytest.raises(AttributeError):
        interlock.cooler_status = {}


def test_before_write_only_fires_at_actual_station_write_boundary(rig):
    original, supplies, clock = rig
    boundaries = []
    interlock = PowerInterlock(supplies, original._config, monotonic=lambda: clock[0],
                              before_write=lambda: boundaries.append(tuple(supplies.writes)))
    with pytest.raises(PowerInterlockError):
        interlock.set_output("power", 2, True)
    assert boundaries == []
    supplies.outputs[1] = True
    supplies.current[1] = .5
    interlock.set_output("power", 1, True)
    assert boundaries == []
    for when, amps in ((1, .5), (2, .2), (3, .21)):
        sample(interlock, supplies, clock, 1, when, amps)
    interlock.set_output("power", 2, True)
    interlock.set_output("power", 2, True)
    assert boundaries == [()]
    supplies.lost_write = (2, False)
    with pytest.raises(TimeoutError):
        interlock.set_output("power", 2, False)
    assert boundaries == [(), ((2, True),)]
    assert supplies.writes == [(2, True), (2, False)]


def test_before_write_failure_does_not_call_station(rig):
    original, supplies, clock = rig
    def reject():
        raise RuntimeError("caller guard rejected")
    interlock = PowerInterlock(supplies, original._config, monotonic=lambda: clock[0], before_write=reject)
    with pytest.raises(RuntimeError, match="caller guard"):
        interlock.set_output("power", 1, True)
    assert supplies.writes == []
    assert not interlock.cooler_status["armed"]


def test_unconfirmed_output_flag_never_arms_even_with_settle_time(rig, settling_interlock):
    _, supplies, _ = rig
    supplies.on_readback[1] = {"output_enabled": False}
    interlock = settling_interlock(lambda: pytest.fail("Unconfirmed ON must not wait as if acknowledged"))
    with pytest.raises(PowerInterlockError, match="disagrees"):
        interlock.set_output("power", 1, True)
    assert not interlock.cooler_status["armed"]
    assert supplies.writes == [(1, True)]


def test_repeated_healthy_detector_on_reads_both_supplies_without_startup_or_write(rig, monkeypatch):
    original, supplies, clock = rig
    supplies.outputs = {1: True, 2: True}
    supplies.current = {1: .2, 2: .4}
    reads = []
    read = supplies.read
    def observed_read(device_id, channel):
        reads.append(channel)
        return read(device_id, channel)
    monkeypatch.setattr(supplies, "read", observed_read)
    interlock = PowerInterlock(supplies, original._config, monotonic=lambda: clock[0],
                              before_write=lambda: pytest.fail("Repeated ON must not write"))
    assert interlock.set_output("power", 2, True)["output_enabled"] is True
    assert reads == [2, 1]
    assert supplies.writes == []
    assert not interlock.cooler_status["armed"]


@pytest.mark.parametrize("channel", [1, 2])
@pytest.mark.parametrize("bad", [{"measured_v": 3.0}, {"measured_a": float("nan")}, "timeout"])
def test_repeated_detector_on_never_succeeds_with_bad_supply_read(rig, channel, bad):
    interlock, supplies, _ = rig
    supplies.outputs = {1: True, 2: True}
    supplies.current = {1: .2, 2: .4}
    if bad == "timeout":
        supplies.unreadable = channel
    else:
        supplies.on_readback[channel] = bad
    with pytest.raises((PowerInterlockError, TimeoutError)):
        interlock.set_output("power", 2, True)
    assert supplies.writes == []


@pytest.mark.parametrize("cooler_on,detector_on,target", [
    (False, False, 1), (True, False, 1), (True, True, 2),
], ids=["start-cooler", "adopt-cooler", "detector-already-on"])
@pytest.mark.parametrize("overdue", [False, True], ids=["at-deadline", "past-deadline"])
def test_on_decision_requires_fresh_pair_after_second_read(rig, cooler_on, detector_on, target, overdue):
    original, supplies, clock = rig
    supplies.outputs = {1: cooler_on, 2: detector_on}
    config = original._config

    def slow_cooler_read(device_id, channel):
        if channel == 1:
            clock[0] += config.sample_max_age_ms / 1000 + (0.001 if overdue else 0.0)
        return supplies.read(device_id, channel)

    interlock = PowerInterlock(supplies, config, monotonic=lambda: clock[0], read=slow_cooler_read)
    if overdue:
        with pytest.raises(PowerInterlockError):
            interlock.set_output("power", target, True)
        assert supplies.writes == []
        assert not interlock.cooler_status["armed"]
    else:
        assert interlock.set_output("power", target, True)["output_enabled"] is True
        assert supplies.writes == ([(1, True)] if not cooler_on else [])
