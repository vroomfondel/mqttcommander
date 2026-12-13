"""High-level commands to interact with Tasmota devices over MQTT.

This module provides the `MqttCommander` class which can read retained
discovery/state messages, determine online devices, and send commands while
collecting the responses. It also includes helpers to persist and reload
discovered devices as JSON files.
"""

import copy
import difflib
import json
import os
import textwrap
import threading
import time

from datetime import datetime, tzinfo
from io import StringIO
from pathlib import Path
from typing import Any, Literal, Set, Optional, List, Dict, ClassVar

from mqttstuff import MWMqttMessage, MosquittoClientWrapper, MQTTLastDataReader


import pytz

from mqttcommander import __version__
from mqttcommander.Helper import get_pretty_dict_json_no_sort, compare_tasmota_versions
from mqttcommander.models import (
    TasmotaTimezoneConfig,
    TasmotaDeviceConfig,
    TasmotaRule,
    TasmotaDeviceSensors,
    TasmotaDevice,
    TasmotaTimeZoneDSTSTD,
    TasmotaTimerConfig,
)

import loguru
import requests
import re
from loguru import logger as glogger

glogger.debug(f"{__name__} DEBUG")
glogger.info(f"{__name__} INFO")


# print(maca.model_dump())
# exit(1)


# class TasmotaDeviceList(BaseModel):
#     tasmotas: List[TasmotaDevice]

TASMOTA_DEFAULT_TOPICS: List[str] = ["tasmota/discovery/#", "tele/+/LWT"]
TASMOTA_DISCOVERY_TOPIC_BEGIN: str = "tasmota/discovery"
TASMOTA_LWT_TOPIC_BEGIN: str = "tele/"
TASMOTA_LWT_TOPIC_END: str = "LWT"


_KNOWN_QUERY_COMMANDS: Set[str] = {
    "RULE1",
    "RULE2",
    "RULE3",
    "TIMEZONE",
    "LATITUDE",
    "LONGITUDE",
    "TIMEDST",
    "TIMESTD",
    "TELEPERIOD",
    "POWERDELTA1",
    "SETOPTION4",
    "TIMER1",
    "TIMER2",
    "TIMER3",
    "TIMER4",
    "OTAURL",
}


