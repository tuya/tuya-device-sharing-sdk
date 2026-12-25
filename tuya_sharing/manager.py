from __future__ import annotations

from typing import Any, Literal, Optional

from .customerapi import CustomerApi, CustomerTokenInfo, SharingTokenListener
from .device import DeviceRepository, CustomerDevice
from .home import HomeRepository, SmartLifeHome, SmartLifeRoom
from .scenes import SceneRepository
from .user import UserRepository
from .strategy import strategy

from abc import ABCMeta, abstractmethod
from .customerlogging import logger
from .mq import SharingMQ
import time
from threading import Event, Lock
import json

PROTOCOL_DEVICE_REPORT = 4
PROTOCOL_OTHER = 20
BIZCODE_ONLINE = "online"
BIZCODE_OFFLINE = "offline"
BIZCODE_NAME_UPDATE = "nameUpdate"
BIZCODE_DPNAME_UPDATE = "dpNameUpdate"
BIZCODE_BIND_USER = "bindUser"
BIZCODE_DELETE = "delete"


class Manager:
    def __init__(
        self,
        client_id: str,
        user_code: str,
        terminal_id: str,
        end_point: str,
        token_response: dict[str, Any] = None,
        listener: SharingTokenListener = None,
    ) -> None:
        self.terminal_id = terminal_id
        self.customer_api = CustomerApi(
            CustomerTokenInfo(token_response),
            client_id,
            user_code,
            end_point,
            listener,
        )
        self.device_map: dict[str, CustomerDevice] = {}
        self.user_homes: list[SmartLifeHome] = []
        self.home_repository = HomeRepository(self.customer_api)
        self.device_repository = DeviceRepository(self.customer_api)
        self.device_listeners: set[SharingDeviceListener] = set()

        self._availability_lock = Lock()
        self._pending_availability: dict[str, set[str]] = {}
        self.mq = None
        self.scene_repository = SceneRepository(self.customer_api)
        self.user_repository = UserRepository(self.customer_api)

    def update_device_cache(self):
        self.device_map.clear()
        homes = self.home_repository.query_homes()
        self.user_homes = homes

        for home in homes:
            devices_by_home = self.device_repository.query_devices_by_home(home.id)
            for device in devices_by_home:
                self.device_map[device.id] = device

    def report_version(
        self, ha_version: str, integration_version: str, sdk_version: str
    ):
        logger.debug(
            f"report version ha_version={ha_version},integration_version={integration_version},sdk_version={sdk_version}"
        )
        self.user_repository.user_version_report(
            ha_version, integration_version, sdk_version
        )

    def _update_device_list_info_cache(self, ids: list[str]):
        devices = self.device_repository.query_devices_by_ids(ids)
        for device in devices:
            self.device_map[device.id] = device

    def refresh_mq(self):
        if self.mq is not None:
            self.mq.stop()
            self.mq = None

        home_ids = [home.id for home in self.user_homes]
        device = [
            device
            for device in self.device_map.values()
            if hasattr(device, "id") and getattr(device, "set_up", False)
        ]

        sharing_mq = SharingMQ(self.customer_api, home_ids, device)
        sharing_mq.on_renew = self._refresh_availability
        sharing_mq.add_message_listener(self.on_message)
        self.mq = sharing_mq
        sharing_mq.start()

    def _refresh_availability(self, mq: SharingMQ, cancelled: Event):
        """Recover offline devices whose MQTT online event was missed."""
        with self._availability_lock:
            if cancelled.is_set():
                return
            offline = {
                device.id: device
                for device in mq.device
                if not device.online and self.device_map.get(device.id) is device
            }
            # Record the fields updated by MQTT while the request is in flight.
            pending = {device_id: set() for device_id in offline}
            self._pending_availability = pending

        try:
            self._query_availability(mq, cancelled, offline, pending)
        except Exception:
            logger.exception("Failed to refresh device availability")
        finally:
            with self._availability_lock:
                pending.clear()

    def _query_availability(
        self,
        mq: SharingMQ,
        cancelled: Event,
        offline: dict[str, CustomerDevice],
        pending: dict[str, set[str]],
    ) -> None:
        for home_id in mq.owner_ids:
            if not pending or cancelled.is_set():
                return
            # Use the same home snapshot as startup, without per-device requests.
            try:
                snapshots = self.device_repository.query_devices_by_home(
                    home_id, include_metadata=False
                )
            except Exception:
                logger.exception("Failed to refresh home device availability")
                continue
            for snapshot in snapshots:
                if getattr(snapshot, "online", None) is not True:
                    continue
                with self._availability_lock:
                    if cancelled.is_set():
                        return
                    reported = pending.pop(snapshot.id, None)
                    if reported is None:
                        continue
                    device = offline[snapshot.id]
                    if self.device_map.get(snapshot.id) is not device:
                        continue
                    for code, value in snapshot.status.items():
                        if code not in reported:
                            device.status[code] = value
                    device.online = True
                self.__update_device(device)

    def send_commands(self, device_id: str, commands: list[dict[str, Any]]):
        return self.device_repository.send_commands(device_id, commands)

    def query_room_by_device(self, device_id: str) -> Optional[SmartLifeRoom]:
        return self.home_repository.query_room_by_device(device_id)

    def get_device_stream_allocate(
        self, device_id: str, stream_type: Literal["flv", "hls", "rtmp", "rtsp"]
    ) -> Optional[str]:
        """Get the live streaming address by device ID and the video type.

        These live streaming video protocol types are available: RTSP, HLS, FLV, and RTMP.

        Args:
          device_id(str): device id
          stream_type(str): type of stream

        Returns:
            None or URL to the requested stream
        """
        response = self.customer_api.post(
            f"/v1.0/m/ipc/{device_id}/stream/actions/allocate",
            None,
            {"type": stream_type},
        )
        if response["success"]:
            return response["result"]["url"]
        return None

    def query_scenes(self) -> list:
        """Query home scenes."""
        home_ids = [home.id for home in self.user_homes]
        return self.scene_repository.query_scenes(home_ids)

    def trigger_scene(self, home_id: str, scene_id: str):
        """Trigger home scene"""
        self.scene_repository.trigger_scene(home_id, scene_id)

    def on_message(self, msg: dict):
        logger.debug(f"mq receive-> {msg}")

        try:
            protocol = msg.get("protocol", 0)
            data = msg.get("data", {})

            if protocol == PROTOCOL_DEVICE_REPORT:
                self._on_device_report(data["devId"], data["status"])
            if protocol == PROTOCOL_OTHER and data["bizCode"] in [
                BIZCODE_DELETE,
                BIZCODE_BIND_USER,
                BIZCODE_DPNAME_UPDATE,
                BIZCODE_NAME_UPDATE,
                BIZCODE_OFFLINE,
                BIZCODE_ONLINE,
            ]:
                self._on_device_other(data["bizData"]["devId"], data["bizCode"], data)
        except Exception as e:
            logger.error("on message error = %s", e)

    def __update_device(
        self,
        device: CustomerDevice,
        updated_status_properties: list[str] | None = None,
        dp_timestamps: dict | None = None,
    ):
        for listener in self.device_listeners:
            listener.update_device(device, updated_status_properties, dp_timestamps)

    def _set_reported_status(self, device: CustomerDevice, code: str, value: Any):
        """Protect even unchanged MQTT values from an older cloud snapshot."""
        with self._availability_lock:
            device.status[code] = value
            if device.id in self._pending_availability:
                self._pending_availability[device.id].add(code)

    def _on_device_report(self, device_id: str, status: list):
        device = self.device_map.get(device_id, None)
        if not device:
            return
        logger.debug(f"mq _on_device_report-> {status}")
        updated_status_properties = []
        dp_timestamps = {}
        value = None
        if device.support_local:
            for item in status:
                # [{'dpId': 1, 't': 1752456620499, 'value': 120}]
                if "dpId" in item and "value" in item:
                    if item["dpId"] not in device.local_strategy:
                        logger.debug(
                            f"mq _on_device_report unknown dpId: {item['dpId']}"
                        )
                        continue
                    dp_id_item = device.local_strategy[item["dpId"]]
                    strategy_name = dp_id_item["value_convert"]
                    config_item = dp_id_item["config_item"]
                    dp_item = (dp_id_item["status_code"], item["value"])
                    logger.debug(
                        f"mq _on_device_report before strategy convert strategy_name={strategy_name},dp_item={dp_item},config_item={config_item}"
                    )
                    code, value = strategy.convert(strategy_name, dp_item, config_item)

                    status_range = device.status_range.get(code, None)
                    if status_range and status_range.type == "Enum":
                        try:
                            range_values = json.loads(status_range.values)
                            if value not in range_values.get("range", []):
                                logger.debug(
                                    f"mq _on_device_report value not in range value={value}"
                                )
                                continue
                        except (json.JSONDecodeError, TypeError) as err:
                            logger.warning(
                                f"mq _on_device_report failed to parse status_range values for {code}: {err}"
                            )

                    logger.debug(
                        f"mq _on_device_report after strategy convert code={code},value={value}"
                    )
                    self._set_reported_status(device, code, value)
                    updated_status_properties.append(code)
                    if t := item.get("t"):
                        dp_timestamps[code] = t
        else:
            for item in status:
                if "code" in item and "value" in item:
                    code = item["code"]
                    value = item["value"]
                    self._set_reported_status(device, code, value)
                    updated_status_properties.append(code)

        self.__update_device(device, updated_status_properties, dp_timestamps)

    def _on_device_other(self, device_id: str, biz_code: str, data: dict[str, Any]):
        logger.debug(f"mq _on_device_other-> {device_id} -- {biz_code}")

        # bind device to user
        if biz_code == BIZCODE_BIND_USER:
            device_ids = [device_id]
            # wait for es sync
            time.sleep(1)

            self._update_device_list_info_cache(device_ids)

            if device_id in self.device_map.keys():
                device = self.device_map.get(device_id)
                self.mq.subscribe_device(device_id, device)
                for listener in self.device_listeners:
                    listener.add_device(device)

        # device status update
        device = self.device_map.get(device_id, None)
        if not device:
            return

        if biz_code in (BIZCODE_ONLINE, BIZCODE_OFFLINE):
            with self._availability_lock:
                self._pending_availability.pop(device_id, None)
                device.online = biz_code == BIZCODE_ONLINE
            self.__update_device(device)
        elif biz_code == BIZCODE_NAME_UPDATE:
            device.name = data["bizData"]["name"]
            self.__update_device(device)
        elif biz_code == BIZCODE_DPNAME_UPDATE:
            pass
        elif biz_code == BIZCODE_DELETE:
            with self._availability_lock:
                self._pending_availability.pop(device_id, None)
                del self.device_map[device_id]
            self.mq.un_subscribe_device(device_id, device.support_local)
            for listener in self.device_listeners:
                listener.remove_device(device.id)

    def add_device_listener(self, listener: SharingDeviceListener):
        """Add device listener."""
        self.device_listeners.add(listener)

    def remove_device_listener(self, listener: SharingDeviceListener):
        """Remove device listener."""
        self.device_listeners.remove(listener)

    def unload(self):
        self.user_repository.unload(self.terminal_id)


class SharingDeviceListener(metaclass=ABCMeta):
    """Sharing device listener."""

    @abstractmethod
    def update_device(
        self,
        device: CustomerDevice,
        updated_status_properties: list[str] | None = None,
        dp_timestamps: dict | None = None,
    ) -> None:
        """Update device info.

        Args:
            device(CustomerDevice): updated device info
        """
        pass

    @abstractmethod
    def add_device(self, device: CustomerDevice):
        """Device Added.

        Args:
            device(CustomerDevice): Device added
        """
        pass

    @abstractmethod
    def remove_device(self, device_id: str):
        """Device removed.

        Args:
            device_id(str): device's id which removed
        """
        pass
