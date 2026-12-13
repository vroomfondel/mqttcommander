"""Tests for carrying over stale data in snapshots."""

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, List, Set
from unittest.mock import MagicMock

import pytest

import mqttcommander
from mqttcommander import cli
from mqttcommander.models import TasmotaDevice, TasmotaDeviceConfig, TasmotaRule, TasmotaTimezoneConfig
from mqttcommander.tasmotacommander import MqttCommander, write_tasmota_devices_file

OLD_TS = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
ALL_CMDS = {
    "RULE1", "RULE2", "RULE3", "TIMEZONE", "LATITUDE", "LONGITUDE", "TIMEDST", "TIMESTD", "TELEPERIOD",
    "POWERDELTA1", "SETOPTION4", "TIMER1", "TIMER2", "TIMER3", "TIMER4", "OTAURL",
}  # fmt: skip


def _dev(topic: str, lwt: str = "Online", mac: str | None = None, rule: str | None = None) -> TasmotaDevice:
    td = TasmotaDevice()
    td.tasmota_config = TasmotaDeviceConfig(topic=topic, device_name=f"dev_{topic}", mac=mac)  # type: ignore
    td.lwt_current_value = lwt  # type: ignore[assignment]
    if rule:
        td.tasmota_rule1 = TasmotaRule(state="ON", rules=rule, length=len(rule))  # type: ignore[call-arg]
        td.tasmota_config.teleperiod = 300
        td.tasmota_config.timezoneconfig = TasmotaTimezoneConfig(timezone=99)  # type: ignore[call-arg]
    return td


def _write_prev(
    tmp_path: Path, devs: List[TasmotaDevice], name: str = "tasmota_devices_01-01-2026_000000.json"
) -> Path:
    return write_tasmota_devices_file(devs, fp=tmp_path / name)


def _snap(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    devs: List[TasmotaDevice],
    answered: Set[str] | None = None,
    **kw: Any,
) -> List[TasmotaDevice]:
    """Run default-mode snapshot; online devices answer the commands in ``answered`` (default: all)."""
    comm = MqttCommander(mqttclient=MagicMock())
    monkeypatch.setattr(comm, "get_all_tasmota_devices_from_retained", lambda **k: devs)

    def fake_update(tasmotas: List[TasmotaDevice]) -> List[TasmotaDevice]:
        comm.responded_commands = {
            str(t.tasmota_config.topic): set(ALL_CMDS if answered is None else answered)  # type: ignore[union-attr]
            for t in tasmotas
        }
        return tasmotas

    monkeypatch.setattr(comm, "update_online_tasmotas", fake_update)
    res = comm.snapshot_tasmotas(tasmota_json_dir=tmp_path, **kw)
    assert res is not None
    return res[1]


def _prev_with_ts(tmp_path: Path, devs: List[TasmotaDevice]) -> Path:
    for d in devs:
        d.last_queried = OLD_TS
    return _prev(tmp_path, devs)


def _prev(tmp_path: Path, devs: List[TasmotaDevice]) -> Path:
    return _write_prev(tmp_path, devs)


