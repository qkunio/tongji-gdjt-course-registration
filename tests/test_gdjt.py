#!/usr/bin/env python3
"""
TDD 单元测试 — 不依赖网络, 全部本地可跑
用法: python3 -m unittest test_gdjt -v
"""
import json
import unittest
from unittest.mock import patch
from threading import Barrier

from gdjt_client import GdjtClient, SessionExpired
from grab import classify_signup_error, find_targets, load_config, run_targets, validate_session


class TestParseServerTime(unittest.TestCase):
    """服务器时间解析: 7位微秒 + 时区偏移, Python3.10 兼容性"""

    def _utc_ts(self, y, mo, d, h, mi, s, us):
        from datetime import datetime, timezone
        return datetime(y, mo, d, h, mi, s, us, tzinfo=timezone.utc).timestamp()

    def test_seven_digit_fraction(self):
        # 2026-09-28 19:43:47.8717089 +08:00 == 11:43:47.871708 UTC
        ts = GdjtClient._parse_server_time("2026-09-28T19:43:47.8717089+08:00")
        self.assertAlmostEqual(ts, self._utc_ts(2026, 9, 28, 11, 43, 47, 871708), places=3)

    def test_six_digit_fraction(self):
        ts = GdjtClient._parse_server_time("2026-09-30T12:30:00.123456+08:00")
        self.assertAlmostEqual(ts, self._utc_ts(2026, 9, 30, 4, 30, 0, 123456), places=4)

    def test_no_fraction(self):
        ts = GdjtClient._parse_server_time("2026-09-30T12:30:00+08:00")
        self.assertEqual(ts, self._utc_ts(2026, 9, 30, 4, 30, 0, 0))


class TestMultipart(unittest.TestCase):
    def test_form_format(self):
        c = GdjtClient(session_id="x")
        body, ct = c._multipart({"dataId": "abc123", "code": ""})
        self.assertIn("multipart/form-data", ct)
        s = body.decode()
        self.assertIn('name="dataId"', s)
        self.assertIn("abc123", s)
        self.assertIn('name="code"', s)
        self.assertTrue(s.rstrip().endswith("--"))


class TestCookieHeader(unittest.TestCase):
    def test_with_weixin_code(self):
        c = GdjtClient(session_id="SID", weixin_code_id="WX")
        self.assertEqual(c._cookie_header(), "PG.ASP.Session.ID=SID; PG.ASP.WeiXinCode.ID=WX")

    def test_without_weixin_code(self):
        c = GdjtClient(session_id="SID")
        self.assertEqual(c._cookie_header(), "PG.ASP.Session.ID=SID")


class TestErrorClassification(unittest.TestCase):
    """报名错误分类: 终态止损 vs 可重试 (决定抢课循环行为)"""

    def test_terminal_full(self):
        self.assertEqual(classify_signup_error("报名失败！该讲座已报满！"), "terminal")

    def test_terminal_already_signed(self):
        self.assertEqual(classify_signup_error("已报名，请勿重复报名"), "terminal")

    def test_terminal_face(self):
        self.assertEqual(classify_signup_error("报名失败！未完成人脸采集！"), "terminal")

    def test_cooldown_can_be_retried_after_waiting(self):
        self.assertEqual(classify_signup_error("冷却时间内不能报名"), "cooldown")

    def test_retryable_not_started(self):
        # 实测文案:  race 时钟偏差时需要重试
        self.assertEqual(classify_signup_error("报名失败！未在有效报名时间内报名！"), "retryable")

    def test_retryable_busy(self):
        self.assertEqual(classify_signup_error("系统繁忙，请稍后"), "retryable")

    def test_retryable_network(self):
        self.assertEqual(classify_signup_error(""), "retryable")


class TestFindTargets(unittest.TestCase):
    """目标匹配: data_id 精确 + keyword 模糊, 按 config 优先级排序"""

    FAKE_ROWS = [
        {"DataId": "aaa111", "Cathedra": "从机械工业十五五规划看新材料", "Venue": "嘉定", "ClassLevelName": "校级"},
        {"DataId": "bbb222", "Cathedra": "国内外创新发展形势分析", "Venue": "嘉定", "ClassLevelName": "校级"},
        {"DataId": "ccc333", "Cathedra": "文学中的人工智能", "Venue": "四平路", "ClassLevelName": "校级"},
    ]

    def _fake_client(self):
        c = GdjtClient(session_id="x")
        c.get_lecture_list = lambda **kw: {
            "state": "success",
            "data": {"nowtime": "2026-09-28T20:00:00+08:00", "row": self.FAKE_ROWS},
        }
        return c

    def test_match_by_keyword_in_order(self):
        cfg = {"targets": [
            {"data_id": "", "keyword": "国内外创新"},
            {"data_id": "", "keyword": "从机械工业"},
        ]}
        got = find_targets(self._fake_client(), cfg)
        self.assertEqual([g["DataId"] for g in got], ["bbb222", "aaa111"])

    def test_match_by_data_id(self):
        cfg = {"targets": [{"data_id": "ccc333", "keyword": ""}]}
        got = find_targets(self._fake_client(), cfg)
        self.assertEqual([g["DataId"] for g in got], ["ccc333"])

    def test_no_match(self):
        cfg = {"targets": [{"data_id": "", "keyword": "不存在的讲座"}]}
        self.assertEqual(find_targets(self._fake_client(), cfg), [])


