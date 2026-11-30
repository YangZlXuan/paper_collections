"""用浏览器会话下载 Wiley 补充材料。

与 :mod:`paper_downloader.wiley_supplements` 的区别有两处：

1. 请求带着 Cloudflare 访问会话（cookie + 匹配的 User-Agent），并从取得该会话的
   同一出口发出。本模块刻意不复用 :meth:`paper_downloader.wiley._Client.request`：
   该方法会主动删除 ``Cookie`` 头并以空字典调用 ``merge_environment_settings``，
   两者都会使会话失效。
2. 附件链接从文章落地页读取，而不是按 DOI 拼文件名。ANIE 新一代文章的附件名使用
   内部文章号（``anie75398-sup-0001-SuppMat.docx``），与 DOI 数字无关，靠推断必然
   404；页面读取是唯一可靠来源。
"""
from __future__ import annotations

import hashlib
import re
import threading
import uuid
from pathlib import Path
from typing import Callable
from urllib.parse import unquote, urlsplit

import requests

from . import wiley as wl
from .cf_session import CfSession
from .downloader import AccessDenied, _check_cancel, _looks_html, is_valid_pdf


_LANDING_URL = "https://onlinelibrary.wiley.com/doi/"
# 页面里的链接是 HTML 转义过的，先统一还原再解析。
_SUPPLEMENT_HREF = re.compile(r"/action/downloadSupplement\?[^\"'<>\s]+")
_ENTITY = re.compile(r"&amp;|&#0*38;|&#x0*26;", re.I)


def build_session(session: CfSession, *, timeout: float = 120.0) -> requests.Session:
    """构造带会话凭据的 requests 会话。

    ``trust_env = False`` 与项目其他请求保持一致，避免环境代理覆盖显式代理。
    """
    client = requests.Session()
    client.trust_env = False
    if session.proxy:
        client.proxies = {"http": session.proxy, "https": session.proxy}
    client.cookies.update(session.cookies)
    client.headers.update({
        "User-Agent": session.user_agent,
        "Accept": "*/*",
        "Accept-Language": "en-US,en;q=0.9",
    })
    return client


def _validate(path: Path, prefix: bytes, suffix: str = ".pdf", event=None) -> None:
    """按真实后缀校验附件。

    Wiley 的 SI 不只有 PDF：新版 ANIE 文章普遍给 .docx（本质是 zip），
    只按 PDF 校验会把合法附件误判为损坏。
    """
    if _looks_html(prefix):
        raise AccessDenied("附件地址返回 HTML 登录或错误页面，SI 访问权限可能已失效。")
    if suffix == ".pdf" or prefix.startswith(b"%PDF-"):
        # 补充材料的 PDF 可能远大于正文上限，用 SI 专用的上限校验。
        if not is_valid_pdf(path, max_size=wl._MAX_SI_FILE):
            raise ValueError("补充材料 PDF 不完整。")
    elif suffix in {".zip", ".docx", ".xlsx", ".pptx"} or prefix.startswith(b"PK\x03\x04"):
        from .elsevier import _validate_archive

        _validate_archive(path, suffix if suffix in {".docx", ".xlsx", ".pptx"} else ".zip",
                          event if event is not None else threading.Event())
    elif suffix in {".doc", ".xls", ".ppt"} and not prefix.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
        raise ValueError("旧版 Office 附件文件头无效。")


def _descriptor(doi: str, href: str) -> dict:
    """把一个 downloadSupplement 链接转成与 wiley_supplements 同构的候选描述。"""
    query = {key.lower(): value for key, value in
             (pair.split("=", 1) for pair in urlsplit(href).query.split("&") if "=" in pair)}
    filename = unquote(query.get("file", ""))
    request_url = "https://onlinelibrary.wiley.com" + href
    suffix = Path(filename).suffix.lower() or ".pdf"
    identity = f"{doi}|{request_url}"
    key = hashlib.sha256(identity.encode()).hexdigest()
    return {
        "asset_key": key,
        "component_doi": "",
        "parent_doi": doi,
        "title": "Supporting Information",
        "url": "https://onlinelibrary.wiley.com/action/downloadSupplement",
        "source": "Wiley 文章页",
        "metadata_url": _LANDING_URL + doi,
        "mimetype": "",
        "request_url": request_url,
        "file": f"SI_{key[:20]}{suffix}",
        "status": "pending",
        "bytes": 0,
        "sha256": "",
    }


