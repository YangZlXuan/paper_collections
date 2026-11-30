"""用浏览器会话下载 Wiley SI：请求头、候选顺序、校验与返回结构。"""
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import requests

from paper_downloader import wiley_si_cf
from paper_downloader.cf_session import CfSession
from paper_downloader.downloader import AccessDenied

PDF_BODY = b"%PDF-1.5\n" + b"x" * 800 + b"\n%%EOF\n"


def make_session(**overrides) -> CfSession:
    values = dict(
        cookies={"cf_clearance": "token"},
        user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/158.0.0.0",
        egress_ip="203.0.113.9",
        proxy="http://127.0.0.1:7897",
        captured_at=0.0,
        browser_name="chrome",
        browser_version="158.0.8127.37",
    )
    values.update(overrides)
    return CfSession(**values)


def candidate(url: str, name: str = "SI_test.pdf") -> dict:
    return {"asset_key": "k" + name, "component_doi": "", "parent_doi": "10.1002/anie.202103151",
            "title": "Supporting Information", "url": "https://onlinelibrary.wiley.com/",
            "source": "Wiley ANIE filenames", "metadata_url": "", "mimetype": "application/pdf",
            "request_url": url, "file": name, "status": "pending", "bytes": 0, "sha256": ""}


class FakeResponse:
    def __init__(self, status_code: int, body: bytes = b"", content_type: str = "application/pdf",
                 length: str | None = None, text: str | None = None):
        self.status_code = status_code
        self._body = body
        self.text = text if text is not None else body.decode("utf-8", errors="replace")
        self.headers = {"Content-Type": content_type}
        if length is not None:
            self.headers["Content-Length"] = length
        self.closed = False

    def iter_content(self, chunk_size: int):
        for start in range(0, len(self._body), chunk_size):
            yield self._body[start:start + chunk_size]

    def close(self):
        self.closed = True


def landing_page(*hrefs: str) -> FakeResponse:
    """构造一个只含 SI 链接的文章页 HTML。"""
    anchors = "".join(f'<a href="{href}">SI</a>' for href in hrefs)
    return FakeResponse(200, anchors.encode(), "text/html;charset=UTF-8",
                        text=f"<html><body>{anchors}</body></html>")


