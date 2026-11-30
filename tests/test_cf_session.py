"""Cloudflare 会话状态的保存、读取与有效性判定。"""
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from paper_downloader import cf_session
from paper_downloader.cf_session import CfSession, DEFAULT_MAX_AGE


def make_session(**overrides) -> CfSession:
    values = dict(
        cookies={"cf_clearance": "token", "MAID": "machine"},
        user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/158.0.0.0",
        egress_ip="203.0.113.9",
        proxy="http://127.0.0.1:7897",
        captured_at=time.time(),
        browser_name="chrome",
        browser_version="158.0.8127.37",
    )
    values.update(overrides)
    return CfSession(**values)


class SessionStateTests(unittest.TestCase):
    def test_document_round_trip_keeps_every_field(self):
        session = make_session()
        restored = CfSession.from_document(session.to_document())
        self.assertEqual(restored, session)

    def test_from_document_rejects_malformed_payloads(self):
        for payload in (None, [], "text", {}, {"cookies": "not-a-dict"}, {"cookies": {}},
                        {"cookies": {"cf_clearance": ""}}, {"cookies": {"a": 1}}):
            with self.subTest(payload=payload):
                self.assertIsNone(CfSession.from_document(payload))

    def test_from_document_tolerates_bad_timestamp(self):
        session = CfSession.from_document({"cookies": {"cf_clearance": "t"}, "captured_at": "yesterday"})
        self.assertIsNotNone(session)
        self.assertEqual(session.captured_at, 0.0)

    def test_age_uses_supplied_clock(self):
        session = make_session(captured_at=100.0)
        self.assertAlmostEqual(session.age(now=160.0), 60.0)

    def test_age_never_negative(self):
        session = make_session(captured_at=100.0)
        self.assertEqual(session.age(now=50.0), 0.0)

    def test_has_clearance_requires_the_cookie(self):
        self.assertTrue(make_session().has_clearance)
        self.assertFalse(make_session(cookies={"MAID": "only"}).has_clearance)


class UsabilityTests(unittest.TestCase):
    def test_missing_session(self):
        usable, reason = cf_session.is_usable(None, proxy="")
        self.assertFalse(usable)
        self.assertIn("尚未获取", reason)

    def test_missing_clearance(self):
        usable, reason = cf_session.is_usable(make_session(cookies={"MAID": "x"}), proxy="http://127.0.0.1:7897")
        self.assertFalse(usable)
        self.assertIn("缺少访问凭据", reason)

    def test_expired_session(self):
        stale = make_session(captured_at=time.time() - DEFAULT_MAX_AGE - 5)
        usable, reason = cf_session.is_usable(stale, proxy=stale.proxy)
        self.assertFalse(usable)
        self.assertIn("超过有效期", reason)

    def test_boundary_age_is_still_usable(self):
        session = make_session(captured_at=time.time() - DEFAULT_MAX_AGE + 5)
        self.assertTrue(cf_session.is_usable(session, proxy=session.proxy)[0])

    def test_custom_max_age(self):
        session = make_session(captured_at=time.time() - 60)
        self.assertFalse(cf_session.is_usable(session, proxy=session.proxy, max_age=30)[0])
        self.assertTrue(cf_session.is_usable(session, proxy=session.proxy, max_age=120)[0])

    def test_proxy_change_invalidates(self):
        session = make_session(proxy="http://127.0.0.1:7897")
        usable, reason = cf_session.is_usable(session, proxy="http://127.0.0.1:10809")
        self.assertFalse(usable)
        self.assertIn("代理配置已变更", reason)

    def test_switching_to_direct_connection_invalidates(self):
        session = make_session(proxy="http://127.0.0.1:7897")
        self.assertFalse(cf_session.is_usable(session, proxy="")[0])

    def test_egress_ip_change_invalidates(self):
        session = make_session(egress_ip="203.0.113.9")
        usable, reason = cf_session.is_usable(session, proxy=session.proxy, egress_ip="198.51.100.7")
        self.assertFalse(usable)
        self.assertIn("网络出口已变更", reason)

    def test_egress_ip_check_skipped_when_unknown(self):
        session = make_session(egress_ip="203.0.113.9")
        self.assertTrue(cf_session.is_usable(session, proxy=session.proxy, egress_ip=None)[0])

    def test_missing_stored_ip_does_not_block(self):
        session = make_session(egress_ip="")
        self.assertTrue(cf_session.is_usable(session, proxy=session.proxy, egress_ip="198.51.100.7")[0])

    def test_browser_version_change_invalidates(self):
        session = make_session(browser_version="158.0.8127.37")
        usable, reason = cf_session.is_usable(session, proxy=session.proxy, browser_version="159.0.1.2")
        self.assertFalse(usable)
        self.assertIn("浏览器已更新", reason)

    def test_healthy_session_is_usable(self):
        session = make_session()
        usable, reason = cf_session.is_usable(
            session, proxy=session.proxy, egress_ip=session.egress_ip,
            browser_version=session.browser_version)
        self.assertTrue(usable)
        self.assertEqual(reason, "")


