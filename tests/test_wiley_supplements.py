"""Wiley 补充材料发现与下载：从文章页读取链接、校验、断点复用。

不再查询 Crossref。补充材料链接只能从文章页读取：
很多期刊（如 Advanced Functional Materials）的 SI 未在 Crossref 注册，
且新一代文章的附件名使用内部文章号，无法由 DOI 推断。
"""
from __future__ import annotations

import hashlib
import io
import json
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from paper_downloader import wiley as wl
from paper_downloader import wiley_supplements as si
from paper_downloader.doi_parser import ArticleReference
from test_wiley import FakeSession, PDF, metadata, response


DOI = "10.1002/adfm.79675"
META_URL = wl._metadata_endpoint(DOI)
ARTICLE_URL = wl._supplement_article_url(DOI)
SI_HREF = ("/action/downloadSupplement?doi=10.1002%2Fadfm.79675"
           "&amp;file=adfm79675-sup-0001-SuppMat.docx")
SI_URL = ("https://onlinelibrary.wiley.com/action/downloadSupplement"
          "?doi=10.1002%2Fadfm.79675&file=adfm79675-sup-0001-SuppMat.docx")


def docx_bytes() -> bytes:
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml",
                         '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"/>')
        archive.writestr("word/document.xml",
                         '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"/>')
    return output.getvalue()


def article_page(*hrefs: str) -> object:
    anchors = "".join(f'<a href="{href}" data-sg-checked="1">SI</a>' for href in hrefs)
    return response(f"<html><body>{anchors}</body></html>".encode(),
                    content_type="text/html;charset=UTF-8")


def challenge_page() -> object:
    return response(b"<html><head><title>Just a moment...</title></head></html>",
                    content_type="text/html;charset=UTF-8")


class PageParserTests(unittest.TestCase):
    def test_extracts_docx_link_from_escaped_html(self):
        found = si.parse_supplement_links(
            f'<a href="{SI_HREF}" data-sg-checked="1">adfm79675-sup-0001-SuppMat.docx</a>', DOI)
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["request_url"], SI_URL)
        self.assertTrue(found[0]["file"].endswith(".docx"))

    def test_html_entities_are_unescaped(self):
        found = si.parse_supplement_links(f'<a href="{SI_HREF}">x</a>', DOI)
        self.assertNotIn("&amp;", found[0]["request_url"])

    def test_links_for_other_dois_are_dropped(self):
        href = "/action/downloadSupplement?doi=10.1002%2Fother.1&file=a.pdf"
        self.assertEqual(si.parse_supplement_links(f'<a href="{href}">x</a>', DOI), [])

    def test_duplicates_collapse(self):
        html = f'<a href="{SI_HREF}">a</a><a href="{SI_HREF}">b</a>'
        self.assertEqual(len(si.parse_supplement_links(html, DOI)), 1)

    def test_page_without_links_returns_empty(self):
        self.assertEqual(si.parse_supplement_links("<html><body>no si</body></html>", DOI), [])

    def test_challenge_page_raises_access_denied(self):
        with self.assertRaises(wl.AccessDenied):
            si.parse_supplement_links(
                "<html><head><title>Just a moment...</title></head></html>", DOI)

    def test_unknown_extension_is_skipped(self):
        href = "/action/downloadSupplement?doi=10.1002%2Fadfm.79675&file=evil.exe"
        self.assertEqual(si.parse_supplement_links(f'<a href="{href}">x</a>', DOI), [])

    def test_public_url_drops_unexpected_query_keys(self):
        href = "/action/downloadSupplement?doi=10.1002%2Fadfm.79675&file=a.pdf&token=secret"
        found = si.parse_supplement_links(f'<a href="{href}">x</a>', DOI)
        self.assertNotIn("secret", found[0]["url"])