class DiscoverTests(unittest.TestCase):
    def test_reads_modern_anie_docx_filename_from_page(self):
        """新版 ANIE 的附件名用内部文章号，无法由 DOI 推断，只能从页面读取。"""
        href = ("/action/downloadSupplement?doi=10.1002%2Fanie.4133618"
                "&amp;file=anie75398-sup-0001-SuppMat.docx")
        with patch.object(requests.Session, "get", return_value=landing_page(href)):
            found = wiley_si_cf.discover(make_session(), "10.1002/anie.4133618")
        self.assertEqual(len(found), 1)
        self.assertIn("anie75398-sup-0001-SuppMat.docx", found[0]["request_url"])
        self.assertEqual(Path(found[0]["file"]).suffix, ".docx")

    def test_html_entities_are_unescaped(self):
        href = "/action/downloadSupplement?doi=10.1002%2Fanie.1&amp;file=a.pdf"
        with patch.object(requests.Session, "get", return_value=landing_page(href)):
            found = wiley_si_cf.discover(make_session(), "10.1002/anie.1")
        self.assertIn("&file=a.pdf", found[0]["request_url"])
        self.assertNotIn("&amp;", found[0]["request_url"])

    def test_legacy_pdf_filename_is_kept_as_pdf(self):
        href = ("/action/downloadSupplement?doi=10.1002%2Fanie.202103151"
                "&amp;file=anie202103151-sup-0001-misc_information.pdf")
        with patch.object(requests.Session, "get", return_value=landing_page(href)):
            found = wiley_si_cf.discover(make_session(), "10.1002/anie.202103151")
        self.assertEqual(Path(found[0]["file"]).suffix, ".pdf")

    def test_multiple_attachments_are_all_returned(self):
        hrefs = ["/action/downloadSupplement?doi=10.1002%2Fx.1&file=a.pdf",
                 "/action/downloadSupplement?doi=10.1002%2Fx.1&file=b.docx"]
        with patch.object(requests.Session, "get", return_value=landing_page(*hrefs)):
            found = wiley_si_cf.discover(make_session(), "10.1002/x.1")
        self.assertEqual(len(found), 2)

    def test_duplicate_hrefs_collapse(self):
        href = "/action/downloadSupplement?doi=10.1002%2Fx.1&file=a.pdf"
        with patch.object(requests.Session, "get", return_value=landing_page(href, href)):
            found = wiley_si_cf.discover(make_session(), "10.1002/x.1")
        self.assertEqual(len(found), 1)

    def test_links_for_other_dois_are_dropped(self):
        href = "/action/downloadSupplement?doi=10.1002%2Fother.9&file=a.pdf"
        with patch.object(requests.Session, "get", return_value=landing_page(href)):
            self.assertEqual(wiley_si_cf.discover(make_session(), "10.1002/x.1"), [])

    def test_page_without_links_returns_empty(self):
        with patch.object(requests.Session, "get", return_value=landing_page()):
            self.assertEqual(wiley_si_cf.discover(make_session(), "10.1002/x.1"), [])

    def test_non_200_page_returns_empty(self):
        with patch.object(requests.Session, "get",
                          return_value=FakeResponse(403, b"", "text/html")):
            self.assertEqual(wiley_si_cf.discover(make_session(), "10.1002/x.1"), [])

    def test_network_error_returns_empty(self):
        with patch.object(requests.Session, "get", side_effect=requests.ConnectionError("x")):
            with self.assertRaises(requests.ConnectionError):
                wiley_si_cf.discover(make_session(), "10.1002/x.1")

    def test_descriptor_shape_matches_supplements_module(self):
        href = "/action/downloadSupplement?doi=10.1002%2Fx.1&file=a.pdf"
        with patch.object(requests.Session, "get", return_value=landing_page(href)):
            found = wiley_si_cf.discover(make_session(), "10.1002/x.1")
        for key in ("asset_key", "parent_doi", "request_url", "file", "status"):
            with self.subTest(key=key):
                self.assertIn(key, found[0])
        self.assertEqual(found[0]["parent_doi"], "10.1002/x.1")


class SessionConstructionTests(unittest.TestCase):
    def test_session_carries_cookies_ua_and_proxy(self):
        session = make_session()
        client = wiley_si_cf.build_session(session)
        try:
            self.assertFalse(client.trust_env)
            self.assertEqual(client.proxies["https"], "http://127.0.0.1:7897")
            self.assertEqual(client.cookies.get("cf_clearance"), "token")
            self.assertEqual(client.headers["User-Agent"], session.user_agent)
        finally:
            client.close()

    def test_direct_session_sets_no_proxy(self):
        client = wiley_si_cf.build_session(make_session(proxy=""))
        try:
            self.assertEqual(dict(client.proxies), {})
            self.assertFalse(client.trust_env)
        finally:
            client.close()


class DownloadTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def _fetch(self, responses, candidates):
        calls: list[str] = []

        def fake_get(self, url, **kwargs):
            calls.append(url)
            return responses[len(calls) - 1]

        with patch.object(requests.Session, "get", fake_get):
            return wiley_si_cf.fetch_attachment(make_session(), candidates, self.directory), calls

    def test_first_candidate_success_skips_the_rest(self):
        asset, calls = self._fetch([FakeResponse(200, PDF_BODY)], [
            candidate("https://example.test/a.pdf", "a.pdf"),
            candidate("https://example.test/b.pdf", "b.pdf"),
        ])
        self.assertEqual(asset["status"], "success")
        self.assertEqual(len(calls), 1)
        self.assertEqual((self.directory / "a.pdf").read_bytes(), PDF_BODY)

    def test_403_falls_through_to_next_candidate(self):
        asset, calls = self._fetch([
            FakeResponse(403, b"<html>denied</html>", "text/html"),
            FakeResponse(200, PDF_BODY),
        ], [candidate("https://example.test/a.pdf", "a.pdf"),
            candidate("https://example.test/b.pdf", "b.pdf")])
        self.assertEqual(asset["file"], "b.pdf")
        self.assertEqual(len(calls), 2)

    def test_all_candidates_403_raises_with_every_attempt(self):
        with self.assertRaises(AccessDenied):
            self._fetch([FakeResponse(403, b"x", "text/html")] * 2, [
                candidate("https://example.test/a.pdf", "a.pdf"),
                candidate("https://example.test/b.pdf", "b.pdf")])

    def test_all_candidates_403_message_counts_attempts(self):
        try:
            self._fetch([FakeResponse(403, b"x", "text/html")] * 2, [
                candidate("https://example.test/a.pdf", "a.pdf"),
                candidate("https://example.test/b.pdf", "b.pdf")])
        except AccessDenied as exc:
            self.assertIn("第 2 个文件名", str(exc))
        else:
            self.fail("expected AccessDenied")

    def test_html_body_is_rejected(self):
        with self.assertRaises(AccessDenied):
            self._fetch([FakeResponse(200, b"<!DOCTYPE html><html>login</html>", "text/html")],
                        [candidate("https://example.test/a.pdf")])

    def test_truncated_pdf_is_rejected(self):
        with self.assertRaises(ValueError):
            self._fetch([FakeResponse(200, b"%PDF-1.5\nnot finished")],
                        [candidate("https://example.test/a.pdf")])

    def test_length_mismatch_is_rejected(self):
        with self.assertRaises(ValueError):
            self._fetch([FakeResponse(200, PDF_BODY, length=str(len(PDF_BODY) + 10))],
                        [candidate("https://example.test/a.pdf")])

    def test_empty_body_is_rejected(self):
        with self.assertRaises(ValueError):
            self._fetch([FakeResponse(200, b"")], [candidate("https://example.test/a.pdf")])

    def test_no_temporary_files_survive_failure(self):
        with self.assertRaises(AccessDenied):
            self._fetch([FakeResponse(200, b"<html>oops</html>", "text/html")],
                        [candidate("https://example.test/a.pdf")])
        self.assertEqual(list(self.directory.iterdir()), [])

    def test_result_shape_matches_direct_download(self):
        asset, _calls = self._fetch([FakeResponse(200, PDF_BODY)], [candidate("https://example.test/a.pdf")])
        self.assertNotIn("request_url", asset)
        for key in ("asset_key", "parent_doi", "file", "url", "status", "bytes", "sha256"):
            with self.subTest(key=key):
                self.assertIn(key, asset)
        self.assertEqual(asset["bytes"], len(PDF_BODY))

    def test_empty_candidate_list_is_rejected(self):
        with self.assertRaises(ValueError):
            wiley_si_cf.fetch_attachment(make_session(), [], self.directory)

    def test_candidate_without_request_url_is_skipped(self):
        missing = candidate("")
        with self.assertRaises(ValueError):
            wiley_si_cf.fetch_attachment(make_session(), [missing], self.directory)


class ProbeTests(unittest.TestCase):
    def test_probe_reports_success_for_article_page(self):
        with patch.object(requests.Session, "get",
                          return_value=FakeResponse(200, b"<html></html>", "text/html")):
            ok, reason = wiley_si_cf.probe(make_session())
        self.assertTrue(ok)
        self.assertEqual(reason, "")

    def test_probe_reports_failure_status(self):
        with patch.object(requests.Session, "get", return_value=FakeResponse(403, b"", "text/html")):
            ok, reason = wiley_si_cf.probe(make_session())
        self.assertFalse(ok)
        self.assertIn("403", reason)

    def test_probe_survives_network_error(self):
        with patch.object(requests.Session, "get", side_effect=requests.ConnectionError("boom")):
            ok, reason = wiley_si_cf.probe(make_session())
        self.assertFalse(ok)
        self.assertIn("探测失败", reason)


if __name__ == "__main__":
    unittest.main()
