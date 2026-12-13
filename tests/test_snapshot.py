"""Tests for the snapshot subcommand, the default snapshot directory and write-to-dir."""

import json
from pathlib import Path
from typing import Any, List
from unittest.mock import MagicMock

import pytest

import mqttcommander
from mqttcommander import cli, tasmotacommander
from mqttcommander.models import TasmotaDevice, TasmotaDeviceConfig, TasmotaRule
from mqttcommander.tasmotacommander import (
    MqttCommander,
    default_tasmota_json_dir,
    read_tasmotas_from_latest_file,
    write_tasmota_devices_file,
)


def _device(topic: str, lwt: str | None = "Online", rule: str | None = None) -> TasmotaDevice:
    td = TasmotaDevice()
    td.tasmota_config = TasmotaDeviceConfig(topic=topic, device_name=f"dev_{topic}")  # type: ignore[call-arg]
    td.lwt_current_value = lwt  # type: ignore[assignment]
    if rule is not None:
        td.tasmota_rule1 = TasmotaRule(state="ON", rules=rule, length=len(rule))  # type: ignore[call-arg]
    return td


def _commander() -> MqttCommander:
    return MqttCommander(mqttclient=MagicMock())


def test_default_dir_repo_checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pkg = tmp_path / "mqttcommander"
    pkg.mkdir()
    (tmp_path / "pyproject.toml").write_text("")
    monkeypatch.setattr(tasmotacommander, "__file__", str(pkg / "tasmotacommander.py"))
    assert default_tasmota_json_dir() == pkg.resolve() / "tasmotas"


def test_default_dir_installed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pkg = tmp_path / "site-packages" / "mqttcommander"
    pkg.mkdir(parents=True)
    home = tmp_path / "home"
    monkeypatch.setattr(tasmotacommander, "__file__", str(pkg / "tasmotacommander.py"))
    monkeypatch.setattr(Path, "home", lambda: home)
    assert default_tasmota_json_dir() == home / ".tasmotacommander" / "tasmotas"


def test_write_to_dir_and_read_back(tmp_path: Path) -> None:
    target = tmp_path / "a" / "b"
    fp = write_tasmota_devices_file(
        [_device("dev_one", rule="on power1#state do power2 1 endon")], tasmota_json_dir=target
    )
    assert fp.parent == target
    assert fp.name.startswith("tasmota_devices_") and fp.suffix == ".json"
    assert json.loads(fp.read_text())[0]["tasmota_config"]["topic"] == "dev_one"

    read = read_tasmotas_from_latest_file(tasmota_json_dir=target)
    assert read is not None and read[0].tasmota_rule1 is not None
    assert read[0].tasmota_rule1.rules == "on power1#state do power2 1 endon"


def test_write_fp_still_wins(tmp_path: Path) -> None:
    explicit = tmp_path / "explicit.json"
    assert (
        write_tasmota_devices_file([_device("dev_one")], fp=explicit, tasmota_json_dir=tmp_path / "other") == explicit
    )
    assert explicit.exists() and not (tmp_path / "other").exists()


def test_write_without_dir_uses_default(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tasmotacommander, "default_tasmota_json_dir", lambda: tmp_path / "def")
    fp = write_tasmota_devices_file([_device("dev_one")])
    assert fp.parent == tmp_path / "def"


def test_snapshot_default_mode_queries_only_online(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    comm = _commander()
    devs = [_device("dev_on"), _device("dev_off", lwt="Offline")]
    monkeypatch.setattr(comm, "get_all_tasmota_devices_from_retained", lambda **kw: devs)
    queried: List[Any] = []

    def fake_update(tasmotas: List[TasmotaDevice]) -> List[TasmotaDevice]:
        queried.extend(tasmotas)
        return tasmotas

    monkeypatch.setattr(comm, "update_online_tasmotas", fake_update)
    monkeypatch.setattr(comm, "ensure_correct_timezone_settings_for_tasmotas", MagicMock(side_effect=AssertionError))

    res = comm.snapshot_tasmotas(tasmota_json_dir=tmp_path)
    assert res is not None
    fp, tds = res
    assert [t.tasmota_config.topic for t in queried if t.tasmota_config] == ["dev_on"]
    assert fp.parent == tmp_path and len(tds) == 2
    assert len(json.loads(fp.read_text())) == 2


def test_snapshot_from_latest_file_none_without_file(tmp_path: Path) -> None:
    assert _commander().snapshot_tasmotas(tasmota_json_dir=tmp_path, from_latest_file=True) is None


def test_read_update_save_writes_into_same_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    write_tasmota_devices_file([_device("dev_one", lwt=None)], fp=tmp_path / "tasmota_devices_01-01-2020_000000.json")
    comm = _commander()
    monkeypatch.setattr(comm, "filter_online_tasmotas_from_retained", lambda **kw: [])
    monkeypatch.setattr(comm, "update_online_tasmotas", lambda tasmotas: tasmotas)
    fp = comm.read_tasmotas_from_file_update_save_to_file(tasmota_json_dir=tmp_path)
    assert fp is not None and fp.parent == tmp_path and fp.name != "tasmota_devices_01-01-2020_000000.json"


def test_cli_snapshot_wiring(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    captured: dict[str, Any] = {}
    fake = MagicMock()
    fake.snapshot_tasmotas.side_effect = lambda **kw: captured.update(kw) or (
        tmp_path / "x.json",
        [_device("dev_on", rule="r"), _device("dev_off", lwt="Offline")],
    )
    monkeypatch.setattr(cli, "MqttCommander", lambda **kw: fake)
    monkeypatch.setattr(mqttcommander, "configure_loguru_default_with_skiplog_filter", lambda: None)

    base = ["--host", "h", "--port", "1883", "--username", "u", "--password", "p"]
    cli.main(base + ["snapshot", "--tasmota-json-dir", str(tmp_path), "--timezone", "UTC", "--grace-s", "7", "--noisy"])
    assert captured["tasmota_json_dir"] == tmp_path
    assert captured["retained_msgs_receive_grace_ms"] == 7000
    assert captured["from_latest_file"] is False and captured["noisy"] is True
    assert captured["timezone"].zone == "UTC"

    cli.main(base + ["snapshot", "--from-latest-file"])
    assert captured["from_latest_file"] is True


def test_cli_snapshot_exits_without_latest_file(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = MagicMock()
    fake.snapshot_tasmotas.return_value = None
    monkeypatch.setattr(cli, "MqttCommander", lambda **kw: fake)
    monkeypatch.setattr(mqttcommander, "configure_loguru_default_with_skiplog_filter", lambda: None)
    with pytest.raises(SystemExit):
        cli.main(["--host", "h", "--port", "1", "--username", "u", "--password", "p", "snapshot", "--from-latest-file"])