def test_offline_with_previous_data_is_carried_and_stale(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _prev_with_ts(tmp_path, [_dev("dev_off", rule="r1")])
    (d,) = _snap(tmp_path, monkeypatch, [_dev("dev_off", lwt="Offline")])
    assert d.stale is True and d.last_queried == OLD_TS
    assert d.tasmota_rule1 is not None and d.tasmota_rule1.rules == "r1"
    assert d.tasmota_config is not None and d.tasmota_config.teleperiod == 300
    assert d.tasmota_config.timezoneconfig is not None and d.tasmota_config.timezoneconfig.timezone == 99


def test_offline_matches_by_mac_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _prev_with_ts(tmp_path, [_dev("old_topic", mac="AA:BB:CC:00:00:01", rule="r1")])
    (d,) = _snap(tmp_path, monkeypatch, [_dev("new_topic", lwt="Offline", mac="AA:BB:CC:00:00:01")])
    assert d.stale and d.tasmota_rule1 is not None


def test_offline_without_previous_stays_plain(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _prev_with_ts(tmp_path, [_dev("other", rule="r1")])
    (d,) = _snap(tmp_path, monkeypatch, [_dev("dev_off", lwt="Offline")])
    assert d.stale is False and d.last_queried is None and d.tasmota_rule1 is None


def test_offline_with_previous_but_no_data_not_stale(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _prev(tmp_path, [_dev("dev_off")])
    (d,) = _snap(tmp_path, monkeypatch, [_dev("dev_off", lwt="Offline")])
    assert d.stale is False and d.last_queried is None


def test_online_refreshed_gets_now(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _prev_with_ts(tmp_path, [_dev("dev_on", rule="old")])
    before = datetime.now(tz=timezone.utc)
    (d,) = _snap(tmp_path, monkeypatch, [_dev("dev_on")])
    assert d.stale is False and d.last_queried is not None and d.last_queried >= before
    assert d.last_queried.tzinfo is not None
    assert d.tasmota_rule1 is None  # fresh answer (here: none) is not overwritten by old data


def test_online_but_unanswered_is_carried(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _prev_with_ts(tmp_path, [_dev("dev_on", rule="old")])
    (d,) = _snap(tmp_path, monkeypatch, [_dev("dev_on")], answered=set())
    assert d.stale and d.last_queried == OLD_TS and d.tasmota_rule1 is not None and d.tasmota_rule1.rules == "old"


def test_partial_answer_carries_only_missing_fields(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _prev_with_ts(tmp_path, [_dev("dev_on", rule="old")])
    fresh = _dev("dev_on")
    fresh.tasmota_config.teleperiod = 60  # type: ignore[union-attr]
    (d,) = _snap(tmp_path, monkeypatch, [fresh], answered=ALL_CMDS - {"TELEPERIOD", "TIMEZONE"})
    assert d.tasmota_config is not None
    assert d.tasmota_config.teleperiod == 300 and d.stale  # carried
    assert d.last_queried == OLD_TS


def test_old_format_previous_uses_mtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fp = _prev(tmp_path, [_dev("dev_off", rule="r1")])
    data = json.loads(fp.read_text())
    for e in data:
        e.pop("last_queried", None)
        e.pop("stale", None)
    fp.write_text(json.dumps(data))
    mtime = datetime(2025, 5, 6, 7, 8, 9, tzinfo=timezone.utc)
    os.utime(fp, (mtime.timestamp(), mtime.timestamp()))
    (d,) = _snap(tmp_path, monkeypatch, [_dev("dev_off", lwt="Offline")])
    assert d.stale and d.last_queried == mtime


def test_broken_previous_file_does_not_abort(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "tasmota_devices_01-01-2026_000000.json").write_text("{not json")
    (d,) = _snap(tmp_path, monkeypatch, [_dev("dev_off", lwt="Offline")])
    assert d.stale is False and d.last_queried is None
    _prev_with_ts(tmp_path, [])  # valid JSON, invalid entries
    (tmp_path / "tasmota_devices_01-01-2026_000000.json").write_text('[{"tasmota_config": {"ip": "nope"}}]')
    (d,) = _snap(tmp_path, monkeypatch, [_dev("dev_off", lwt="Offline")])
    assert d.stale is False


def test_no_carry_over_flag(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _prev_with_ts(tmp_path, [_dev("dev_off", rule="r1")])
    (d,) = _snap(tmp_path, monkeypatch, [_dev("dev_off", lwt="Offline")], carry_over=False)
    assert d.stale is False and d.tasmota_rule1 is None and d.last_queried is None


def test_from_latest_file_marking(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    on, off, off_ts = _dev("dev_on", rule="a"), _dev("dev_off", rule="b"), _dev("dev_off_ts", rule="c")
    off_ts.last_queried = OLD_TS
    fp = _prev(tmp_path, [on, off, off_ts])
    mtime = datetime(2025, 5, 6, 7, 8, 9, tzinfo=timezone.utc)
    os.utime(fp, (mtime.timestamp(), mtime.timestamp()))

    comm = MqttCommander(mqttclient=MagicMock())

    def fake_filter(**kw: Any) -> List[TasmotaDevice]:
        for t in kw["all_tasmotas"]:
            t.lwt_current_value = "Online" if t.tasmota_config.topic == "dev_on" else "Offline"
        return [t for t in kw["all_tasmotas"] if t.tasmota_config.topic == "dev_on"]

    monkeypatch.setattr(comm, "filter_online_tasmotas_from_retained", fake_filter)

    def fake_update(tasmotas: List[TasmotaDevice]) -> List[TasmotaDevice]:
        comm.responded_commands = {"dev_on": set(ALL_CMDS)}
        return tasmotas

    monkeypatch.setattr(comm, "update_online_tasmotas", fake_update)
    res = comm.snapshot_tasmotas(tasmota_json_dir=tmp_path, from_latest_file=True)
    assert res is not None
    by = {t.tasmota_config.topic: t for t in res[1]}  # type: ignore[union-attr]
    assert by["dev_on"].stale is False and by["dev_on"].last_queried is not None
    assert by["dev_off"].stale is True and by["dev_off"].last_queried == mtime
    assert by["dev_off_ts"].stale is True and by["dev_off_ts"].last_queried == OLD_TS


def test_new_fields_roundtrip_and_old_files_load() -> None:
    td = TasmotaDevice(**{"tasmota_config": {"topic": "x"}})  # type: ignore[arg-type]
    assert td.stale is False and td.last_queried is None
    back = TasmotaDevice(**json.loads(json.dumps(td.model_dump(mode="json"))))
    assert back == td


def test_cli_no_carry_over_and_stale_logging(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    captured: dict[str, Any] = {}
    stale = _dev("dev_stale", lwt="Offline")
    stale.stale, stale.last_queried = True, OLD_TS
    fake = MagicMock()
    fake.snapshot_tasmotas.side_effect = lambda **kw: captured.update(kw) or (tmp_path / "x.json", [stale, _dev("ok")])
    monkeypatch.setattr(cli, "MqttCommander", lambda **kw: fake)
    monkeypatch.setattr(mqttcommander, "configure_loguru_default_with_skiplog_filter", lambda: None)
    base = ["--host", "h", "--port", "1883", "--username", "u", "--password", "p"]
    cli.main(base + ["snapshot", "--no-carry-over"])
    assert captured["carry_over"] is False
    cli.main(base + ["snapshot"])
    assert captured["carry_over"] is True
