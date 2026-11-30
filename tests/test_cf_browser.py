"""浏览器探测与代理端口解析：不启动真实浏览器，只验证选择逻辑。"""
import os
import unittest
from unittest.mock import patch

from paper_downloader import cf_browser


class ProxyNormalizationTests(unittest.TestCase):
    def test_accepts_bare_host_and_port(self):
        self.assertEqual(cf_browser._normalize_proxy("127.0.0.1:7897"), "http://127.0.0.1:7897")

    def test_preserves_http_scheme(self):
        self.assertEqual(cf_browser._normalize_proxy("http://127.0.0.1:10809"),
                         "http://127.0.0.1:10809")

    def test_lowercases_scheme(self):
        self.assertEqual(cf_browser._normalize_proxy("HTTP://127.0.0.1:7890"),
                         "http://127.0.0.1:7890")

    def test_rejects_socks_because_requests_cannot_use_it(self):
        self.assertEqual(cf_browser._normalize_proxy("socks5://127.0.0.1:7897"), "")

    def test_rejects_missing_port(self):
        self.assertEqual(cf_browser._normalize_proxy("127.0.0.1"), "")

    def test_rejects_empty_and_junk(self):
        for value in ("", "   ", "not a proxy", "://bad"):
            with self.subTest(value=value):
                self.assertEqual(cf_browser._normalize_proxy(value), "")


class ProxyCandidateTests(unittest.TestCase):
    def test_explicit_configuration_wins(self):
        with patch.dict(os.environ, {"WILEY_SI_PROXY": "http://127.0.0.1:1234"}, clear=False):
            candidates = cf_browser.proxy_candidates("http://127.0.0.1:9999")
        self.assertEqual(candidates[0], "http://127.0.0.1:9999")
        self.assertIn("http://127.0.0.1:1234", candidates)

    def test_environment_variable_is_considered(self):
        with patch.dict(os.environ, {"WILEY_SI_PROXY": "http://127.0.0.1:4321"}, clear=False):
            self.assertIn("http://127.0.0.1:4321", cf_browser.proxy_candidates(""))

    def test_common_ports_are_always_probed(self):
        candidates = cf_browser.proxy_candidates("")
        for port in (7897, 7890, 10809, 1080, 8080):
            with self.subTest(port=port):
                self.assertIn(f"http://127.0.0.1:{port}", candidates)

    def test_candidates_are_unique(self):
        candidates = cf_browser.proxy_candidates("")
        self.assertEqual(len(candidates), len(set(candidates)))

    def test_system_proxy_is_read_from_registry(self):
        with patch.object(cf_browser, "_system_proxy", return_value="http://127.0.0.1:7891"):
            self.assertIn("http://127.0.0.1:7891", cf_browser.proxy_candidates(""))


class ResolveProxyTests(unittest.TestCase):
    def test_explicit_proxy_returned_without_probing(self):
        result = cf_browser.resolve_proxy("http://10.0.0.5:8888", probe=lambda _value: False)
        self.assertEqual(result, "http://10.0.0.5:8888")

    def test_first_reachable_candidate_is_chosen(self):
        reachable = "http://127.0.0.1:10809"
        result = cf_browser.resolve_proxy("", probe=lambda value: value == reachable)
        self.assertEqual(result, reachable)

    def test_no_candidate_reachable_means_direct(self):
        self.assertEqual(cf_browser.resolve_proxy("", probe=lambda _value: False), "")

    def test_probe_receives_normalized_candidates(self):
        seen: list[str] = []

        def probe(value: str) -> bool:
            seen.append(value)
            return False

        cf_browser.resolve_proxy("", probe=probe)
        self.assertTrue(seen)
        self.assertTrue(all(value.startswith("http://") for value in seen))


class BrowserLookupTests(unittest.TestCase):
    def test_missing_browser_raises_environment_error(self):
        with patch.object(cf_browser, "_registry_app_path", return_value=""), \
                patch.dict(os.environ, {"LOCALAPPDATA": ""}, clear=False), \
                patch.object(cf_browser.os.path, "isfile", return_value=False):
            with self.assertRaises(EnvironmentError):
                cf_browser.find_browser()

    def test_registry_hit_short_circuits_filesystem_search(self):
        with patch.object(cf_browser, "_registry_app_path", return_value=r"C:\Chrome\chrome.exe"), \
                patch.object(cf_browser, "_version_from_path", return_value="158.0.1.2"):
            path, name, version = cf_browser.find_browser()
        self.assertEqual(path, r"C:\Chrome\chrome.exe")
        self.assertEqual(name, "chrome")
        self.assertEqual(version, "158.0.1.2")

    def test_environment_report_never_raises(self):
        report = cf_browser.environment_report()
        self.assertIn("browser_found", report)
        self.assertIn("proxy_reachable", report)
        self.assertIn("websocket_available", report)
        self.assertIsInstance(report["browser_found"], bool)


class ChallengeDetectionTests(unittest.TestCase):
    def test_challenge_titles_are_not_passed(self):
        for title in ("Just a moment...", "请稍候…", "Performing security verification",
                      "Checking your browser before accessing"):
            with self.subTest(title=title):
                self.assertFalse(cf_browser._passed(title))

    def test_article_titles_are_passed(self):
        self.assertTrue(cf_browser._passed("Correlation between Oxygen Vacancies - Wiley Online Library"))

    def test_empty_title_is_not_passed(self):
        self.assertFalse(cf_browser._passed(""))


class AcquireResultTests(unittest.TestCase):
    def test_missing_browser_is_not_transient(self):
        """未装浏览器重试也不会成功，必须标记为永久失败，否则整批会反复空等。"""
        with patch.object(cf_browser, "find_browser", side_effect=EnvironmentError("no browser")):
            result = cf_browser.acquire("10.1002/anie.1", proxy="")
        self.assertFalse(result.ok)
        self.assertFalse(result.transient)
        self.assertIn("no browser", result.reason)

    def test_missing_websocket_is_not_transient(self):
        real_import = __builtins__["__import__"] if isinstance(__builtins__, dict) else __builtins__.__import__

        def fake_import(name, *args, **kwargs):
            if name == "websocket":
                raise ImportError("missing")
            return real_import(name, *args, **kwargs)

        with patch.object(cf_browser, "find_browser", return_value=(r"C:\chrome.exe", "chrome", "1.0")), \
                patch("builtins.__import__", side_effect=fake_import):
            result = cf_browser.acquire("10.1002/anie.1", proxy="")
        self.assertFalse(result.ok)
        self.assertFalse(result.transient)

    def test_default_result_is_transient(self):
        """校验超时、页面加载失败等属于临时性失败，默认允许退避重试。"""
        self.assertTrue(cf_browser.AcquireResult(reason="timeout").transient)


if __name__ == "__main__":
    unittest.main()
