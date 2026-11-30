"""端到端：文章页发现（直连被拦 → 浏览器会话），不再依赖 Crossref SI 元数据。

Advanced Functional Materials 等期刊的 SI 未在 Crossref 注册，旧实现会判定
「未检索到」而跳过；现在一律从文章页读取链接。
"""
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from paper_downloader import wiley as wl
from paper_downloader.doi_parser import ArticleReference
from test_wiley import PDF, FakeSession, metadata, response


DOI = "10.1002/adfm.79675"
META_URL = wl._metadata_endpoint(DOI)
ENDPOINT = wl._endpoint(ArticleReference(doi=DOI))
ARTICLE_URL = wl._supplement_article_url(DOI)
SI_URL = ("https://onlinelibrary.wiley.com/action/downloadSupplement"
          "?doi=10.1002%2Fadfm.79675&file=adfm79675-sup-0001-SuppMat.docx")
DOCX = b"PK\x03\x04" + b"\x00" * 200


class PageOnlySupplementTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config = wl.WileyConfig("", self.directory, api_key="synthetic-token",
                                     retries=0, si_mode="auto")
        self.enterContext(patch.object(wl.time, "monotonic", side_effect=lambda: 0.0))
        self.enterContext(patch.object(wl, "_wait", side_effect=lambda event, _s: None))

    def _run(self, *, browser_ok=True, mode="auto"):
        self.config.si_mode = mode
        routes = {META_URL: [metadata(doi=DOI, journal="Advanced Functional Materials")],
                  ENDPOINT: [response(PDF)],
                  # 直连读文章页被 Cloudflare 拦下，触发浏览器会话回退。
                  ARTICLE_URL: [response(b"<html>Just a moment...</html>",
                                         content_type="text/html;charset=UTF-8")],
                  # 直连下载 SI 同样被拒，迫使 auto 模式改用浏览器会话。
                  SI_URL: [response(b"", status=403, content_type="text/html")]}
        session = FakeSession(routes)
        calls = []

        def fake_discover_browser(client, doi, on_log=None):
            calls.append(doi)
            if not browser_ok:
                raise wl.AccessDenied("文章页被拒绝")
            descriptor = {"asset_key": "k1", "parent_doi": doi, "title": "SI",
                          "url": "https://onlinelibrary.wiley.com/", "source": "Wiley 文章页",
                          "file": "SI_page.docx", "status": "pending", "bytes": 0, "sha256": "",
                          "request_url": SI_URL}
            discovery = {"source": "Wiley 文章页（浏览器会话）", "status": "complete",
                         "selected_total": 1, "errors": [], "url": ARTICLE_URL}
            return [[descriptor]], discovery

        def fake_fetch(client, candidates, directory, on_log=None):
            target = directory / "SI_page.docx"
            target.write_bytes(DOCX)
            return {**candidates[0], "status": "success", "bytes": len(DOCX), "sha256": ""}

        with patch.object(wl.requests, "Session", return_value=session), \
                patch.object(wl, "_discover_via_browser", side_effect=fake_discover_browser), \
                patch.object(wl, "_fetch_via_browser", side_effect=fake_fetch):
            summary = wl.run_wiley_batch([ArticleReference(doi=DOI)], self.config)
        return summary, calls

    def test_browser_discovery_runs_when_direct_is_blocked(self):
        summary, calls = self._run()
        self.assertEqual(calls, [DOI])
        result = summary.results[0]
        self.assertEqual(result.supplements_status, "complete")
        self.assertEqual(result.supplements_downloaded, 1)

    def test_download_is_recorded_in_manifest(self):
        summary, _calls = self._run()
        record = json.loads(Path(summary.results[0].record_path).read_text(encoding="utf-8"))
        self.assertEqual(record["supplements"][0]["file"], "SI_page.docx")
        self.assertEqual(record["supplement_discovery"]["source"], "Wiley 文章页（浏览器会话）")

    def test_no_crossref_supplement_message_anywhere(self):
        summary, _calls = self._run()
        self.assertNotIn("Crossref 未检索到", summary.results[0].error)

    def test_browser_failure_marks_discovery_failed(self):
        summary, _calls = self._run(browser_ok=False)
        result = summary.results[0]
        self.assertEqual(result.supplements_status, "discovery_failed")
        self.assertIn("补充材料发现失败", result.error)

    def test_browser_mode_skips_direct_attempt(self):
        summary, calls = self._run(mode="browser")
        self.assertEqual(calls, [DOI])
        self.assertEqual(summary.results[0].supplements_status, "complete")


if __name__ == "__main__":
    unittest.main()
