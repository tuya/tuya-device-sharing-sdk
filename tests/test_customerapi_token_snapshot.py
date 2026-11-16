"""Requests must use one access/refresh token generation throughout signing."""

import hashlib
import json
import time
import unittest
from unittest.mock import Mock, patch

from tuya_sharing import customerapi


class TokenSnapshotTest(unittest.TestCase):
    def test_refresh_during_encryption_keeps_signature_and_header_consistent(self):
        old = customerapi.CustomerTokenInfo({
            "t": int(time.time() * 1000), "expire_time": 3600,
            "access_token": "old-access", "refresh_token": "old-refresh",
        })
        new = customerapi.CustomerTokenInfo({
            "t": int(time.time() * 1000), "expire_time": 3600,
            "access_token": "new-access", "refresh_token": "new-refresh",
        })
        api = customerapi.CustomerApi(old, "client", "user", "https://example.invalid", None)
        response = Mock(ok=True)
        response.json.return_value = {"success": True}
        api.session.request = Mock(return_value=response)
        encrypt = customerapi._aes_gcm_encrypt

        def rotate(raw, secret):
            # The refresh worker publishes a new pair while this request is
            # encrypting its payload, after deriving the old pair's key.
            api.token_info = new
            return encrypt(raw, secret)

        with patch.object(customerapi, "_aes_gcm_encrypt", side_effect=rotate):
            self.assertEqual(api.post("/scene", body={"sceneId": "test"}), {"success": True})
        request = api.session.request.call_args.kwargs
        headers = request["headers"]
        self.assertEqual(headers["X-token"], old.access_token)
        key = hashlib.md5((headers["X-requestId"] + old.refresh_token).encode()).hexdigest()
        self.assertEqual(headers["X-sign"], customerapi._restful_sign(
            key, "", request["json"]["encdata"], headers,
        ))
        self.assertIs(api.token_info, new)

    def test_request_after_refresh_uses_new_pair(self):
        old = customerapi.CustomerTokenInfo({"access_token": "old", "refresh_token": "old"})
        new = customerapi.CustomerTokenInfo({"access_token": "new", "refresh_token": "new"})
        api = customerapi.CustomerApi(old, "client", "user", "https://example.invalid", None)
        api.refresh_access_token_if_need = lambda: setattr(api, "token_info", new)
        response = Mock(ok=True)
        response.json.return_value = {"success": True}
        api.session.request = Mock(return_value=response)
        api.get("/devices")
        headers = api.session.request.call_args.kwargs["headers"]
        self.assertEqual(headers["X-token"], new.access_token)
        key = hashlib.md5((headers["X-requestId"] + new.refresh_token).encode()).hexdigest()
        self.assertEqual(headers["X-sign"], customerapi._restful_sign(key, "", "", headers))

    def test_expired_token_refresh_omits_access_token_and_uses_rotated_pair(self):
        api = customerapi.CustomerApi(customerapi.CustomerTokenInfo({
            "access_token": "expired", "refresh_token": "refresh-old",
        }), "client", "user", "https://example.invalid", None)
        calls = []

        def request(method, url, **kwargs):
            headers = kwargs["headers"]
            calls.append((url, kwargs))
            response = Mock(ok=True)
            if "/token/" in url:
                self.assertNotIn("X-token", headers)
                key = hashlib.md5((headers["X-requestId"] + "refresh-old").encode()).hexdigest()
                secret = customerapi._secret_generating(headers["X-requestId"], "", key)
                result = {"expireTime": 7200, "uid": "user",
                          "accessToken": "access-new", "refreshToken": "refresh-new"}
                response.json.return_value = {
                    "success": True, "t": int(time.time() * 1000),
                    "result": customerapi._aes_gcm_encrypt(json.dumps(result), secret).decode(),
                }
            else:
                self.assertEqual(headers["X-token"], "access-new")
                response.json.return_value = {"success": True}
            return response

        api.session.request = request
        self.assertEqual(api.get("/devices"), {"success": True})
        self.assertEqual(len(calls), 2)
        api.get("/devices")
        self.assertEqual(len(calls), 3)
        self.assertTrue(all(kwargs["timeout"] == customerapi.DEFAULT_TIMEOUT
                            for _, kwargs in calls))

    def test_api_error_preserves_typed_exception(self):
        api = customerapi.CustomerApi(customerapi.CustomerTokenInfo({
            "t": int(time.time() * 1000), "expire_time": 7200,
            "access_token": "access", "refresh_token": "refresh",
        }), "client", "user", "https://example.invalid", None)
        response = Mock(ok=True)
        response.json.return_value = {"success": False, "code": 1010, "msg": "token invalid"}
        api.session.request = Mock(return_value=response)
        with self.assertRaises(customerapi.ApiRequestException):
            api.get("/devices")