class MqttCommander:
    """Convenience wrapper around an MQTT client for Tasmota management.

    Args:
        topics: Topic filters to subscribe to. Defaults to discovery and LWT topics.
        msg_topicname_startwith_drop_filter: Set of topic prefixes to ignore.
        mqttclient: Existing MQTT client wrapper. If not provided, connection
            settings must be given.
        host: MQTT host when creating a client.
        port: MQTT port when creating a client.
        username: MQTT username when creating a client.
        password: MQTT password when creating a client.

    Attributes:
        topics: Active topic subscriptions used when reading retained data or looping.
        mqttclient: Underlying MQTT client wrapper.
        cmdsent: Internal flag indicating that a command was sent in current session.
        responded_commands: Per device topic the commands answered during the last `send_cmds_to_online_tasmotas`.
    """

    logger: ClassVar["loguru.Logger"] = glogger.bind(classname=__qualname__)
    _msg_topicname_startwith_drop_filter_defaultset: ClassVar[Set[str]] = {"tele/rtl_433"}

    # TODO ADD RECEIVE_TRIGGERS

    def __init__(
        self,
        topics: list[str] | None = None,
        msg_topicname_startwith_drop_filter: Set | None = _msg_topicname_startwith_drop_filter_defaultset,  # type: ignore
        mqttclient: MosquittoClientWrapper | None = None,
        host: str | None = None,
        port: int | None = None,
        username: str | None = None,
        password: str | None = None,
    ):
        """Initialize the MqttCommander.

        Args:
            topics: Topic filters to subscribe to. Defaults to discovery and LWT topics.
            msg_topicname_startwith_drop_filter: Set of topic prefixes to ignore.
            mqttclient: Existing MQTT client wrapper. If not provided, connection
                settings must be given.
            host: MQTT host when creating a client.
            port: MQTT port when creating a client.
            username: MQTT username when creating a client.
            password: MQTT password when creating a client.

        Raises:
            ValueError: If neither mqttclient nor full connection settings are provided.
        """
        self.msg_topicname_startwith_drop_filter = msg_topicname_startwith_drop_filter
        self.responded_commands: Dict[str, Set[str]] = {}

        if mqttclient is None and not all([host, port, username, password]):
            raise ValueError("Either mqttclient or all of host,port,username,password must be supplied")

        if msg_topicname_startwith_drop_filter is self.__class__._msg_topicname_startwith_drop_filter_defaultset:
            self.__class__.logger.debug("DEFAULT SET REPLACED!")
            self.msg_topicname_startwith_drop_filter: Set[str] = set()  # type: ignore
            self.msg_topicname_startwith_drop_filter.update(msg_topicname_startwith_drop_filter)

        # ensure we always have a concrete list of topics
        self.topics = topics or TASMOTA_DEFAULT_TOPICS

        self.mqttclient: MosquittoClientWrapper

        if mqttclient is not None:
            self.mqttclient = mqttclient
        else:
            self.mqttclient = MosquittoClientWrapper(
                host=host,
                port=port,
                username=username,
                password=password,
            )

        # Do not overwrite self.topics with possibly None; always use concrete list
        self.mqttclient.set_topics(self.topics)
        self.cmdsent: bool = False

    def apply_topic_filter(self, msgs: list[MWMqttMessage] | None) -> list[MWMqttMessage] | None:
        """Filter messages by dropping those whose topic starts with a blocked prefix.

        Args:
            msgs: List of received messages or ``None``.

        Returns:
            list | None: Filtered list or ``None`` if empty/``None`` input.
        """
        if self.msg_topicname_startwith_drop_filter is None or msgs is None:
            return msgs

        ret: list[MWMqttMessage] = []
        for msg in msgs:
            for sw in self.msg_topicname_startwith_drop_filter:
                if not msg.topic.startswith(sw):
                    ret.append(msg)

        if len(ret) == 0:
            return None

        return ret

    def get_all_retained_msgs(
        self,
        topics: list[str] | None = None,
        retained_msgs_receive_grace_ms: int = 2_000,
        noisy: bool = False,
        rettype: Literal["json", "str", "int", "float", "valuemsg", "str_raw"] = "str_raw",
        fallback_rettype: Literal["json", "str", "int", "float", "valuemsg", "str_raw"] = "str_raw",
    ) -> list[MWMqttMessage] | None:
        """Return retained messages for the given topic filters.

        Args:
            topics: Topic filters to query; defaults to `self.topics`.
            retained_msgs_receive_grace_ms: Wait time in ms to collect retained messages.
            noisy: Enable verbose logging in lower layers.
            rettype: Preferred return value type for message decoding.
            fallback_rettype: Fallback type if decoding fails.

        Returns:
            list[MWMqttMessage] | None: Retained messages or ``None`` if none received.
        """

        logger = self.__class__.logger.bind(skiplog=not noisy)

        if topics is None:
            topics = self.topics

        assert (
            self.mqttclient is not None
            and self.mqttclient.host is not None
            and self.mqttclient.port is not None
            and self.mqttclient.username is not None
            and self.mqttclient.password is not None
        )

        # need fresh connect to server - otherwise, the retained data is not sent to a ("cleansession=true) client
        # TODO: HT20251214 check if handing down provided mqttclient could be an option...
        msgs: list[MWMqttMessage] | None = MQTTLastDataReader.get_most_recent_data_with_timeout(
            host=self.mqttclient.host,
            port=self.mqttclient.port,
            username=self.mqttclient.username,
            password=self.mqttclient.password,
            topics=topics,
            noisy=noisy,
            timeout_msgreceived_seconds=retained_msgs_receive_grace_ms / 1000.0,
            retained="only",
            max_received_msgs=-1,
            rettype=rettype,
            fallback_rettype=fallback_rettype,
        )

        msgs = self.apply_topic_filter(msgs)

        return msgs

    def start_loop_forever(
        self, rettype: Literal["json", "str", "int", "float", "valuemsg", "str_raw"] = "str_raw"
    ) -> None:
        """Start the MQTT network loop and forward messages to `on_msg_received`.

        Args:
            rettype: Decoding mode for incoming messages.
        """
        # self.mqttclient.add_message_callback("tele/tasmota_183BAA/LWT", self.on_msg_received)
        self.mqttclient.set_on_msg_callback(self.on_msg_received, rettype=rettype)
        self.mqttclient.connect_and_start_loop_forever(topics=self.topics)

    def on_msg_received(self, msg: MWMqttMessage, userdata: Any) -> None:
        """Default callback used while looping to log received messages.

        Args:
            msg: Received MQTT message.
            userdata: Optional user data passed by the client.
        """
        if self.msg_topicname_startwith_drop_filter is not None:
            for sw in self.msg_topicname_startwith_drop_filter:
                if msg.topic.startswith(sw):
                    return

        self.__class__.logger.debug(get_pretty_dict_json_no_sort(msg.model_dump(by_alias=True)))

    def send_cmds_to_online_tasmotas(
        self,
        tasmotas: List[TasmotaDevice],
        to_be_used_commands: List[str] | None = None,
        values_to_send: List[List[str | float | dict | int] | None] | None = None,
        noisy: bool = True,
        command_timeout_s: float = 10.0,
    ) -> List[TasmotaDevice]:
        """Send commands to all online Tasmota devices and collect responses.

        A response only counts if a message on the RESULT or per-command topic is a dict that carries
        the command's key (case-insensitive); unrelated messages are ignored. Unanswered, unknown or
        unusable answers leave the field untouched and log a warning; they never raise. The commands a
        device answered are recorded in ``self.responded_commands[topic]`` (reset on every call).

        Args:
            tasmotas: Devices to target.
            to_be_used_commands: Command names in order; defaults to a standard set.
            values_to_send: Parallel list of values per device (or ``None`` to query status).
            noisy: Enable high-level debug logging.
            command_timeout_s: Total time per command to wait for a matching answer.

        Returns:
            list[TasmotaDevice]: The input list with updated fields populated from responses.
        """
        logger = self.__class__.logger.bind(skiplog=not noisy)
        warn_logger = self.__class__.logger
        self.responded_commands = {}

        to_be_used_commands = to_be_used_commands or [
            "RULE1",
            "RULE2",
            "RULE3",
            "TIMEZONE",
            "LATITUDE",
            "LONGITUDE",
            "TIMEDST",
            "TIMESTD",
            "TELEPERIOD",
            "POWERDELTA1",
            "SETOPTION4",
            "TIMER1",
            "TIMER2",
            "TIMER3",
            "TIMER4",
            "OTAURL",
        ]

        values_to_send = values_to_send or [None for _ in tasmotas]

        assert len(values_to_send) == len(tasmotas), f"{len(values_to_send)=} =! {len(tasmotas)=}"

        tasmota_online: List[TasmotaDevice] = []
        values_to_send_online: List[List[str | float | dict | int] | None] = []

        for num, (tdo, vt) in enumerate(zip(tasmotas, values_to_send), start=1):
            assert tdo.tasmota_config is not None

            if not tdo.is_online():
                logger.debug(
                    f"[{num}]*OFFLINE* {tdo.tasmota_config.topic} -> {tdo.tasmota_config.topic} -> LWT={tdo.lwt_current_value}"
                )
            else:
                logger.debug(
                    f"[{num}]*ONLINE* {tdo.tasmota_config.device_name} -> {tdo.tasmota_config.topic} -> LWT={tdo.lwt_current_value}"
                )
                logger.debug(f"\t{vt=}")
                tasmota_online.append(tdo)
                values_to_send_online.append(vt)

                if vt:
                    assert len(vt) == len(to_be_used_commands), f"{len(vt)=} != {len(to_be_used_commands)=}"

        # TODO topics as parameters
        topics: List[str] = ["stat/+/RESULT", "stat/+/STATUS"]
        cmd_to_topic_map: Dict[str, str] = {}

        # cmnd/tasmota_0688AA/SetOption4 1 => enables mqtt result to stat/tasmota_06888F/[CMDNAME]
        for cmd in to_be_used_commands:
            if cmd[-1].isdigit():
                cmd_to_topic_map[cmd] = cmd[0:-1]
            else:
                cmd_to_topic_map[cmd] = cmd

        for v in set(cmd_to_topic_map.values()):
            topics.append(f"stat/+/{v}")

        logger.debug("cmd_to_topic_map:")
        logger.debug(cmd_to_topic_map)

        logger.debug("TOPICS:")
        logger.debug(topics)

        # logger.debug("Sleeping 10s")
        # time.sleep(10)

        assert (
            self.mqttclient is not None
            and self.mqttclient.host is not None
            and self.mqttclient.port is not None
            and self.mqttclient.username is not None
            and self.mqttclient.password is not None
        )

        # TODO: HT20251214 new connection really necessary here ?!
        mq: MosquittoClientWrapper = MosquittoClientWrapper(
            host=self.mqttclient.host,
            port=self.mqttclient.port,
            username=self.mqttclient.username,
            password=self.mqttclient.password,
            # topics=[f"stat/{td.tasmota_config.topic}/#"],
            topics=topics,
            timeout_connect_seconds=5,
        )

        # mq.add_message_callback("f"stat/{td.tasmota_config.topic}/")
        mq.wait_for_connect_and_start_loop()

        for num, (td, vt) in enumerate(zip(tasmota_online, values_to_send_online), start=1):
            assert td.tasmota_config is not None

            logger.debug(f"{num}: {td.tasmota_config.topic} -> {vt=}")

            tzconfig: Dict = td.tasmota_config.timezoneconfig.model_dump() if td.tasmota_config.timezoneconfig else {}
            responded: Set[str] = self.responded_commands.setdefault(str(td.tasmota_config.topic), set())

            for index, cmd in enumerate(to_be_used_commands):
                to_send_value: None | str | float | dict = None
                if vt:
                    to_send_value = vt[index]

                cmd_topic: str = f"cmnd/{td.tasmota_config.topic}/{cmd}"

                logger.debug(f"\t{cmd_topic=} -> {to_send_value=}")

                cmd_res: str = cmd_to_topic_map[cmd]

                result_topic: str = f"stat/{td.tasmota_config.topic}/RESULT"
                cmd_res_topic: str = f"stat/{td.tasmota_config.topic}/{cmd_res}"

                msg_received_cond: threading.Condition = threading.Condition()
                received: List[MWMqttMessage] = []

                def msg_received(msg: MWMqttMessage, userdata: Any) -> None:
                    """Callback for when an MQTT message is received.

                    Args:
                        msg: The received MQTT message.
                        userdata: Optional user data.
                    """
                    logger.debug(f"MSG Received :: {msg=} {userdata=}")

                    with msg_received_cond:
                        received.append(msg)
                        msg_received_cond.notify_all()

                mq.add_message_callback(sub=result_topic, callback=msg_received, rettype="str")
                mq.add_message_callback(sub=cmd_res_topic, callback=msg_received, rettype="str")

                try:
                    published_success: bool = mq.publish_one(
                        topic=cmd_topic, value=to_send_value, timeout=5, rettype="str"
                    )
                    logger.debug(
                        f"{cmd_topic} [{td.tasmota_config.device_name}] -> published {to_send_value=} -> {published_success=}"
                    )

                    if not published_success:
                        warn_logger.warning(f"{td.tasmota_config.topic} {cmd}: not published, skipping")
                        continue

                    answer = _wait_for_command_answer(
                        msg_received_cond, received, cmd, time.monotonic() + command_timeout_s
                    )
                finally:
                    mq.remove_message_callback(sub=result_topic)
                    mq.remove_message_callback(sub=cmd_res_topic)

                if answer is None:
                    warn_logger.warning(f"{td.tasmota_config.topic} {cmd}: no matching answer in {command_timeout_s}s")
                    continue

                status, answer_key, answer_value = answer
                if status == "unknown":
                    warn_logger.warning(f"{td.tasmota_config.topic} {cmd}: command unknown to device")
                    responded.add(cmd.upper())
                    continue

                try:
                    match cmd.upper():
                        case "RULE1":
                            td.tasmota_rule1 = TasmotaRule(**answer_value)
                        case "RULE2":
                            td.tasmota_rule2 = TasmotaRule(**answer_value)
                        case "RULE3":
                            td.tasmota_rule3 = TasmotaRule(**answer_value)
                        case "TIMEZONE" | "LATITUDE" | "LONGITUDE" | "TIMEDST" | "TIMESTD":
                            tzconfig.pop(answer_key.lower(), None)
                            tzconfig[answer_key] = answer_value
                        case "TELEPERIOD":
                            td.tasmota_config.teleperiod = answer_value
                        case "POWERDELTA1":
                            td.tasmota_config.powerdelta1 = answer_value
                        case "SETOPTION4":
                            td.tasmota_config.setoption4 = answer_value
                        case "TIMER1":
                            td.tasmota_config.timer1 = TasmotaTimerConfig(**answer_value)
                        case "TIMER2":
                            td.tasmota_config.timer2 = TasmotaTimerConfig(**answer_value)
                        case "TIMER3":
                            td.tasmota_config.timer3 = TasmotaTimerConfig(**answer_value)
                        case "TIMER4":
                            td.tasmota_config.timer4 = TasmotaTimerConfig(**answer_value)
                        case "OTAURL":
                            td.tasmota_config.otaurl = answer_value
                except Exception as e:
                    warn_logger.warning(f"{td.tasmota_config.topic} {cmd}: unusable answer {answer_value!r}: {e}")
                    continue

                responded.add(cmd.upper())

            # logger.debug(f"tzconfig:{get_pretty_dict_json(tzconfig)}")
            if len(tzconfig) > 0:
                logger.debug("OLD TZ CONFIG:")
                if td.tasmota_config.timezoneconfig:
                    logger.debug(td.tasmota_config.timezoneconfig.model_dump())
                else:
                    logger.debug("NONE")

                try:
                    td.tasmota_config.timezoneconfig = TasmotaTimezoneConfig(**tzconfig)
                except Exception as e:
                    warn_logger.warning(f"{td.tasmota_config.topic}: unusable timezone answers {tzconfig!r}: {e}")
                    responded.difference_update({"TIMEZONE", "LATITUDE", "LONGITUDE", "TIMEDST", "TIMESTD"})
                else:
                    logger.debug("NEW TZ CONFIG:")
                    logger.debug(td.tasmota_config.timezoneconfig.model_dump())

            # logger.debug(get_pretty_dict_jsonnosort(td.model_dump(mode="python", exclude_none=False, exclude_defaults=False, by_alias=False)))

        mq.disconnect()

        return tasmotas

    def ensure_freshest_firmware(
        self, online_tasmotas: List[TasmotaDevice], dry_run: bool = False
    ) -> List[TasmotaDevice]:
        """Check for firmware updates and trigger them if available.

        Args:
            online_tasmotas: Devices assumed to be online.
            dry_run: If True, only log what would be done without triggering upgrades.

        Returns:
            list[TasmotaDevice]: Devices after potentially triggering upgrades.
        """
        logger = self.__class__.logger
        online_tasmotas = self.send_cmds_to_online_tasmotas(online_tasmotas, ["OTAURL"], noisy=False)

        # Group devices by OTA base URL to avoid redundant fetches
        ota_groups: Dict[str, List[TasmotaDevice]] = {}
        for td in online_tasmotas:
            if not td.tasmota_config or not td.tasmota_config.otaurl:
                continue

            ota_url_str = str(td.tasmota_config.otaurl)
            # Remove filename from URL to get index page
            if "/" in ota_url_str:
                base_url = ota_url_str.rsplit("/", 1)[0] + "/"
            else:
                base_url = ota_url_str

            if base_url not in ota_groups:
                ota_groups[base_url] = []
            ota_groups[base_url].append(td)

        for base_url, devices in ota_groups.items():
            logger.info(f"Checking for updates at {base_url}")
            try:
                try:
                    response = requests.get(
                        base_url,
                        timeout=10,
                        headers={"User-Agent": f"MQTTCommander/{__version__}"},
                    )
                    response.raise_for_status()
                except requests.exceptions.RequestException as e:
                    logger.warning(f"Could not fetch index page {base_url}: {e}")
                    continue
                index_content = response.text

                # Parse version from index page
                # Expected format: "Release binaries for Tasmota firmware {MAJOR}.{MINOR}.{SUB} {RELEASENAME} on {DEVICE_TYPE}"
                # We'll use a regex to find the version
                version_match = re.search(r"Release binaries for Tasmota firmware (\d+\.\d+\.\d+)", index_content)
                if not version_match:
                    logger.warning(f"Could not find version info on index page {base_url}")
                    continue

                latest_version = version_match.group(1)
                logger.info(f"Latest version at {base_url} is {latest_version}")

                to_upgrade: List[TasmotaDevice] = []
                for td in devices:
                    assert td.tasmota_config is not None
                    current_version = td.tasmota_config.software_version or "0.0.0"
                    if compare_tasmota_versions(current_version, latest_version) < 0:
                        logger.info(
                            f"Upgrading {td.tasmota_config.device_name} from {current_version} to {latest_version}"
                        )
                        to_upgrade.append(td)
                    else:
                        logger.info(f"Device {td.tasmota_config.device_name} is up to date ({current_version})")

                if to_upgrade:
                    # Trigger upgrade: Upgrade 1
                    if dry_run:
                        logger.info(f"Would upgrade {len(to_upgrade)} devices to latest firmware (dry_run==True)")
                    else:
                        self.send_cmds_to_online_tasmotas(
                            to_upgrade, to_be_used_commands=["Upgrade"], values_to_send=[["1"] for _ in to_upgrade]
                        )

            except Exception as e:
                logger.error(f"Failed to check/trigger upgrade for {base_url}: {e}")

        return online_tasmotas

    def ensure_correct_timezone_settings_for_tasmotas(
        self, online_tasmotas: List[TasmotaDevice], timezoneconfig: Optional[TasmotaTimezoneConfig] = None
    ) -> List[TasmotaDevice]:
        """Ensure timezone-related settings are aligned on online devices.

        Only devices whose known timezone differs from ``timezoneconfig.timezone`` are sent the
        configuration via `send_cmds_to_online_tasmotas`.

        Args:
            online_tasmotas: Devices assumed to be online.
            timezoneconfig: Desired timezone configuration; defaults to project standard.

        Returns:
            list[TasmotaDevice]: The devices the update was sent to; empty if none needed it (then
            nothing is sent). Devices with unknown timezone are skipped.
        """
        logger = self.__class__.logger
        timezoneconfig = timezoneconfig or TasmotaTimezoneConfig(
            latitude=53.6437753,
            longitude=9.8940783,
            timedst=TasmotaTimeZoneDSTSTD.from_tasmota_command_string("0,0,3,1,1,120"),
            timestd=TasmotaTimeZoneDSTSTD.from_tasmota_command_string("0,0,10,1,1,60"),
            timezone=99,
        )

        target_timezone = timezoneconfig.timezone
        values: List[str | float | dict | int] | None = timezoneconfig.as_tasmota_command_list()

        to_be_sent_commands: List[str] = ["Latitude", "Longitude", "TimeDST", "TimeSTD", "TimeZone"]
        to_be_updated_tasmotas: List[TasmotaDevice] = []
        values_to_send: list[list[str | float | dict | int] | None] = []

        for tdo in online_tasmotas:
            if tdo.tasmota_config is None or not tdo.is_online():
                continue

            tzc = tdo.tasmota_config.timezoneconfig
            if tzc is None or tzc.timezone is None:
                logger.debug(f"TIMEZONE unknown for {tdo.tasmota_config.topic}, not touching it")
                continue

            if str(tzc.timezone) != str(target_timezone):
                logger.debug(
                    f"TIMEZONE is off for {tdo.tasmota_config.device_name} -> {tdo.tasmota_config.topic} -> TIMEZONE={tzc.timezone} (want {target_timezone})"
                )
                to_be_updated_tasmotas.append(tdo)
                values_to_send.append(values)

        if not to_be_updated_tasmotas:
            return []

        self.send_cmds_to_online_tasmotas(
            tasmotas=to_be_updated_tasmotas, to_be_used_commands=to_be_sent_commands, values_to_send=values_to_send
        )
        return to_be_updated_tasmotas

    def update_online_tasmotas(self, tasmotas: List[TasmotaDevice]) -> List[TasmotaDevice]:
        """Query a set of devices and return only those that are online with fresh data.

        Args:
            tasmotas: Devices to check.

        Returns:
            list[TasmotaDevice]: Online devices with updated fields.
        """
        logger = self.__class__.logger

        tasmota_online: List[TasmotaDevice] = []

        for tdo in tasmotas:
            if not tdo.is_online():
                continue

        for num, tdo in enumerate(tasmotas, start=1):
            assert tdo.tasmota_config is not None

            if not tdo.is_online():
                logger.debug(
                    f"[{num}]*OFFLINE* {tdo.tasmota_config.topic} -> {tdo.tasmota_config.topic} -> LWT={tdo.lwt_current_value}"
                )
            else:
                logger.debug(
                    f"[{num}]*ONLINE* {tdo.tasmota_config.device_name} -> {tdo.tasmota_config.topic} -> LWT={tdo.lwt_current_value}"
                )
                tasmota_online.append(tdo)

        tasmota_online = self.send_cmds_to_online_tasmotas(
            tasmotas=tasmota_online,
            to_be_used_commands=None,  # nimmt dann die default status-commands...
            values_to_send=None,  # sendet dann empty command -> returned nur den status
        )

        return tasmota_online

    def read_tasmotas_from_file_update_save_to_file(
        self,
        tasmota_json_dir: Path | None = None,
        timezone: tzinfo = pytz.timezone("Europe/Berlin"),
        retained_msgs_receive_grace_ms: int = 2_000,
    ) -> Path | None:
        """Read Tasmota devices from the latest snapshot, update their state, and save.

        Only query commands are sent to the devices. The new snapshot is written into the
        directory the previous one was read from.

        Args:
            tasmota_json_dir: Directory containing Tasmota device snapshots; defaults to
                `default_tasmota_json_dir()`.
            timezone: Timezone for timestamp handling.
            retained_msgs_receive_grace_ms: Time to wait for retained LWT messages in milliseconds.

        Returns:
            Path | None: The file written, or ``None`` if there was no snapshot to start from.
        """
        logger = self.__class__.logger

        tasmota_json_dir = tasmota_json_dir or default_tasmota_json_dir()

        tds: List[TasmotaDevice] | None = read_tasmotas_from_latest_file(
            tasmota_json_dir=tasmota_json_dir, timezone=timezone
        )

        if not tds:
            return None

        tds_dumps: List[str] = [
            get_pretty_dict_json_no_sort(
                td.model_dump(mode="python", exclude_none=False, exclude_defaults=False, by_alias=False)
            )
            for td in tds
        ]

        online_tasmotas: List[TasmotaDevice] = self.filter_online_tasmotas_from_retained(
            all_tasmotas=tds,
            update_lwt_current_value=True,
            retained_msgs_receive_grace_ms=retained_msgs_receive_grace_ms,
        )

        updated_tasmotas: List[TasmotaDevice] = self.update_online_tasmotas(
            tasmotas=online_tasmotas
        )  # das update_online_tasmots macht AUCH ein inline update -> tds[X] wird aktualisiert...

        latest_file = _latest_snapshot_file(tasmota_json_dir)
        now = datetime.now(tz=timezone)
        fallback_ts = _file_mtime(latest_file, timezone) if latest_file else now
        for td in tds:
            self._mark_query_state(td, previous=td, now=now, fallback_last_queried=fallback_ts, always_stale=True)

        for index, td in enumerate(tds):
            mydump: str = get_pretty_dict_json_no_sort(
                td.model_dump(mode="python", exclude_none=False, exclude_defaults=False, by_alias=False)
            )
            previous_data: str = tds_dumps[index]

            diff_str: StringIO = StringIO()
            changecount: int = 0
            for l in difflib.unified_diff(
                previous_data.splitlines(keepends=True),
                mydump.splitlines(keepends=True),
                fromfile=f"PREVIOUS",
                tofile=f"UPDATED",
            ):
                diff_str.write(l)
                changecount += 1

            assert td.tasmota_config is not None
            if changecount > 0:
                logger.debug(
                    f"{td.tasmota_config.topic} -> [{changecount=}]\n{textwrap.indent(diff_str.getvalue(), "\t")}"
                )
            else:
                logger.debug(f"{td.tasmota_config.topic} -> NOTHING CHANGED.")

        return write_tasmota_devices_file(tasmotas=tds, tasmota_json_dir=tasmota_json_dir, timezone=timezone)

    def snapshot_tasmotas(
        self,
        tasmota_json_dir: Path | None = None,
        timezone: tzinfo = pytz.timezone("Europe/Berlin"),
        retained_msgs_receive_grace_ms: int = 2_000,
        from_latest_file: bool = False,
        noisy: bool = False,
        noisy_lowerlevel: bool = False,
        carry_over: bool = True,
    ) -> tuple[Path, List[TasmotaDevice]] | None:
        """Write a fresh snapshot of all Tasmota devices including their rules and timers.

        Read-only with respect to device configuration: the devices only receive query commands
        (see `update_online_tasmotas`). Data that could not be read from a device in this run is
        carried over and the entry marked ``stale``:

        - default mode: from the latest previous snapshot in the directory (matched by topic, then
          MAC), unless ``carry_over`` is False; an unreadable previous file only logs a warning.
        - ``from_latest_file``: the entries of that file are kept as they are.

        A device counts as refreshed if it answered all three Rule queries; fields whose query went
        unanswered (offline, timeout, unknown command) are carried over individually.

        Args:
            tasmota_json_dir: Target directory (and, with ``from_latest_file``, source directory);
                defaults to `default_tasmota_json_dir()`.
            timezone: Timezone used for the snapshot filename.
            retained_msgs_receive_grace_ms: Time to wait for retained messages in milliseconds.
            from_latest_file: Start from the latest snapshot file instead of fresh discovery.
            noisy: Enable high-level debug logging.
            noisy_lowerlevel: Enable lower-level debug logging when reading retained.
            carry_over: Default mode only: carry over unrefreshed data from the previous snapshot.

        Returns:
            tuple[Path, list[TasmotaDevice]] | None: Written file and the devices in it, or ``None``
            if ``from_latest_file`` was requested but no snapshot exists.
        """
        tasmota_json_dir = tasmota_json_dir or default_tasmota_json_dir()

        if from_latest_file:
            fp = self.read_tasmotas_from_file_update_save_to_file(
                tasmota_json_dir=tasmota_json_dir,
                timezone=timezone,
                retained_msgs_receive_grace_ms=retained_msgs_receive_grace_ms,
            )
            if fp is None:
                return None
            tds = read_tasmotas_from_latest_file(tasmota_json_dir=tasmota_json_dir, timezone=timezone) or []
            return fp, tds

        tds = self.get_all_tasmota_devices_from_retained(
            retained_msgs_receive_grace_ms=retained_msgs_receive_grace_ms,
            noisy=noisy,
            noisy_lowerlevel=noisy_lowerlevel,
        )
        previous = _read_previous_snapshot(tasmota_json_dir, timezone) if carry_over else None
        online = [td for td in tds if td.tasmota_config is not None and td.is_online()]
        self.update_online_tasmotas(tasmotas=online)  # updates the objects in tds inline

        now = datetime.now(tz=timezone)
        for td in tds:
            prev_td = _match_previous(td, previous[0]) if previous else None
            self._mark_query_state(
                td, previous=prev_td, now=now, fallback_last_queried=previous[1] if previous else now
            )

        fp = write_tasmota_devices_file(tasmotas=tds, tasmota_json_dir=tasmota_json_dir, noisy=noisy, timezone=timezone)
        return fp, tds

    def _mark_query_state(
        self,
        td: TasmotaDevice,
        previous: TasmotaDevice | None,
        now: datetime,
        fallback_last_queried: datetime,
        always_stale: bool = False,
    ) -> None:
        """Carry over unanswered fields and set ``last_queried``/``stale`` after a query round.

        Args:
            td: Device to update in place.
            previous: Earlier entry to take unanswered fields from (``td`` itself for in-place files).
            now: Timestamp for freshly refreshed devices.
            fallback_last_queried: ``last_queried`` for carried data whose source has none.
            always_stale: Mark unrefreshed devices stale even if nothing was carried.
        """
        topic = td.tasmota_config.topic if td.tasmota_config else None
        responded = self.responded_commands.get(str(topic), set())
        refreshed = {"RULE1", "RULE2", "RULE3"} <= responded
        carried = carry_over_queried_data(td, previous, responded) if previous is not None else False

        if carried or (always_stale and not refreshed):
            td.stale = True
            td.last_queried = (previous.last_queried if previous else None) or td.last_queried or fallback_last_queried
        elif refreshed:
            td.stale = False
            td.last_queried = now

    def get_all_tasmota_devices_from_retained(
        self,
        topics: List[str] | None = None,
        retained_msgs_receive_grace_ms: int = 2_000,
        noisy: bool = False,
        noisy_lowerlevel: bool = False,
    ) -> list[TasmotaDevice]:
        """Build a device list from retained discovery and LWT messages.

        Args:
            topics: Topic filters to use for discovery; defaults to `TASMOTA_DEFAULT_TOPICS`.
            retained_msgs_receive_grace_ms: Time to wait for retained messages in milliseconds.
            noisy: Enable high-level debug logging.
            noisy_lowerlevel: Enable lower-level debug logging when reading retained.

        Returns:
            list[TasmotaDevice]: Aggregated device models.
        """
        logger = self.__class__.logger
        logger = logger.bind(skiplog=not noisy)

        topics = topics or TASMOTA_DEFAULT_TOPICS
        ret: list[TasmotaDevice] = []

        msgs: list[MWMqttMessage] | None = self.get_all_retained_msgs(
            topics=topics,
            retained_msgs_receive_grace_ms=retained_msgs_receive_grace_ms,
            rettype="json",
            noisy=noisy_lowerlevel,
            fallback_rettype="str_raw",
        )

        tdlookup: dict[str, TasmotaDevice] = {}
        td: TasmotaDevice | None

        if msgs:
            # first run for discovery...
            for num, msg in enumerate(msgs, start=1):
                if noisy:
                    logger.debug(f"DIS [{num:03}] {msg.topic}\t[{type(msg.value)=}] {msg.value}")

                if msg.topic.startswith(TASMOTA_DISCOVERY_TOPIC_BEGIN):
                    maclookupkey: str = msg.topic[0 : msg.topic.rfind("/")]
                    maclookupkey = maclookupkey[maclookupkey.rfind("/") + 1 :]

                    td = tdlookup.get(maclookupkey)
                    if noisy:
                        logger.debug(f"LOOKUP [{msg.topic}] for {maclookupkey} GOT: {td=}")
                    if td is None:
                        td = TasmotaDevice()
                        tdlookup[maclookupkey] = td
                        ret.append(td)

                    if msg.topic.endswith("config"):
                        assert isinstance(msg.value, dict)
                        td.tasmota_config = TasmotaDeviceConfig(**msg.value)
                        if noisy:
                            logger.debug(
                                get_pretty_dict_json_no_sort(
                                    td.model_dump(
                                        mode="python", exclude_none=False, exclude_defaults=False, by_alias=False
                                    )
                                )
                            )

                        assert td.tasmota_config.topic
                        tdlookup[td.tasmota_config.topic] = td
                    elif msg.topic.endswith("sensors"):
                        assert isinstance(msg.value, dict)
                        td.tasmota_sensors = TasmotaDeviceSensors(**msg.value)
                        if noisy:
                            logger.debug(
                                get_pretty_dict_json_no_sort(
                                    td.model_dump(
                                        mode="python", exclude_none=False, exclude_defaults=False, by_alias=False
                                    )
                                )
                            )

            # second run for LWT status
            for num, msg in enumerate(msgs, start=1):
                if noisy:
                    logger.debug(f"LWT [{num:03}] {msg.topic}\t[{type(msg.value)=}] {msg.value}")

                if msg.topic.startswith(TASMOTA_LWT_TOPIC_BEGIN) and msg.topic.endswith(TASMOTA_LWT_TOPIC_END):
                    mytopic: str = msg.topic.split("/")[1]

                    td = tdlookup.get(mytopic)
                    if noisy:
                        logger.debug(f"LOOKUP [{msg.topic}] for {mytopic} GOT: {td=}")

                    if td is None:
                        td = TasmotaDevice()
                        td.tasmota_config = TasmotaDeviceConfig()  # type: ignore
                        td.tasmota_config.topic = mytopic

                        tdlookup[mytopic] = td
                        ret.append(td)

                    td.lwt_current_value = msg.value  # type: ignore

        return ret

    def filter_online_tasmotas_from_retained(
        self,
        all_tasmotas: List[TasmotaDevice],
        update_lwt_current_value: bool = True,
        retained_msgs_receive_grace_ms: int = 2_000,
    ) -> List[TasmotaDevice]:
        """Return only those devices from the list that are currently online.

        Args:
            all_tasmotas: Devices to filter.
            update_lwt_current_value: If True, update objects' LWT with current retained values.
            retained_msgs_receive_grace_ms: Time to wait for retained messages in milliseconds.

        Returns:
            list[TasmotaDevice]: Online devices.
        """
        logger = self.__class__.logger

        all_online_tasmotas: List[TasmotaDevice] = self.get_all_tasmota_devices_from_retained(
            retained_msgs_receive_grace_ms=retained_msgs_receive_grace_ms
        )

        online_topics: Dict[str, Literal["Online", "Offline"] | None] = {}

        ret: List[TasmotaDevice] = []
        for tdo in all_online_tasmotas:
            assert tdo.tasmota_config is not None

            if tdo.is_online():
                online_topics[tdo.tasmota_config.topic] = tdo.lwt_current_value  # type: ignore
                logger.debug(f"ONLINE: {tdo.tasmota_config.topic}")
            else:
                logger.debug(f"OFFLINE: {tdo.tasmota_config.topic}")

        for tdo in all_tasmotas:
            assert tdo.tasmota_config is not None

            if tdo.tasmota_config.topic in online_topics:
                if update_lwt_current_value:
                    tdo.lwt_current_value = online_topics[tdo.tasmota_config.topic]
                ret.append(tdo)

        # online_tasmotas: List[TasmotaDevice] = update_online_tasmotas(tasmotas=all_tasmotas)  # also does updates INLINE !!!

        return ret