def discover(session: CfSession, doi: str, *, timeout: float = 60.0) -> list[dict]:
    """从文章落地页读取真实 SI 下载链接。

    ANIE 的附件文件名有两代格式，DOI 数字并不总是文件名的一部分：

        旧：anie202103151-sup-0001-misc_information.pdf   ← 含 DOI 数字
        新：anie75398-sup-0001-SuppMat.docx              ← 内部文章号，与 DOI 无关

    因此仅凭 DOI 拼文件名对新一代文章必然 404，必须从页面读取。
    读不到时返回空列表，由调用方回退到按 DOI 推断的候选。
    网络异常向上抛出，让调用方决定是否降级。
    """
    client = build_session(session, timeout=timeout)
    try:
        response = client.get(_LANDING_URL + doi, timeout=(15.0, timeout))
        try:
            if response.status_code != 200:
                return []
            if "html" not in response.headers.get("Content-Type", "").lower():
                return []
            text = _ENTITY.sub("&", response.text)
        finally:
            response.close()
    finally:
        client.close()
    hrefs = list(dict.fromkeys(match.group(0) for match in _SUPPLEMENT_HREF.finditer(text)))
    candidates = [_descriptor(doi, href) for href in hrefs]
    # 只保留确实指向当前 DOI 的链接，避免抓到页面上的其它推荐内容。
    return [item for item in candidates
            if item["parent_doi"].casefold() == doi.casefold()
            and doi.casefold() in unquote(item["request_url"]).casefold()]


def download(client: requests.Session, descriptor: dict, target: Path,
             *, timeout: float = 120.0,
             event=None) -> dict:
    """下载单个候选到 ``target``，校验通过后原子替换。"""
    temporary = target.with_name(f".{target.name}.{uuid.uuid4().hex[:8]}.part")
    try:
        response = client.get(descriptor["request_url"], stream=True, timeout=(15.0, timeout))
        try:
            if response.status_code in (401, 403):
                raise AccessDenied(f"Wiley 拒绝访问此论文（HTTP {response.status_code}），SI 访问权限可能已失效。")
            if response.status_code != 200:
                raise ValueError(f"Wiley 返回 HTTP {response.status_code}。")
            kind = response.headers.get("Content-Type", "").lower()
            if "html" in kind:
                raise AccessDenied("附件地址返回 HTML 登录或错误页面。")
            raw_length = response.headers.get("Content-Length", "")
            expected = int(raw_length) if raw_length.isdigit() else None
            if expected is not None and expected > wl._MAX_SI_FILE:
                raise ValueError(f"补充材料超过 {wl._MAX_SI_FILE // 1048576} MB。")
            size, digest, prefix = 0, hashlib.sha256(), b""
            with temporary.open("wb") as handle:
                for chunk in response.iter_content(128 * 1024):
                    if event is not None:
                        _check_cancel(event)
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
            if not size:
                raise ValueError("附件为空。")
            _validate(temporary, prefix, target.suffix.lower(), event)
            if event is not None:
                _check_cancel(event)
            temporary.replace(target)
            return {key: value for key, value in descriptor.items() if key != "request_url"} | {
                "status": "success", "bytes": size, "sha256": digest.hexdigest()}
        finally:
            response.close()
    finally:
        temporary.unlink(missing_ok=True)


def fetch_attachment(session: CfSession, candidates: list[dict], directory: Path,
                     *, timeout: float = 120.0, event=None) -> dict:
    """按候选顺序尝试下载，全部失败时抛出最后一个错误。

    返回结构必须与 :func:`paper_downloader.wiley_supplements.download` 一致，
    以便 ``_process`` 无差别写入 manifest。
    """
    if not candidates:
        raise ValueError("没有可下载的补充材料候选地址。")
    client = build_session(session, timeout=timeout)
    errors: list[str] = []
    last_access_denied: AccessDenied | None = None
    try:
        for descriptor in candidates:
            if not descriptor.get("request_url"):
                continue
            target = directory / descriptor["file"]
            try:
                return download(client, descriptor, target, timeout=timeout, event=event)
            except AccessDenied as exc:
                # 保留异常类型，调用方据此判断需要刷新会话而不是放弃。
                last_access_denied = exc
                errors.append(f"第 {len(errors) + 1} 个文件名：{exc}")
            except (ValueError, OSError, requests.RequestException) as exc:
                errors.append(f"第 {len(errors) + 1} 个文件名：{exc}")
        if not errors:
            raise ValueError("没有可下载的补充材料候选地址。")
        if last_access_denied is not None:
            raise AccessDenied("；".join(errors))
        raise ValueError("；".join(errors))
    finally:
        client.close()


def probe(session: CfSession, *, timeout: float = 30.0) -> tuple[bool, str]:
    """快速验证会话是否仍然有效，返回 (有效, 原因)。

    用文章页做一次 HEAD 语义的轻量请求，避免真的下载大文件。
    """
    client = build_session(session, timeout=timeout)
    try:
        response = client.get("https://onlinelibrary.wiley.com/doi/10.1002/anie.202103151",
                              timeout=(10.0, timeout), stream=True)
        try:
            if response.status_code == 200 and "html" in response.headers.get("Content-Type", "").lower():
                return True, ""
            return False, f"会话探测返回 HTTP {response.status_code}。"
        finally:
            response.close()
    except requests.RequestException as exc:
        return False, f"会话探测失败（{type(exc).__name__}）。"
    finally:
        client.close()
