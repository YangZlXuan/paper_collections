"""Discover and download Wiley supporting information from the article page.

补充材料链接一律从文章落地页读取，不再查询 Crossref：

    <a href="/action/downloadSupplement?doi=10.1002%2Fadfm.79675&amp;file=adfm79675-sup-0001-SuppMat.docx">

这样做有两个原因。其一，很多 Wiley 期刊的 SI 根本没在 Crossref 注册
（Advanced Functional Materials 就是如此），元数据查询返回空结果。其二，ANIE
新一代文章的附件名使用内部文章号（如 ``anie75398-sup-0001-SuppMat.docx``），
与 DOI 数字无关，任何按 DOI 拼文件名的推断都会 404。文章页是唯一可靠的来源。

本模块只负责「发现 + 直连下载」；需要浏览器会话的路径见
:mod:`paper_downloader.wiley_si_cf`。
"""
from __future__ import annotations

import hashlib
import json
import re
import uuid
from pathlib import Path
from urllib.parse import parse_qsl, unquote, urlsplit, urlunsplit

import requests

from . import wiley as wl
from .downloader import AccessDenied, DownloadCancelled, _check_cancel, _digest, _looks_html, is_valid_pdf
from .elsevier import _supplement_suffix, _validate_archive


_SI_HOSTS = {"onlinelibrary.wiley.com", "advanced.onlinelibrary.wiley.com", "alm.wiley.com"}
# 页面里的链接经过 HTML 转义，先还原实体再解析。
_SUPPLEMENT_HREF = re.compile(r"/action/downloadSupplement\?[^\"'<>\s]+")
_ENTITY = re.compile(r"&amp;|&#0*38;|&#x0*26;", re.I)
# 与 cf_browser.CHALLENGE_MARKERS 保持一致；命中说明拿到的是校验页而不是文章页。
_CHALLENGE_MARKERS = ("just a moment", "请稍候", "performing security",
                      "checking your browser", "正在验证", "安全验证")
_FILE_SUFFIXES = {".pdf", ".zip", ".docx", ".xlsx", ".pptx", ".doc", ".xls", ".ppt", ".csv", ".tsv",
                  ".txt", ".xml", ".json", ".jpg", ".jpeg", ".png", ".gif", ".tif", ".tiff", ".bmp", ".svg",
                  ".mp4", ".mov", ".avi", ".mpg", ".mpeg", ".mp3", ".wav", ".ogg", ".webm",
                  ".gz", ".tgz", ".tar", ".bz2", ".rar", ".7z", ".mat", ".cif", ".pdb", ".sdf", ".mol"}


def article_url(doi: str) -> str:
    return wl._supplement_article_url(doi)


def _is_challenge_page(html: str) -> bool:
    """Cloudflare 校验页与文章页共用 200 状态码，只能靠内容区分。"""
    head = html[:4096].casefold()
    return any(marker.casefold() in head for marker in _CHALLENGE_MARKERS)


def _descriptor(doi: str, href: str, config: wl.WileyConfig | None = None) -> dict:
    """把一个 downloadSupplement 链接转成候选描述。"""
    fields = {}
    for pair in urlsplit(href).query.split("&"):
        if "=" in pair:
            key, value = pair.split("=", 1)
            fields[key.casefold()] = value
    filename = unquote(fields.get("file", ""))
    request_url = "https://onlinelibrary.wiley.com" + href
    suffix = _supplement_suffix(filename, "", request_url)
    identity = f"{doi}|{request_url}"
    key = hashlib.sha256(identity.encode()).hexdigest()
    public = _public_source(request_url)
    return {
        "asset_key": key,
        "component_doi": "",
        "parent_doi": doi,
        "title": "Supporting Information",
        "url": wl._redact(public, config) if config is not None else public,
        "source": "Wiley 文章页",
        "metadata_url": article_url(doi),
        "mimetype": "",
        "request_url": request_url,
        "file": f"SI_{key[:20]}{suffix}",
        "status": "pending",
        "bytes": 0,
        "sha256": "",
    }


def _public_source(url: str) -> str:
    """只保留可公开记录的部分，去掉可能带令牌的查询串。"""
    try:
        parsed = urlsplit(url)
        query = ""
        if parsed.path.casefold() == "/action/downloadsupplement":
            fields = {key.casefold(): value for key, value in parse_qsl(parsed.query)}
            query = "&".join(f"{key}={fields[key]}" for key in ("doi", "file") if key in fields)
        return urlunsplit((parsed.scheme, parsed.hostname or "", parsed.path, query, ""))
    except ValueError:
        return ""