def _wait_for_command_answer(
    cond: threading.Condition, received: List[MWMqttMessage], cmd: str, deadline: float
) -> tuple[Literal["ok", "unknown"], str, Any] | None:
    """Wait until one of the collected messages answers a command.

    Args:
        cond: Condition notified whenever ``received`` grows.
        received: Messages collected so far (appended to under ``cond``).
        cmd: Command name as sent, e.g. ``RULE1``.
        deadline: ``time.monotonic()`` value after which to give up.

    Returns:
        tuple | None: ``("ok", key, value)`` for the first dict message carrying the command's key
        (case-insensitive), ``("unknown", "", None)`` for ``{"Command": "Unknown"}``, or ``None``
        if nothing matched before the deadline.
    """
    idx = 0
    with cond:
        while True:
            while idx < len(received):
                value = received[idx].value
                idx += 1
                if not isinstance(value, dict):
                    continue
                for key, val in value.items():
                    if isinstance(key, str) and key.lower() == cmd.lower():
                        return "ok", key, val
                if str(value.get("Command", "")).lower() == "unknown":
                    return "unknown", "", None
                if cmd.upper() not in _KNOWN_QUERY_COMMANDS:
                    return "ok", cmd, value
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            cond.wait(timeout=remaining)


_QUERY_FIELDS: List[tuple[tuple[str, ...], str, str]] = [
    (("RULE1",), "device", "tasmota_rule1"),
    (("RULE2",), "device", "tasmota_rule2"),
    (("RULE3",), "device", "tasmota_rule3"),
    (("TIMEZONE", "LATITUDE", "LONGITUDE", "TIMEDST", "TIMESTD"), "config", "timezoneconfig"),
    (("TELEPERIOD",), "config", "teleperiod"),
    (("POWERDELTA1",), "config", "powerdelta1"),
    (("SETOPTION4",), "config", "setoption4"),
    (("TIMER1",), "config", "timer1"),
    (("TIMER2",), "config", "timer2"),
    (("TIMER3",), "config", "timer3"),
    (("TIMER4",), "config", "timer4"),
    (("OTAURL",), "config", "otaurl"),
]


