"""回归测试：Crossref 没有 SI 记录时，靠文章页发现仍能下载。

Advanced Functional Materials 的补充材料不注册到 Crossref，discover() 会返回
空候选（not_indexed）。若只依赖 Crossref，这类期刊的 SI 永远下不到。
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


ADFM_DOI = "10.1002/adfm.79675"
ADFM_META = wl._metadata_endpoint(ADFM_DOI)
ADFM_ENDPOINT = wl._endpoint(ArticleReference(doi=ADFM_DOI))
ADFM_SI = ("https://onlinelibrary.wiley.com/action/downloadSupplement"
           "?doi=10.1002%2Fadfm.79675&file=adfm79675-sup-0001-SuppMat.docx")
DOCX = (b"PK\x03\x04" + b"\x00" * 200)


def empty_discovery(client, doi, core):
    """模拟 Crossref 未收录该期刊的 SI。"""
    return [], {"source": "Crossref REST + UNIXSD", "status": "not_indexed",
                "parent_doi": doi, "selected_total": 0, "errors": [], "candidates": []}


class CrossreflessSupplementTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config = wl.WileyConfig("", self.directory, api_key="synthetic-token",
                                     retries=0, si_mode="auto")
        self.enterContext(patch.object(wl.time, "monotonic", side_effect=lambda: 0.0))
        self.enterContext(patch.object(wl, "_wait", side_effect=lambda event, _s: None))

    def _run(self, *, page_ok=True):
        routes = {ADFM_META: [metadata(doi=ADFM_DOI, journal="Advanced Functional Materials")],
                  ADFM_ENDPOINT: [response(PDF)]}
        session = FakeSession(routes)
        calls = []

        def fake_browser(client, candidates, directory, on_log=None, doi=""):
            calls.append({"candidates": list(candidates), "doi": doi})
            if not page_ok:
                raise ValueError("文章页没有列出可下载的补充材料。")
            target = directory / "SI_page.docx"
            target.write_bytes(DOCX)
            return {"asset_key": "page", "parent_doi": doi, "title": "SI",
                    "url": "https://onlinelibrary.wiley.com/", "source": "Wiley 文章页",
                    "file": "SI_page.docx", "status": "success", "bytes": len(DOCX),
                    "sha256": ""}

        with patch.object(wl.requests, "Session", return_value=session), \
                patch("paper_downloader.wiley_supplements.discover", empty_discovery), \
                patch.object(wl, "_fetch_via_browser", side_effect=fake_browser):
            summary = wl.run_wiley_batch([ArticleReference(doi=ADFM_DOI)], self.config)
        return summary, calls

    def test_page_discovery_runs_when_crossref_has_no_supplement(self):
        summary, calls = self._run()
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["doi"], ADFM_DOI)
        # Crossref 无候选时，页面发现必须能以空候选列表调用
        self.assertEqual(calls[0]["candidates"], [])

    def test_download_is_reported_complete(self):
        summary, _calls = self._run()
        result = summary.results[0]
        self.assertEqual((result.supplements_status, result.supplements_downloaded),
                         ("complete", 1))
        record = json.loads(Path(result.record_path).read_text(encoding="utf-8"))
        self.assertEqual(record["supplements"][0]["file"], "SI_page.docx")

    def test_misleading_not_indexed_message_is_removed(self):
        """页面发现成功后，不该再提示「Crossref 未检索到 SI 记录」。"""
        summary, _calls = self._run()
        result = summary.results[0]
        self.assertNotIn("Crossref 未检索到", result.error)

    def test_page_failure_marks_incomplete_not_silent(self):
        summary, _calls = self._run(page_ok=False)
        result = summary.results[0]
        self.assertEqual(result.supplements_status, "incomplete")
        self.assertEqual(result.supplements_failed, 1)
        self.assertIn("补充材料", result.error)

    def test_direct_mode_does_not_call_browser(self):
        self.config.si_mode = "direct"
        summary, calls = self._run()
        self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