class RefreshRetryTest(unittest.TestCase):
    def make_api(self, remaining=60):
        return customerapi.CustomerApi(customerapi.CustomerTokenInfo({
            "t": int(time.time() * 1000), "expire_time": remaining,
            "access_token": "access", "refresh_token": "refresh",
        }), "client", "user", "https://example.invalid", None)

    def test_failed_refresh_is_throttled_but_requests_continue(self):
        api = self.make_api()
        rejected = Mock(ok=True)
        rejected.json.return_value = {
            "success": False, "code": "API_QPS_LIMIT_OR_DEGRADE", "msg": "limited",
        }
        success = Mock(ok=True)
        success.json.return_value = {"success": True}
        calls = []

        def request(method, url, **kwargs):
            calls.append(url)
            return rejected if "/token/" in url else success

        api.session.request = request
        with patch.object(customerapi.time, "monotonic", return_value=100):
            for _ in range(10):
                self.assertEqual(api.get("/devices"), {"success": True})
        self.assertEqual(sum("/token/" in url for url in calls), 1)
        self.assertEqual(sum(url.endswith("/devices") for url in calls), 10)

    def test_concurrent_failed_refresh_attempts_are_coalesced(self):
        from concurrent.futures import ThreadPoolExecutor
        import threading

        api = self.make_api()
        api.get = Mock(side_effect=RuntimeError("network unavailable"))
        start = threading.Barrier(8)

        def refresh():
            start.wait(timeout=5)
            api.refresh_access_token_if_need()

        with patch.object(customerapi.time, "monotonic", return_value=100):
            with ThreadPoolExecutor(max_workers=8) as pool:
                futures = [pool.submit(refresh) for _ in range(8)]
                for future in futures:
                    future.result(timeout=5)
        self.assertEqual(api.get.call_count, 1)

    def test_retry_after_cooldown_and_success_resets_failure_state(self):
        api = self.make_api()
        api.get = Mock(side_effect=[None, {
            "success": True, "t": int(time.time() * 1000),
            "result": {"expireTime": 7200, "uid": "user",
                       "accessToken": "new-access", "refreshToken": "new-refresh"},
        }])
        with patch.object(customerapi.time, "monotonic") as clock:
            clock.return_value = 100
            api.refresh_access_token_if_need()
            clock.return_value = 159
            api.refresh_access_token_if_need()
            self.assertEqual(api.get.call_count, 1)
            clock.return_value = 160
            api.refresh_access_token_if_need()
            self.assertEqual(api.get.call_count, 2)
            self.assertEqual(api.token_info.access_token, "new-access")
            self.assertEqual(api._refresh_retry_at, 0)
            api.refresh_access_token_if_need()
            self.assertEqual(api.get.call_count, 2)

    def test_expired_token_failures_also_observe_cooldown(self):
        api = self.make_api(remaining=-60)
        api.get = Mock(side_effect=TimeoutError("request timeout"))
        with patch.object(customerapi.time, "monotonic", return_value=100):
            api.refresh_access_token_if_need()
            api.refresh_access_token_if_need()
        self.assertEqual(api.get.call_count, 1)