def carry_over_queried_data(target: TasmotaDevice, previous: TasmotaDevice, responded: Set[str]) -> bool:
    """Copy fields filled by live queries from ``previous`` where the query went unanswered.

    Args:
        target: Device entry to update in place.
        previous: Earlier entry of the same device; may be ``target`` itself.
        responded: Upper-case command names the device answered in this run.

    Returns:
        bool: True if at least one field with data was carried over.
    """
    carried = False
    for cmds, scope, attr in _QUERY_FIELDS:
        if all(c in responded for c in cmds):
            continue
        src = previous if scope == "device" else previous.tasmota_config
        dst = target if scope == "device" else target.tasmota_config
        if src is None or dst is None:
            continue
        value = getattr(src, attr)
        if value is None:
            continue
        if src is not dst:
            setattr(dst, attr, copy.deepcopy(value))
        carried = True
    return carried


def _file_mtime(fp: Path, timezone: tzinfo) -> datetime:
    return datetime.fromtimestamp(os.stat(fp).st_mtime, tz=timezone)


def _latest_snapshot_file(tasmota_json_dir: Path) -> Path | None:
    if not tasmota_json_dir.exists():
        return None
    files = list(tasmota_json_dir.glob("tasmota_devices_*json"))
    return max(files, key=lambda p: os.stat(p).st_mtime) if files else None


