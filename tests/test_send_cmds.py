"""Tests for answer correlation in send_cmds_to_online_tasmotas and the timezone helper."""

from typing import Any, Callable, Dict, List
from unittest.mock import MagicMock

import pytest

from mqttcommander import tasmotacommander
from mqttcommander.models import (
    TasmotaDevice,
    TasmotaDeviceConfig,
    TasmotaTimerConfig,
    TasmotaTimezoneConfig,
    TasmotaTimeZoneDSTSTD,
)
from mqttcommander.tasmotacommander import MqttCommander

Script = Callable[[str, str], List[Any]]


class FakeMq:
    """Stand-in for MosquittoClientWrapper; answers each published command from a script."""

    script: Script = staticmethod(lambda topic, cmd: [])
    instances: List["FakeMq"] = []

    def __init__(self, **kw: Any) -> None:
        self.callbacks: Dict[str, Callable[..., None]] = {}
        self.published: List[tuple[str, Any]] = []
        FakeMq.instances.append(self)

    def wait_for_connect_and_start_loop(self) -> None:
        pass

    def disconnect(self) -> None:
        pass

    def add_message_callback(self, sub: str, callback: Callable[..., None], rettype: str = "str") -> None:
        self.callbacks[sub] = callback

    def remove_message_callback(self, sub: str) -> None:
        self.callbacks.pop(sub, None)

    def publish_one(self, topic: str, value: Any = None, timeout: int = 5, rettype: str = "str") -> bool:
        self.published.append((topic, value))
        _, tasmota_topic, cmd = topic.split("/")
        for stat_topic, payload in type(self).script(tasmota_topic, cmd):
            cb = self.callbacks.get(stat_topic)
            if cb:
                cb(MagicMock(topic=stat_topic, value=payload), None)
        return True


@pytest.fixture(autouse=True)
def fake_mq(monkeypatch: pytest.MonkeyPatch) -> type[FakeMq]:
    FakeMq.instances = []
    monkeypatch.setattr(tasmotacommander, "MosquittoClientWrapper", FakeMq)
    return FakeMq


def _comm() -> MqttCommander:
    return MqttCommander(mqttclient=MagicMock(host="h", port=1, username="u", password="p"))


def _dev(topic: str, tz: int | str | None = None, lwt: str = "Online") -> TasmotaDevice:
    td = TasmotaDevice()
    td.tasmota_config = TasmotaDeviceConfig(topic=topic, device_name=f"dev_{topic}")  # type: ignore[call-arg]
    if tz is not None:
        td.tasmota_config.timezoneconfig = TasmotaTimezoneConfig(timezone=tz)  # type: ignore[call-arg]
    td.lwt_current_value = lwt  # type: ignore[assignment]
    return td


TIMER = {"Enable": 1, "Mode": 0, "Time": "22:00", "Window": 0, "Days": "1111111", "Repeat": 1, "Output": 1, "Action": 0}
STATE_NOISE = {"Time": "2026-01-01T00:00:00", "Uptime": "1T00:00:00", "Heap": 25, "POWER": "ON"}


def test_interleaved_unrelated_result_is_ignored(fake_mq: type[FakeMq]) -> None:
    def script(t: str, cmd: str) -> List[Any]:
        return [(f"stat/{t}/RESULT", STATE_NOISE), (f"stat/{t}/RESULT", {cmd.title(): TIMER})]

    fake_mq.script = staticmethod(script)
    td = _dev("dev_a")
    _comm().send_cmds_to_online_tasmotas([td], to_be_used_commands=["TIMER1"], command_timeout_s=0.05)
    assert td.tasmota_config is not None
    assert isinstance(td.tasmota_config.timer1, TasmotaTimerConfig)
    assert td.tasmota_config.timer1.time == "22:00"


def test_key_match_is_case_insensitive(fake_mq: type[FakeMq]) -> None:
    fake_mq.script = staticmethod(lambda t, cmd: [(f"stat/{t}/RESULT", {"TELEPERIOD": 300})])
    td = _dev("dev_a")
    comm = _comm()
    comm.send_cmds_to_online_tasmotas([td], to_be_used_commands=["TELEPERIOD"], command_timeout_s=0.05)
    assert td.tasmota_config is not None and td.tasmota_config.teleperiod == 300
    assert comm.responded_commands["dev_a"] == {"TELEPERIOD"}


def test_no_answer_within_deadline_leaves_field(fake_mq: type[FakeMq]) -> None:
    fake_mq.script = staticmethod(lambda t, cmd: [(f"stat/{t}/RESULT", STATE_NOISE)])
    td = _dev("dev_a")
    comm = _comm()
    comm.send_cmds_to_online_tasmotas([td], to_be_used_commands=["RULE1", "TIMER2"], command_timeout_s=0.01)
    assert td.tasmota_rule1 is None and td.tasmota_config is not None and td.tasmota_config.timer2 is None
    assert comm.responded_commands["dev_a"] == set()


