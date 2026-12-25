"""Regression tests for a missed MQTT online event."""

import unittest
from threading import Event, Thread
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

    def make_mq(self):
        """Create an MQTT worker without a broker."""
        with patch.object(SharingMQ, "start"):
            self.manager.refresh_mq()
        mq = self.manager.mq
        mq._get_mqtt_config = Mock(return_value=Mock(expire_time=7200))
        mq._start = Mock(return_value=Mock())
        mq._stop_event.wait = Mock()
        return mq

    def renew(self, *, early=False):
        """Run the worker through startup and one scheduled or early reconnect."""
        mq = self.make_mq()

        def wait(timeout):
            if mq._start.call_count == 1:
                self.get.assert_not_called()
                return early
            if thread := getattr(mq, "_refresh_thread", None):
                thread.join(2)
                self.assertFalse(thread.is_alive())
            mq.stop()
            return False

        def start(config):
            mq._wakeup.wait = wait
            return Mock()

        mq._start.side_effect = start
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
        self.bulb["status"].append({"code": "bright_value", "value": 100})
        report = {"devId": "bulb", "status": [{"code": "bright_value", "value": 783}]}
        self.during_refresh(
            lambda: self.manager.on_message({"protocol": 4, "data": report})
        )
        self.assertTrue(self.device.online)
        self.assertEqual(self.device.status, {"switch_led": False, "bright_value": 783})
        self.listener.update_device.assert_called_with(self.device, None, None)

    def test_unchanged_live_value_also_wins(self):
        report = {"devId": "bulb", "status": [{"code": "switch_led", "value": True}]}
        self.during_refresh(
            lambda: self.manager.on_message({"protocol": 4, "data": report})
        )
        self.assertTrue(self.device.online)
        self.assertTrue(self.device.status["switch_led"])

    def test_local_report_protects_converted_code(self):
        self.device.support_local = True
        self.device.local_strategy = {
            1: {
                "value_convert": "default",
                "status_code": "switch",
                "config_item": {"statusFormat": '{"switch_led": true}'},
            }
        }
        report = {"devId": "bulb", "status": [{"dpId": 1, "value": True, "t": 123}]}
        self.during_refresh(
            lambda: self.manager.on_message({"protocol": 4, "data": report})
        )
        self.assertTrue(self.device.online)
        self.assertTrue(self.device.status["switch_led"])
        self.listener.update_device.assert_any_call(
            self.device, ["switch_led"], {"switch_led": 123}
        )

    def test_report_alone_does_not_prove_availability(self):
        self.bulb["online"] = False
        report = {"devId": "bulb", "status": [{"code": "bright_value", "value": 500}]}
        self.during_refresh(
            lambda: self.manager.on_message({"protocol": 4, "data": report})
        )
        self.assertFalse(self.device.online)
        self.assertEqual(self.device.status.get("bright_value"), 500)

    def test_rename_does_not_cancel_recovery(self):
        event = {
            "protocol": 20,
            "data": {
                "bizCode": "nameUpdate",
                "bizData": {"devId": "bulb", "name": "renamed"},
            },
        }
        self.during_refresh(lambda: self.manager.on_message(event))
        self.assertTrue(self.device.online)
        self.assertEqual(self.device.name, "renamed")

    def test_disconnect_during_first_home_skips_remaining_homes(self):
        self.manager.user_homes.append(SmartLifeHome("other", "Other"))
        self.snapshot["result"] = []
        with self.assertLogs("tuya_sharing", level="ERROR"):
            self.during_refresh(lambda: self.manager.mq._on_disconnect(None, None, 7))
        self.get.assert_called_once()
        self.listener.update_device.assert_not_called()

    def test_reconnect_does_not_wait_for_blocked_request(self):
        mq = self.make_mq()
        requested, release, reconnected = Event(), Event(), Event()

        def get(*args):
            requested.set()
            release.wait(5)
            return self.snapshot

        # Expire the first connection immediately, then use real event waits.
        mq._get_mqtt_config.side_effect = [
            Mock(expire_time=60),
            Mock(expire_time=7200),
            Mock(expire_time=7200),
        ]

        def start(config):
            if mq._start.call_count == 3:
                reconnected.set()
            return Mock()

        self.get.side_effect = get
        mq._start.side_effect = start
        worker = Thread(target=mq.run)
        worker.start()
        try:
            self.assertTrue(requested.wait(2))
            with self.assertLogs("tuya_sharing", level="ERROR"):
                mq._on_disconnect(None, None, 7)
            self.assertTrue(reconnected.wait(2))
        finally:
            release.set()
            if thread := getattr(mq, "_refresh_thread", None):
                thread.join(2)
            mq.stop()
            worker.join(2)
        self.assertFalse(worker.is_alive())
        self.get.assert_called_once()
        self.assertFalse(self.device.online)
        self.listener.update_device.assert_not_called()

    def test_stop_during_refresh(self):
        self.during_refresh(lambda: self.manager.mq.stop())
        self.get.assert_called_once()
        self.assertFalse(self.device.online)
        self.listener.update_device.assert_not_called()