def _read_previous_snapshot(tasmota_json_dir: Path, timezone: tzinfo) -> tuple[List[TasmotaDevice], datetime] | None:
    """Read the latest snapshot for carry-over; problems are logged, never raised."""
    fp = _latest_snapshot_file(tasmota_json_dir)
    if fp is None:
        return None
    try:
        data = json.loads(fp.read_text())
        if not isinstance(data, list):
            raise ValueError("top level is not a list")
        return [TasmotaDevice(**d) for d in data], _file_mtime(fp, timezone)
    except Exception as e:
        glogger.warning(f"Previous snapshot {fp} unreadable, continuing without carry-over: {e}")
        return None


def _match_previous(td: TasmotaDevice, previous: List[TasmotaDevice]) -> TasmotaDevice | None:
    """Find the entry of ``td`` in ``previous`` by topic, falling back to MAC."""
    if td.tasmota_config is None:
        return None
    topic, mac = td.tasmota_config.topic, td.tasmota_config.mac
    if topic:
        for p in previous:
            if p.tasmota_config and p.tasmota_config.topic == topic:
                return p
    if mac:
        for p in previous:
            if p.tasmota_config and p.tasmota_config.mac == mac:
                return p
    return None


def default_tasmota_json_dir() -> Path:
    """Return the default snapshot directory shared by reading and writing.

    A repository checkout (``pyproject.toml`` next to the package, also true for editable
    installs) uses the package-adjacent ``tasmotas`` directory, an installed package uses
    ``~/.tasmotacommander/tasmotas``.

    Returns:
        Path: The directory; it is not created here.
    """
    package_dir: Path = Path(__file__).parent.resolve()
    if (package_dir.parent / "pyproject.toml").exists():
        return package_dir / "tasmotas"
    return Path.home() / ".tasmotacommander" / "tasmotas"