class DiscoverTests(unittest.TestCase):
    def setUp(self):
        self.output = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config = wl.WileyConfig("", self.output, api_key="synthetic-token", retries=0)

    def _discover(self, page):
        session = FakeSession({ARTICLE_URL: [page]})
        with patch.object(wl.requests, "Session", return_value=session):
            client = wl._Client(session, self.config, threading.Event())
            return si.discover(client, DOI)

    def test_returns_one_group_per_attachment(self):
        groups, discovery = self._discover(article_page(SI_HREF))
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0][0]["request_url"], SI_URL)
        self.assertEqual(discovery["status"], "complete")
        self.assertEqual(discovery["source"], "Wiley 文章页")

    def test_no_links_is_not_listed(self):
        groups, discovery = self._discover(article_page())
        self.assertEqual(groups, [])
        self.assertEqual(discovery["status"], "not_listed")

    def test_challenge_page_raises_for_caller_to_escalate(self):
        with self.assertRaises(wl.AccessDenied):
            self._discover(challenge_page())

    def test_candidates_never_expose_request_url(self):
        _groups, discovery = self._discover(article_page(SI_HREF))
        self.assertNotIn("request_url", discovery["candidates"][0])


class DownloadTests(unittest.TestCase):
    def setUp(self):
        self.output = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config = wl.WileyConfig("", self.output, api_key="synthetic-token", retries=0)

    def _client(self, routes):
        session = FakeSession(routes)
        return session, wl._Client(session, self.config, threading.Event())

    def _candidates(self):
        """一个候选描述，与 discover() 的产出同构。"""
        return [{
            "asset_key": "k1", "component_doi": "", "parent_doi": DOI,
            "title": "Supporting Information", "url": SI_URL, "source": "Wiley 文章页",
            "metadata_url": ARTICLE_URL, "mimetype": "", "request_url": SI_URL,
            "file": "SI_k1.docx", "status": "pending", "bytes": 0, "sha256": "",
        }]

    def test_docx_is_downloaded_and_validated(self):
        body = docx_bytes()
        _session, client = self._client({SI_URL: [response(body, content_type="application/octet-stream")]})
        asset = si.fetch_attachment(client, self._candidates(), self.output, {})
        self.assertEqual(asset["status"], "success")
        self.assertEqual(asset["bytes"], len(body))
        self.assertTrue((self.output / asset["file"]).is_file())

    def test_html_body_is_rejected(self):
        _session, client = self._client({SI_URL: [response(b"<html>login</html>", content_type="text/html")]})
        with self.assertRaises(wl.AccessDenied):
            si.fetch_attachment(client, self._candidates(), self.output, {})

    def test_truncated_pdf_is_rejected(self):
        _session, client = self._client({SI_URL: [response(b"%PDF-1.5\nnot finished")]})
        with self.assertRaises(ValueError):
            si.fetch_attachment(client, self._candidates(), self.output, {})

    def test_no_temporary_files_survive_failure(self):
        _session, client = self._client({SI_URL: [response(b"<html>x</html>", content_type="text/html")]})
        with self.assertRaises(wl.AccessDenied):
            si.fetch_attachment(client, self._candidates(), self.output, {})
        self.assertEqual(list(self.output.iterdir()), [])

    def test_403_propagates_as_access_denied(self):
        _session, client = self._client({SI_URL: [response(b"", status=403, content_type="text/html")]})
        with self.assertRaises(wl.AccessDenied):
            si.fetch_attachment(client, self._candidates(), self.output, {})

    def test_reuse_returns_exists_for_verified_file(self):
        body = docx_bytes()
        _session, client = self._client({SI_URL: [response(body, content_type="application/octet-stream")]})
        candidates = self._candidates()
        first = si.fetch_attachment(client, candidates, self.output, {})
        again = si.fetch_attachment(client, candidates, self.output, {"k1": first})
        self.assertEqual(again["status"], "exists")

    def test_reuse_rejects_tampered_file(self):
        body = docx_bytes()
        _session, client = self._client({SI_URL: [response(body, content_type="application/octet-stream")]})
        candidates = self._candidates()
        first = si.fetch_attachment(client, candidates, self.output, {})
        (self.output / first["file"]).write_bytes(docx_bytes() + b"tampered")
        self.assertIsNone(si.reuse(client, candidates[0], self.output / first["file"], first))


if __name__ == "__main__":
    unittest.main()
