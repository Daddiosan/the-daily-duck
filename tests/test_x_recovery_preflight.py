import unittest
from unittest.mock import Mock
import requests
from scripts import x_recovery_preflight as target


def response(payload=None, status=200):
    return Mock(status_code=status, json=Mock(return_value=payload))


ME = {"data": {"id": "123", "username": "duck"}}
ROW = {"id": "456", "text": "hello", "created_at": "2026-12-09T00:00:00Z"}


class PreflightTests(unittest.TestCase):
    def execute(self, replies):
        session = Mock(spec=["get"])
        session.get.side_effect = replies
        result = target.run(session=session, auth=object())
        self.assertLessEqual(session.get.call_count, 4)
        for call in session.get.call_args_list:
            self.assertEqual(call.kwargs["timeout"], 30)
            self.assertFalse(call.kwargs["allow_redirects"])
            self.assertTrue(call.args[0].startswith("https://api.x.com/2/"))
        return result, session

    def test_success(self):
        result, session = self.execute([response(ME), response({"data": [ROW], "meta": {"result_count": 1}})])
        self.assertEqual(result["status"], "PASS")
        self.assertTrue(result["complete"])
        self.assertEqual(result["posts"], [ROW])
        self.assertEqual(session.get.call_count, 2)

    def test_paginated_success(self):
        result, session = self.execute([response(ME), response({"data": [ROW], "meta": {"result_count": 1, "next_token": "a"}}), response({"meta": {"result_count": 0}})])
        self.assertEqual(result["status"], "PASS")
        self.assertEqual(session.get.call_args.kwargs["params"]["pagination_token"], "a")

    def test_http_errors_stop_without_retry(self):
        for status in (301, 401, 402, 403, 429, 500):
            with self.subTest(status=status):
                result, session = self.execute([response({}, status)])
                self.assertEqual(result["status"], "HOLD")
                self.assertEqual(result["http_status"], status)
                self.assertEqual(session.get.call_count, 1)

    def test_malformed_history_stops(self):
        for payload in (None, [], {"errors": ["partial"]}, {"data": [], "meta": None}, {"data": [ROW], "meta": {"result_count": 0}}, {"data": [{}], "meta": {"result_count": 1}}):
            with self.subTest(payload=payload):
                result, _ = self.execute([response(ME), response(payload)])
                self.assertEqual(result["status"], "HOLD")
                self.assertFalse(result["complete"])

    def test_missing_identity(self):
        result, session = self.execute([response({"data": {}})])
        self.assertEqual(result["status"], "HOLD")
        self.assertEqual(session.get.call_count, 1)

    def test_timeout_stops_and_hides_message(self):
        result, session = self.execute([requests.Timeout("SENSITIVE_VALUE")])
        self.assertEqual(result["status"], "HOLD")
        self.assertNotIn("SENSITIVE_VALUE", str(result))
        self.assertEqual(session.get.call_count, 1)

    def test_repeated_token_stops(self):
        page = {"data": [], "meta": {"result_count": 0, "next_token": "a"}}
        result, session = self.execute([response(ME), response(page), response(page)])
        self.assertEqual(result["status"], "HOLD")
        self.assertEqual(session.get.call_count, 3)

    def test_page_cap_stops(self):
        pages = [response({"meta": {"result_count": 0, "next_token": str(i)}}) for i in range(3)]
        result, session = self.execute([response(ME)] + pages)
        self.assertEqual(result["status"], "HOLD")
        self.assertEqual(session.get.call_count, 4)


if __name__ == "__main__":
    unittest.main()