def write_tasmota_devices_file(
    tasmotas: List[TasmotaDevice],
    fp: Path | None = None,
    noisy: bool = False,
    timezone: tzinfo = pytz.timezone("Europe/Berlin"),
    tasmota_json_dir: Path | None = None,
) -> Path:
    """Write discovered devices to a timestamped JSON file.

    Args:
        tasmotas: Devices to serialize.
        fp: Optional explicit file path; takes precedence over ``tasmota_json_dir``.
        noisy: Whether to log the generated JSON for each device.
        timezone: Timezone used to build the timestamped filename.
        tasmota_json_dir: Target directory for a timestamped file; defaults to
            `default_tasmota_json_dir()`. Created if missing.

    Returns:
        Path: The file path written.
    """
    logger = glogger.bind(skiplog=not noisy)
    if fp is None:
        target_dir = tasmota_json_dir or default_tasmota_json_dir()
        target_dir.mkdir(parents=True, exist_ok=True)

        now: datetime = datetime.now(tz=timezone)
        fp = Path(target_dir, f"tasmota_devices_{now:%d-%m-%Y_%H%M%S}.json")

    with open(fp, "w") as fout:
        fout.write("[\n")

        for num, tasmota in enumerate(tasmotas, start=1):
            if num > 1:
                fout.write(",\n")

            outs: str = get_pretty_dict_json_no_sort(
                tasmota.model_dump(mode="python", exclude_none=False, exclude_defaults=False, by_alias=False)
            )

            if noisy:
                logger.debug(f"[{num}]\n{outs}")

            fout.write(outs)

        fout.write("\n]\n")
        fout.flush()

    logger.info(f"TASMOTA DEVICES WRITTEN TO: {fp.resolve()}")

    return fp