def parse_supplement_links(html: str, doi: str, config: wl.WileyConfig | None = None) -> list[dict]:
    """从文章页 HTML 提取附件候选；纯函数，不做 I/O，便于单元测试。

    只保留确实指向当前 DOI 的链接，避免抓到页面上的其它推荐内容。
    """
    if _is_challenge_page(html):
        raise AccessDenied("文章页返回 Cloudflare 校验页面，需要浏览器会话才能读取附件链接。")
    text = _ENTITY.sub("&", html)
    hrefs = list(dict.fromkeys(match.group(0) for match in _SUPPLEMENT_HREF.finditer(text)))
    result = []
    for href in hrefs:
        descriptor = _descriptor(doi, href, config)
        if doi.casefold() not in unquote(descriptor["request_url"]).casefold():
            continue
        if Path(descriptor["file"]).suffix.lower() not in _FILE_SUFFIXES:
            continue
        result.append(descriptor)
    return result


def discover(client: wl._Client, doi: str) -> tuple[list[list[dict]], dict]:
    """用直连读取文章页并返回附件候选。

    返回 ``(groups, discovery)``：每组是一个附件的备选 URL 列表，与历史结构保持一致。
    被 Cloudflare 拦截时抛 :class:`AccessDenied`，由调用方决定是否改用浏览器会话。
    """
    discovery = {"source": "Wiley 文章页", "url": article_url(doi), "parent_doi": doi,
                 "status": "complete", "selected_total": 0, "errors": [], "sources": []}
    response = client.request(article_url(doi), accept="text/html", article=True)
    try:
        with response:
            if "html" not in response.headers.get("Content-Type", "").lower():
                raise ValueError("文章页没有返回 HTML，无法读取附件链接。")
            body = bytearray()
            for chunk in response.iter_content(65536):
                _check_cancel(client.event)
                if len(body) + len(chunk) > wl._MAX_METADATA:
                    raise ValueError("文章页超过 4 MB，已停止解析。")
                body.extend(chunk)
    except wl._STREAM_ERRORS:
        raise
    html = bytes(body).decode("utf-8", errors="replace")
    descriptors = parse_supplement_links(html, doi, client.config)
    discovery["sources"].append({"url": article_url(doi), "status": "complete"})
    discovery["selected_total"] = len(descriptors)
    if not descriptors:
        discovery["status"] = "not_listed"
    discovery["candidates"] = [{key: value for key, value in item.items() if key != "request_url"}
                               for item in descriptors]
    return [[item] for item in descriptors], discovery


def _validate(path: Path, suffix: str, prefix: bytes, client: wl._Client) -> None:
    if _looks_html(prefix):
        raise AccessDenied("附件地址返回 HTML 登录或错误页面。")
    if suffix == ".pdf" or prefix.startswith(b"%PDF-"):
        if not is_valid_pdf(path, max_size=wl._MAX_SI_FILE):
            raise ValueError("补充材料 PDF 不完整。")
    elif suffix in {".zip", ".docx", ".xlsx", ".pptx"} or prefix.startswith(b"PK\x03\x04"):
        _validate_archive(path, suffix if suffix in {".docx", ".xlsx", ".pptx"} else ".zip", client.event)
    elif suffix in {".doc", ".xls", ".ppt"} and not prefix.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
        raise ValueError("旧版 Office 附件文件头无效。")
    if suffix == ".json" or (prefix.lstrip().startswith((b"{", b"[")) and path.stat().st_size <= wl._MAX_METADATA):
        try:
            payload = json.loads(path.read_text(encoding="utf-8-sig"))
        except (ValueError, UnicodeError, RecursionError):
            if suffix == ".json":
                raise ValueError("JSON 附件格式无效。") from None
        else:
            if isinstance(payload, dict):
                error = payload.get("error")
                service_error = any(key in payload for key in ("service-error", "error-response"))
                simple_error = isinstance(error, str) and (len(payload) == 1 or any(key in payload for key in ("status", "code", "message")))
                structured_error = isinstance(error, dict) and any(key in error for key in ("code", "status", "message"))
                if service_error or simple_error or structured_error:
                    raise AccessDenied("附件地址返回错误响应，未保存为附件。")
    # Scientific XML can legitimately contain nested <error> measurements.
    # Reject only an error/metadata envelope at the document root.
    if re.match(br"(?is)^\s*(?:\xef\xbb\xbf)?\s*(?:<\?xml[^?]*\?>\s*)?(?:<!--.*?-->\s*)*<(?:[A-Za-z0-9_-]+:)?(?:Error|service-error|error-response|crossref_result)\b", prefix):
        raise AccessDenied("附件地址返回错误或元数据 XML，未保存为附件。")