class TestClockSync(unittest.TestCase):
    """服务器时钟同步"""

    def test_offset(self):
        c = GdjtClient(session_id="x")
        with patch("time.time", return_value=1000.0):
            c._sync_clock("2026-09-28T20:00:00.0000000+08:00")
            now = c.server_now()
        # offset = server - local, server_now() = time.time() + offset 恒成立
        self.assertAlmostEqual(now, 1000.0 + c.server_offset, places=5)
        self.assertGreater(c.server_offset, 1e8)  # 2026 的时间戳远大于 1000


class TestConfig(unittest.TestCase):
    def test_config_loads(self):
        cfg = load_config(__import__("pathlib").Path(__file__).resolve().parent.parent/"config.example.json")
        self.assertIn("session", cfg)
        self.assertEqual(len(cfg["targets"]), 2)
        self.assertTrue(cfg["targets"][0]["data_id"])

    def test_multi_target_cooldown(self):
        """多目标配置保留服务端返回冷却时的等待时长。"""
        cfg = load_config(__import__("pathlib").Path(__file__).resolve().parent.parent/"config.example.json")
        cd = cfg["grab"]["cooldown_between_targets_seconds"]
        self.assertGreaterEqual(cd, 181)
        ids = [t["data_id"] for t in cfg["targets"]]
        self.assertEqual(len(ids), len(set(ids)), "目标 data_id 不能重复")


class TestSessionValidation(unittest.TestCase):
    def test_business_error_is_not_accepted_as_login(self):
        c = GdjtClient(session_id="x")
        c.get_lecture_list = lambda **kw: {"state": "error", "msg": "未登录"}
        with self.assertRaises(SessionExpired):
            validate_session(c)


class TestTwoTargetExecution(unittest.TestCase):
    def test_both_targets_start_without_waiting_for_the_other(self):
        barrier = Barrier(2, timeout=2)
        called = []

        def fake_grab(client, lecture, **kwargs):
            called.append(lecture["DataId"])
            barrier.wait()
            return True

        cfg = {"session": {"pg_asp_session_id": "x"}, "grab": {}}
        lectures = [{"DataId": "a"}, {"DataId": "b"}]
        with patch("grab.grab_one", side_effect=fake_grab):
            results = run_targets(cfg, lectures)
        self.assertEqual(results, {"a": True, "b": True})
        self.assertCountEqual(called, ["a", "b"])

    def test_partial_success_is_reported_per_target(self):
        cfg = {"session": {"pg_asp_session_id": "x"}, "grab": {}}
        lectures = [{"DataId": "a"}, {"DataId": "b"}]
        with patch("grab.grab_one", side_effect=lambda c, l, **kw: l["DataId"] == "a"):
            self.assertEqual(run_targets(cfg, lectures), {"a": True, "b": False})

    def test_real_signup_path_reaches_both_requests_together(self):
        barrier = Barrier(2, timeout=2)

        class FakeClient:
            server_offset = 0

            def get_lecture_detail(self, data_id):
                return {"state": "success", "data": {
                    "TimeSigningUp": "2020-01-01T00:00:00+08:00",
                    "LectureHallStatus": 1,
                }}

            def set_credentials(self, data_id):
                return {"state": "success", "data": {"code": data_id}}

            def server_now(self):
                return 2000000000

            def signup(self, code):
                barrier.wait()
                return {"state": "success"}

            def get_signin_time(self, data_id):
                return {"data": {"state": 1}}

        cfg = {"session": {"pg_asp_session_id": "x"}, "grab": {}}
        lectures = [{"DataId": "a", "Cathedra": "A"},
                    {"DataId": "b", "Cathedra": "B"}]
        with patch("grab.make_client", side_effect=lambda cfg: FakeClient()):
            self.assertEqual(run_targets(cfg, lectures), {"a": True, "b": True})


if __name__ == "__main__":
    unittest.main()