def test_unknown_command_does_not_raise(fake_mq: type[FakeMq]) -> None:
    fake_mq.script = staticmethod(lambda t, cmd: [(f"stat/{t}/RESULT", {"Command": "Unknown"})])
    td = _dev("dev_a")
    comm = _comm()
    comm.send_cmds_to_online_tasmotas([td], to_be_used_commands=["RULE1"], command_timeout_s=5)
    assert td.tasmota_rule1 is None
    assert comm.responded_commands["dev_a"] == {"RULE1"}


def test_non_dict_and_bad_payload_do_not_abort(fake_mq: type[FakeMq]) -> None:
    def script(t: str, cmd: str) -> List[Any]:
        if cmd == "TIMER1":
            return [(f"stat/{t}/RESULT", "garbage")]
        if cmd == "TIMER2":
            return [(f"stat/{t}/RESULT", {"Timer2": "not-a-dict"})]
        return [(f"stat/{t}/RESULT", {"Timer3": TIMER})]

    fake_mq.script = staticmethod(script)
    td = _dev("dev_a")
    comm = _comm()
    comm.send_cmds_to_online_tasmotas([td], to_be_used_commands=["TIMER1", "TIMER2", "TIMER3"], command_timeout_s=0.02)
    assert td.tasmota_config is not None
    assert td.tasmota_config.timer1 is None and td.tasmota_config.timer2 is None
    assert td.tasmota_config.timer3 is not None
    assert comm.responded_commands["dev_a"] == {"TIMER3"}


def test_one_device_failing_does_not_stop_next(fake_mq: type[FakeMq]) -> None:
    def script(t: str, cmd: str) -> List[Any]:
        return [] if t == "dev_a" else [(f"stat/{t}/RESULT", {"Rule1": {"State": "ON", "Rules": "x", "Length": 1}})]

    fake_mq.script = staticmethod(script)
    a, b = _dev("dev_a"), _dev("dev_b")
    _comm().send_cmds_to_online_tasmotas([a, b], to_be_used_commands=["RULE1"], command_timeout_s=0.01)
    assert a.tasmota_rule1 is None and b.tasmota_rule1 is not None and b.tasmota_rule1.rules == "x"


# ---- ensure_correct_timezone_settings_for_tasmotas ----

CUSTOM = TasmotaTimezoneConfig(
    latitude=1.5,
    longitude=2.5,
    timedst=TasmotaTimeZoneDSTSTD.from_tasmota_command_string("0,0,3,1,1,120"),
    timestd=TasmotaTimeZoneDSTSTD.from_tasmota_command_string("0,0,10,1,1,60"),
    timezone=99,
)
EXPECTED_VALUES = CUSTOM.as_tasmota_command_list()
assert EXPECTED_VALUES is not None and EXPECTED_VALUES[0] == 1.5 and EXPECTED_VALUES[-1] == 99
TZ_CMDS = ["Latitude", "Longitude", "TimeDST", "TimeSTD", "TimeZone"]


def _tz_comm() -> tuple[MqttCommander, MagicMock]:
    comm = _comm()
    send = MagicMock(side_effect=lambda **kw: kw["tasmotas"])
    comm.send_cmds_to_online_tasmotas = send  # type: ignore[method-assign]
    return comm, send


def test_timezone_none_off_sends_nothing(fake_mq: type[FakeMq]) -> None:
    comm, send = _tz_comm()
    res = comm.ensure_correct_timezone_settings_for_tasmotas([_dev("a", 99), _dev("b", 99)], CUSTOM)
    assert res == [] and not send.called and fake_mq.instances == []


def test_timezone_subset_off(fake_mq: type[FakeMq]) -> None:
    comm, send = _tz_comm()
    a, b, c = _dev("a", 99), _dev("b", "+01:00"), _dev("c", 0)
    res = comm.ensure_correct_timezone_settings_for_tasmotas([a, b, c], CUSTOM)
    kw = send.call_args.kwargs
    assert kw["tasmotas"] == [b, c] and res == [b, c]
    assert kw["to_be_used_commands"] == TZ_CMDS
    assert kw["values_to_send"] == [EXPECTED_VALUES, EXPECTED_VALUES]


def test_timezone_all_off_and_compares_against_requested(fake_mq: type[FakeMq]) -> None:
    comm, send = _tz_comm()
    a, b = _dev("a", 99), _dev("b", 0)
    comm.ensure_correct_timezone_settings_for_tasmotas([a, b], CUSTOM.model_copy(update={"timezone": 0}))
    kw = send.call_args.kwargs
    assert kw["tasmotas"] == [a]
    assert kw["values_to_send"][0][-1] == 0


def test_timezone_unknown_and_offline_skipped(fake_mq: type[FakeMq]) -> None:
    comm, send = _tz_comm()
    unknown, no_tz_value, offline = _dev("a"), _dev("b"), _dev("c", 0, lwt="Offline")
    no_tz_value.tasmota_config.timezoneconfig = TasmotaTimezoneConfig()  # type: ignore[union-attr,call-arg]
    assert comm.ensure_correct_timezone_settings_for_tasmotas([unknown, no_tz_value, offline], CUSTOM) == []
    assert not send.called