def download(client: wl._Client, descriptor: dict, target: Path) -> dict:
    temporary = target.with_name(f".{target.name}.{uuid.uuid4().hex[:8]}.part")
    try:
        for attempt in range(client.config.retries + 1):
            response = client.request(descriptor["request_url"], supplement=True, accept="*/*")
            try:
                with response, temporary.open("wb") as handle:
                    if "html" in response.headers.get("Content-Type", "").lower():
                        raise AccessDenied("附件地址返回 HTML 登录或错误页面。")
                    raw_length = response.headers.get("Content-Length", "")
                    expected = int(raw_length) if raw_length.isdigit() else None
                    if expected is not None and expected > wl._MAX_SI_FILE:
                        raise ValueError(f"补充材料超过 {wl._MAX_SI_FILE // 1048576} MB。")
                    size, digest, prefix = 0, hashlib.sha256(), b""
                    for chunk in response.iter_content(128 * 1024):
                        _check_cancel(client.event)
                        if not chunk:
                            continue
                        size += len(chunk)
                        if size > wl._MAX_SI_FILE:
                            raise ValueError(f"补充材料超过 {wl._MAX_SI_FILE // 1048576} MB。")
                        prefix = (prefix + chunk)[:4096]
                        if _looks_html(prefix):
                            raise AccessDenied("附件内容是 HTML 登录或错误页面。")
                        digest.update(chunk)
                        handle.write(chunk)
                    if expected is not None and not response.headers.get("Content-Encoding") and size != expected:
                        raise ValueError("附件传输不完整，与 Content-Length 不一致。")
                    final_url = wl._public_url(response.url or descriptor["request_url"])
                if not size:
                    raise ValueError("附件为空。")
                _validate(temporary, target.suffix.lower(), prefix, client)
                _check_cancel(client.event)
                temporary.replace(target)
                return {key: value for key, value in descriptor.items() if key != "request_url"} | {
                    "status": "success", "bytes": size, "sha256": digest.hexdigest(), "final_url": final_url}
            except wl._STREAM_ERRORS:
                if attempt == client.config.retries:
                    raise
    finally:
        temporary.unlink(missing_ok=True)
    raise ValueError("补充材料下载失败。")


def reuse(client: wl._Client, descriptor: dict, target: Path, previous: dict) -> dict | None:
    if (previous.get("asset_key") != descriptor["asset_key"] or previous.get("parent_doi") != descriptor["parent_doi"]
            or previous.get("url") != descriptor["url"] or previous.get("file") != target.name
            or previous.get("status") not in {"success", "exists"} or not previous.get("sha256") or not target.is_file()):
        return None
    size, digest = _digest(target, client.event)
    if not size or size != previous.get("bytes") or digest != previous["sha256"]:
        return None
    return {key: value for key, value in descriptor.items() if key != "request_url"} | {
        "status": "exists", "bytes": size, "sha256": digest, "final_url": wl._public_url(previous.get("final_url", ""))}


def fetch_attachment(client: wl._Client, candidates: list[dict], directory: Path, old_assets: dict) -> dict:
    # A previous run may already have saved the same attachment.
    for item in candidates:
        asset = reuse(client, item, directory / item["file"], old_assets.get(item["asset_key"], {}))
        if asset is not None:
            return asset

    errors = []
    last_access_denied: AccessDenied | None = None
    for item in candidates:
        try:
            return download(client, item, directory / item["file"])
        except (DownloadCancelled, wl._BatchStopped):
            raise
        except AccessDenied as exc:
            # 保留访问受限的异常类型：调用方据此判断可以改用浏览器会话重试。
            last_access_denied = exc
            if len(candidates) == 1:
                raise
            errors.append(f"第 {len(errors) + 1} 个文件名：{wl._safe_error(exc, client.config)}")
        except (ValueError, OSError, requests.RequestException) as exc:
            if len(candidates) == 1:
                raise
            errors.append(f"第 {len(errors) + 1} 个文件名：{wl._safe_error(exc, client.config)}")
    if last_access_denied is not None:
        raise AccessDenied("；".join(errors))
    raise ValueError("；".join(errors))
