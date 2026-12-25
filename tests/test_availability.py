"""Regression tests for a missed MQTT online event."""

import unittest
from unittest.mock import Mock, patch

from tuya_sharing import CustomerDevice, Manager
from tuya_sharing.home import SmartLifeHome
from tuya_sharing.mq import SharingMQ


class TestAvailability(unittest.TestCase):
    def setUp(self):
        self.manager = Manager("client", "user", "terminal", "endpoint", {})
        self.manager.user_homes = [SmartLifeHome("home", "Home")]
        self.device = CustomerDevice(
            id="bulb", online=False, set_up=True, status={"switch_led": True}
        )
        self.manager.device_map[self.device.id] = self.device
        self.listener = Mock()
        self.manager.add_device_listener(self.listener)
        self.bulb = {
            "id": "bulb",
            "online": True,
            "status": [{"code": "switch_led", "value": False}],
        }
        self.snapshot = {"success": True, "result": [self.bulb]}
        self.get = Mock(return_value=self.snapshot)
        self.manager.customer_api.get = self.get

    def renew(self, *, early=False):
        """Run the worker through startup and one scheduled or early reconnect."""
        with patch.object(SharingMQ, "start"):
            self.manager.refresh_mq()
        mq = self.manager.mq
        mq._get_mqtt_config = Mock(return_value=Mock(expire_time=7200))
        mq._start = Mock(return_value=Mock())
        mq._stop_event.wait = Mock()

        def wait(timeout):
            if mq._start.call_count == 1:
                self.get.assert_not_called()
                return early
            mq.stop()
            return False

        mq._wakeup.wait = wait
        mq.run()
        self.assertEqual(mq._start.call_count, 2)

    def during_refresh(self, action):
        """Deliver an event while the cloud response is in flight."""

        def get(*args):
            action()
            return self.snapshot

        self.get.side_effect = get
        self.renew()

    def test_missed_online_event(self):
        self.renew()
        self.get.assert_called_once_with(
            "/v1.0/m/life/ha/home/devices", {"homeId": "home"}
        )
        self.assertIs(self.manager.device_map["bulb"], self.device)
        self.assertTrue(self.device.online)
        self.assertEqual(self.device.status, {"switch_led": False})
        self.listener.update_device.assert_called_once_with(self.device, None, None)

    def test_no_offline_devices(self):
        self.device.online = True
        self.renew()
        self.get.assert_not_called()
        self.listener.update_device.assert_not_called()

    def test_still_offline(self):
        self.bulb["online"] = False
        self.renew()
        self.assertFalse(self.device.online)
        self.assertTrue(self.device.status["switch_led"])
        self.listener.update_device.assert_not_called()

    def test_newer_offline_event_wins(self):
        event = {
            "protocol": 20,
            "data": {"bizCode": "offline", "bizData": {"devId": "bulb"}},
        }
        self.during_refresh(lambda: self.manager.on_message(event))
        self.assertFalse(self.device.online)
        self.assertTrue(self.device.status["switch_led"])
        self.listener.update_device.assert_called_once_with(self.device, None, None)

    def test_early_reconnect_does_not_poll(self):
        self.renew(early=True)
        self.get.assert_not_called()

    def test_failure_does_not_skip_other_homes_or_restart_mqtt(self):
        self.manager.user_homes.append(SmartLifeHome("other", "Other"))
        self.get.side_effect = [TimeoutError(), self.snapshot]
        with self.assertLogs("tuya_sharing", level="ERROR"):
            self.renew()
        self.assertEqual(self.get.call_count, 2)
        self.assertTrue(self.device.online)

    def test_report_during_refresh(self):
        report = {"devId": "bulb", "status": [{"code": "switch_led", "value": True}]}
        self.during_refresh(
            lambda: self.manager.on_message({"protocol": 4, "data": report})
        )
        self.assertFalse(self.device.online)
        self.assertTrue(self.device.status["switch_led"])
        self.listener.update_device.assert_called_once_with(
            self.device, ["switch_led"], {}
        )

    def test_stop_during_refresh(self):
        self.during_refresh(lambda: self.manager.mq.stop())
        self.get.assert_called_once()
        self.assertFalse(self.device.online)
        self.listener.update_device.assert_not_called()