class DescriptionTests(unittest.TestCase):
    def test_describe_never_leaks_cookie_values(self):
        session = make_session(cookies={"cf_clearance": "super-secret-token"})
        text = cf_session.describe(session)
        self.assertNotIn("super-secret-token", text)
        self.assertIn("chrome", text)

    def test_describe_handles_missing_session(self):
        self.assertEqual(cf_session.describe(None), "无会话")

    def test_describe_reports_direct_connection(self):
        self.assertIn("直连", cf_session.describe(make_session(proxy="")))


@unittest.skipUnless(sys.platform == "win32", "会话加密依赖 Windows DPAPI")
class PersistenceTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.directory / "session.json"

    def test_save_and_load_round_trip(self):
        session = make_session()
        cf_session.save(session, self.path)
        self.assertTrue(self.path.is_file())
        self.assertEqual(cf_session.load(self.path), session)

    def test_file_is_encrypted(self):
        session = make_session(cookies={"cf_clearance": "super-secret-token"})
        cf_session.save(session, self.path)
        raw = self.path.read_text(encoding="utf-8")
        self.assertNotIn("super-secret-token", raw)
        document = json.loads(raw)
        self.assertEqual(document["protection"], "windows-dpapi-current-user")
        self.assertEqual(document["version"], 1)

    def test_load_missing_file(self):
        self.assertIsNone(cf_session.load(self.directory / "absent.json"))

    def test_load_rejects_unknown_protection(self):
        self.path.write_text(json.dumps({"version": 1, "protection": "plaintext",
                                         "ciphertext": "AAAA"}), encoding="utf-8")
        self.assertIsNone(cf_session.load(self.path))

    def test_load_rejects_corrupt_ciphertext(self):
        self.path.write_text(json.dumps({"version": 1, "protection": "windows-dpapi-current-user",
                                         "ciphertext": "not-base64!!"}), encoding="utf-8")
        self.assertIsNone(cf_session.load(self.path))

    def test_load_rejects_non_json(self):
        self.path.write_text("garbage", encoding="utf-8")
        self.assertIsNone(cf_session.load(self.path))

    def test_clear_removes_file(self):
        cf_session.save(make_session(), self.path)
        cf_session.clear(self.path)
        self.assertFalse(self.path.exists())
        cf_session.clear(self.path)  # 重复调用不报错

    def test_save_leaves_no_temporary_files(self):
        cf_session.save(make_session(), self.path)
        leftovers = [item.name for item in self.directory.iterdir() if item.name != "session.json"]
        self.assertEqual(leftovers, [])

    def test_default_path_follows_settings_directory(self):
        with patch("paper_downloader.cf_session.settings_path",
                   return_value=Path("C:/Users/example/AppData/Local/PaperDownloader/settings.json")):
            self.assertEqual(cf_session.session_path().name, "wiley_cf_session.json")
            self.assertEqual(cf_session.session_path().parent.name, "PaperDownloader")


if __name__ == "__main__":
    unittest.main()
