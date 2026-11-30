"""Cloudflare 会话状态的持久化与有效性判定。

本模块只做纯数据操作：读取、写入、判定一个已保存的浏览器会话是否还能复用。
不启动浏览器、不发起网络请求，便于单元测试。

会话由 :mod:`paper_downloader.cf_browser` 采集，由 :mod:`paper_downloader.wiley_si_cf`
消费。落盘使用 DPAPI 加密，绑定当前 Windows 用户，因此会话天然无法跨机器迁移。
"""
from __future__ import annotations

import base64
import json
import os
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

from .settings import settings_path


# 会话最长复用时长。实测 cf_clearance 声明 2027 年到期，但约 2 小时后即失效，
# 声明有效期不可依赖，因此取一个明显更保守的值，宁可多采集一次。
DEFAULT_MAX_AGE = 1800.0

_PROTECTION = "windows-dpapi-current-user"


def session_path() -> Path:
    """会话文件默认位置；跟随 settings.json 所在目录，便于随用户配置迁移。"""
    return settings_path().with_name("wiley_cf_session.json")


@dataclass(frozen=True)
class CfSession:
    """一次浏览器采集得到的访问会话。"""

    cookies: dict[str, str] = field(default_factory=dict)
    user_agent: str = ""
    egress_ip: str = ""
    proxy: str = ""
    captured_at: float = 0.0
    browser_name: str = ""
    browser_version: str = ""

    def age(self, now: float | None = None) -> float:
        return max(0.0, (time.time() if now is None else now) - self.captured_at)

    @property
    def has_clearance(self) -> bool:
        return bool(self.cookies.get("cf_clearance"))

    def to_document(self) -> dict:
        return {
            "cookies": dict(self.cookies),
            "user_agent": self.user_agent,
            "egress_ip": self.egress_ip,
            "proxy": self.proxy,
            "captured_at": self.captured_at,
            "browser_name": self.browser_name,
            "browser_version": self.browser_version,
        }

    @classmethod
    def from_document(cls, data: object) -> "CfSession | None":
        if not isinstance(data, dict):
            return None
        cookies = data.get("cookies")
        if not isinstance(cookies, dict):
            return None
        clean = {str(key): str(value) for key, value in cookies.items()
                 if isinstance(key, str) and isinstance(value, str) and value}
        if not clean:
            return None
        captured = data.get("captured_at")
        try:
            captured_at = float(captured) if captured is not None else 0.0
        except (TypeError, ValueError):
            captured_at = 0.0
        return cls(
            cookies=clean,
            user_agent=str(data.get("user_agent") or ""),
            egress_ip=str(data.get("egress_ip") or ""),
            proxy=str(data.get("proxy") or ""),
            captured_at=captured_at,
            browser_name=str(data.get("browser_name") or ""),
            browser_version=str(data.get("browser_version") or ""),
        )


def _crypt(data: bytes, *, decrypt: bool) -> bytes:
    """用当前 Windows 用户的 DPAPI 加密或解密。

    与 :func:`paper_downloader.credentials._crypt` 行为一致，但使用独立的
    CryptProtectData 描述串，避免两类凭据在同一份密文上被误用。
    """
    if sys.platform != "win32":
        raise ValueError("会话加密保存仅支持 Windows。")
    import ctypes
    from ctypes import wintypes

    class _Blob(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_ubyte))]

    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    buffer = ctypes.create_string_buffer(data)
    incoming = _Blob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte)))
    outgoing = _Blob()
    flags = 0x01  # CRYPTPROTECT_UI_FORBIDDEN
    blob_pointer = ctypes.POINTER(_Blob)
    if decrypt:
        function = crypt32.CryptUnprotectData
        function.argtypes = [blob_pointer, ctypes.c_void_p, ctypes.c_void_p,
                             ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, blob_pointer]
        arguments = (ctypes.byref(incoming), None, None, None, None, flags, ctypes.byref(outgoing))
    else:
        function = crypt32.CryptProtectData
        function.argtypes = [blob_pointer, wintypes.LPCWSTR, ctypes.c_void_p,
                             ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, blob_pointer]
        arguments = (ctypes.byref(incoming), "PaperDownloader Wiley SI", None,
                     None, None, flags, ctypes.byref(outgoing))
    function.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p
    if not function(*arguments):
        raise ValueError("无法读取或保存当前 Windows 用户的加密会话，请重新获取 SI 访问权限。")
    try:
        return ctypes.string_at(outgoing.data, outgoing.size)
    finally:
        kernel32.LocalFree(ctypes.cast(outgoing.data, ctypes.c_void_p))


def save(session: CfSession, path: Path | None = None) -> None:
    """加密写入会话文件；写入失败抛 OSError 或 ValueError。"""
    destination = path or session_path()
    payload = json.dumps(session.to_document(), ensure_ascii=False).encode("utf-8")
    document = {
        "version": 1,
        "protection": _PROTECTION,
        "ciphertext": base64.b64encode(_crypt(payload, decrypt=False)).decode("ascii"),
    }
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=destination.parent,
            prefix="wiley_cf_", suffix=".tmp", delete=False,
        ) as handle:
            temporary = Path(handle.name)
            json.dump(document, handle, indent=2)
            handle.write("\n")
        temporary.replace(destination)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def load(path: Path | None = None) -> CfSession | None:
    """读取会话文件；任何损坏都返回 None，不抛异常。"""
    source = path or session_path()
    try:
        document = json.loads(source.read_text(encoding="utf-8"))
        if not isinstance(document, dict):
            return None
        if document.get("version") != 1 or document.get("protection") != _PROTECTION:
            return None
        ciphertext = document.get("ciphertext")
        if not isinstance(ciphertext, str):
            return None
        raw = _crypt(base64.b64decode(ciphertext, validate=True), decrypt=True)
        return CfSession.from_document(json.loads(raw.decode("utf-8")))
    except (OSError, ValueError, TypeError, KeyError, AttributeError, UnicodeError):
        return None


def clear(path: Path | None = None) -> None:
    (path or session_path()).unlink(missing_ok=True)


def is_usable(session: CfSession | None, *, proxy: str,
              max_age: float = DEFAULT_MAX_AGE,
              egress_ip: str | None = None,
              browser_version: str | None = None) -> tuple[bool, str]:
    """判断会话能否直接复用，返回 (可用, 中文原因)。

    ``egress_ip`` 与 ``browser_version`` 由调用方按需探测后传入；传 None 表示
    本次不校验该项（例如尚未联网或尚未定位浏览器）。
    """
    if session is None:
        return False, "尚未获取 Wiley SI 访问权限。"
    if not session.has_clearance:
        return False, "会话缺少访问凭据，需要重新获取。"
    if session.age() > max_age:
        return False, "会话已超过有效期，需要重新获取。"
    if session.proxy != proxy:
        return False, "代理配置已变更，需要重新获取。"
    if egress_ip is not None and session.egress_ip and egress_ip != session.egress_ip:
        return False, "网络出口已变更，需要重新获取。"
    if browser_version is not None and session.browser_version and browser_version != session.browser_version:
        return False, "浏览器已更新，需要重新获取。"
    return True, ""


def describe(session: CfSession | None) -> str:
    """给界面或日志用的简短描述，不包含任何 cookie 值。"""
    if session is None:
        return "无会话"
    minutes = int(session.age() // 60)
    parts = [f"{minutes} 分钟前获取"]
    if session.browser_name:
        parts.append(session.browser_name)
    if session.proxy:
        parts.append("经代理")
    else:
        parts.append("直连")
    return "，".join(parts)