def read_tasmotas_from_latest_file(
    tasmota_json_dir: Path | None = None, timezone: tzinfo = pytz.timezone("Europe/Berlin"), noisy: bool = False
) -> Optional[List[TasmotaDevice]]:
    """Read the most recent tasmota devices JSON file.

    Args:
        tasmota_json_dir: Directory containing JSON snapshots; defaults to `default_tasmota_json_dir()`.
        timezone: Timezone for pretty timestamp display.
        noisy: If True, log discovered files with their timestamps.

    Returns:
        Optional[List[TasmotaDevice]]: Parsed devices or ``None`` if no file is found.
    """
    logger = glogger.bind(skiplog=not noisy)

    if tasmota_json_dir is None:
        tasmota_json_dir = default_tasmota_json_dir()

    if not tasmota_json_dir.exists():
        tasmota_json_dir.mkdir(parents=True)

    jsonfiles: List[Path] = [fm for fm in tasmota_json_dir.glob("tasmota_devices_*json")]
    jsonfiles = sorted(jsonfiles, key=lambda p: os.stat(p).st_mtime, reverse=True)

    for f in jsonfiles:
        dateme: datetime = datetime.fromtimestamp(os.stat(f).st_mtime, tz=timezone)
        logger.debug(f"{f.absolute()} -> {dateme}")

        json_data: List[Dict] | Dict | None = None
        with open(f) as fin:
            json_data = json.load(fin)

        if json_data and type(json_data) is list:
            ret: List[TasmotaDevice] = []
            for td_dict in json_data:
                tdm: TasmotaDevice = TasmotaDevice(**td_dict)
                ret.append(tdm)
            return ret
    return None
