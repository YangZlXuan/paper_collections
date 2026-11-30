"""通过真实浏览器取得 Wiley 的 Cloudflare 访问会话。

Cloudflare 的人机校验需要执行 JavaScript 并满足浏览器指纹，无法用纯 HTTP 请求完成。
本模块启动一个**可见**的 Chrome/Edge 窗口（无头模式实测无法通过校验），等待校验
自动结束后导出 cookie 与 User-Agent，然后关闭浏览器。

代理端口在不同机器上并不固定（本机是 Clash Verge 的 7897，其他机器可能是 7890、
10809 等），因此 :func:`resolve_proxy` 按「显式配置 → 环境变量 → Windows 系统代理
→ 常见端口扫描」的顺序探测，不依赖任何写死的端口。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable
from urllib.parse import urlsplit

from .cf_session import CfSession


CHALLENGE_MARKERS = ("just a moment", "请稍候", "performing security",
                     "checking your browser", "正在验证", "安全验证")
# 会话是按域名下发的，用站点首页取校验比用某篇具体文章更快也更稳：
# 文章页可能因订阅权限或文章不存在而卡住，首页不会。
_WILEY_HOME = "https://onlinelibrary.wiley.com/"
_EGRESS_PROBE = "https://api.ipify.org?format=json"
_MAX_CDP_WAIT = 60.0
_DEFAULT_TIMEOUT = 180.0

# 常见代理软件的本地端口。顺序按普及度排列，仅作探测候选，不构成默认值。
COMMON_PROXY_PORTS = (
    7897,   # Clash Verge / Clash.Meta 混合端口
    7890,   # Clash for Windows
    7891,   # Clash SOCKS（部分配置）
    10809,  # v2rayN HTTP
    10808,  # v2rayN SOCKS（同端口常兼容 HTTP）
    1080,   # 通用 SOCKS/HTTP
    8889,   # ClashX / Clash Verge Rev 备用
    8080,   # 通用
    8118,   # Privoxy
    3128,   # Squid
    1087,   # V2RayN 旧版
    2080,   # 通用
    6152,   # Surge
    9910,   # 部分机场客户端
    33210,  # 部分客户端
)

_BROWSER_CANDIDATES = (
    (r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\chrome.exe", "chrome"),
    (r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\msedge.exe", "edge"),
)


@dataclass
class AcquireResult:
    """采集结果；失败时 ``session`` 为 None 且 ``reason`` 可直接展示给用户。

    ``transient`` 区分两类失败：环境类（未装浏览器、缺少依赖）重试也不会成功，
    应整批放弃；临时类（校验超时、浏览器启动失败）通常只是这一次运气不好，
    退避后重试往往能成功——实测中一次超时曾导致整批 111 篇 SI 全部失败。
    """

    session: CfSession | None = None
    reason: str = ""
    transient: bool = True

    @property
    def ok(self) -> bool:
        return self.session is not None


# --------------------------------------------------------------------------- 浏览器


def _version_from_path(executable: str) -> str:
    """Chrome/Edge 在 Application 目录下按版本号建子目录，可直接读出完整版本。"""
    parent = Path(executable).parent
    try:
        for entry in parent.iterdir():
            if entry.is_dir() and re.fullmatch(r"\d+\.\d+\.\d+\.\d+", entry.name):
                return entry.name
    except OSError:
        pass
    return ""


def _registry_app_path(key: str) -> str:
    if sys.platform != "win32":
        return ""
    try:
        import winreg

        for root in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
            for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
                try:
                    with winreg.OpenKey(root, key, 0, winreg.KEY_READ | view) as handle:
                        value, _ = winreg.QueryValueEx(handle, "")
                        if isinstance(value, str) and os.path.isfile(value):
                            return value
                except OSError:
                    continue
    except (ImportError, OSError):
        pass
    return ""


def find_browser() -> tuple[str, str, str]:
    """返回 (可执行文件, 名称, 版本)。找不到抛 EnvironmentError。"""
    seen: set[str] = set()
    for key, name in _BROWSER_CANDIDATES:
        found = _registry_app_path(key)
        if found and found not in seen:
            seen.add(found)
            return found, name, _version_from_path(found)

    local = os.environ.get("LOCALAPPDATA", "")
    for path, name in (
        (r"C:\Program Files\Google\Chrome\Application\chrome.exe", "chrome"),
        (r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe", "chrome"),
        (os.path.join(local, r"Google\Chrome\Application\chrome.exe"), "chrome"),
        (r"C:\Program Files\Microsoft\Edge\Application\msedge.exe", "edge"),
        (r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe", "edge"),
        (os.path.join(local, r"Microsoft\Edge\Application\msedge.exe"), "edge"),
    ):
        if path and os.path.isfile(path) and path not in seen:
            seen.add(path)
            return path, name, _version_from_path(path)
    raise EnvironmentError("需要安装 Chrome 或 Edge 才能获取 Wiley SI 访问权限。")


# ----------------------------------------------------------------------------- 代理


def _port_open(host: str, port: int, timeout: float = 0.35) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _normalize_proxy(value: str) -> str:
    """把各种写法的代理地址统一成 ``scheme://host:port``，非 HTTP 代理返回空串。"""
    text = (value or "").strip()
    if not text:
        return ""
    if "://" not in text:
        text = "http://" + text
    try:
        parsed = urlsplit(text)
    except ValueError:
        return ""
    if parsed.scheme.lower() not in {"http", "https"}:
        # SOCKS 代理无法被 requests 直接使用（缺少 PySocks），统一跳过。
        return ""
    if not parsed.hostname or not parsed.port:
        return ""
    return f"{parsed.scheme.lower()}://{parsed.hostname}:{parsed.port}"


def _system_proxy() -> str:
    """读取 Windows 系统代理设置；Clash/V2Ray 等通常会自动写入这里。"""
    if sys.platform != "win32":
        return ""
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\Microsoft\Windows\CurrentVersion\Internet Settings") as handle:
            enabled = winreg.QueryValueEx(handle, "ProxyEnable")[0]
            if not enabled:
                return ""
            server = str(winreg.QueryValueEx(handle, "ProxyServer")[0])
    except (ImportError, OSError, IndexError, TypeError):
        return ""
    # 形如 "127.0.0.1:7897" 或 "http=127.0.0.1:7897;https=127.0.0.1:7897;socks=..."
    for scheme in ("https", "http"):
        match = re.search(rf"(?:^|;){scheme}=([^;]+)", server, re.I)
        if match:
            normalized = _normalize_proxy(match.group(1))
            if normalized:
                return normalized
    return _normalize_proxy(server.split(";")[0])


def proxy_candidates(configured: str = "") -> list[str]:
    """按优先级列出候选代理，全部归一化且去重。"""
    ordered: list[str] = []
    for raw in (configured,
                os.environ.get("WILEY_SI_PROXY", ""),
                os.environ.get("HTTPS_PROXY", ""),
                os.environ.get("https_proxy", ""),
                os.environ.get("HTTP_PROXY", ""),
                os.environ.get("http_proxy", ""),
                _system_proxy()):
        normalized = _normalize_proxy(raw)
        if normalized and normalized not in ordered:
            ordered.append(normalized)
    for port in COMMON_PROXY_PORTS:
        normalized = f"http://127.0.0.1:{port}"
        if normalized not in ordered:
            ordered.append(normalized)
    return ordered


def resolve_proxy(configured: str = "", *, probe: Callable[[str], bool] | None = None) -> str:
    """返回第一个可连通的代理；全部不可达返回空串（表示直连）。

    显式配置（``configured``）即使探测失败也会被优先返回，避免用户明确指定的
    代理被自动探测覆盖——真正的连通性由后续请求报告。
    """
    explicit = _normalize_proxy(configured)
    if explicit:
        return explicit
    check = probe or (lambda value: _probe_proxy(value))
    for candidate in proxy_candidates(configured):
        if check(candidate):
            return candidate
    return ""


def _probe_proxy(proxy: str) -> bool:
    try:
        parsed = urlsplit(proxy)
        return bool(parsed.port) and _port_open(parsed.hostname or "127.0.0.1", parsed.port)
    except ValueError:
        return False


def egress_ip(proxy: str, timeout: float = 8.0) -> str:
    """查询当前出口公网 IP；失败返回空串（调用方据此跳过 IP 校验）。"""
    try:
        import requests

        session = requests.Session()
        session.trust_env = False
        proxies = {"http": proxy, "https": proxy} if proxy else None
        response = session.get(_EGRESS_PROBE, proxies=proxies, timeout=timeout)
        if response.status_code == 200:
            return str(response.json().get("ip", ""))[:64]
    except Exception:
        pass
    return ""


# ------------------------------------------------------------------------------- CDP


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class _Cdp:
    """最小的 Chrome DevTools Protocol 客户端，只覆盖本模块需要的调用。"""

    def __init__(self, ws_url: str, timeout: float = 30.0):
        import websocket

        self._ws = websocket.create_connection(ws_url, timeout=timeout)
        self._seq = 0

    def call(self, method: str, params: dict | None = None, session: str | None = None) -> dict:
        self._seq += 1
        message = {"id": self._seq, "method": method, "params": params or {}}
        if session:
            message["sessionId"] = session
        self._ws.send(json.dumps(message))
        while True:
            reply = json.loads(self._ws.recv())
            if reply.get("id") != self._seq:
                continue
            if "error" in reply:
                raise RuntimeError(str(reply["error"].get("message", reply["error"])))
            return reply.get("result", {})

    def close(self) -> None:
        try:
            self._ws.close()
        except Exception:
            pass


def _wait_for_devtools(port: int, deadline: float) -> str:
    import requests

    while time.time() < deadline:
        try:
            response = requests.get(f"http://127.0.0.1:{port}/json/version", timeout=1.0)
            url = response.json().get("webSocketDebuggerUrl", "")
            if url:
                return url
        except Exception:
            pass
        time.sleep(0.4)
    return ""


def _page_state(cdp: _Cdp, session: str) -> tuple[str, str]:
    """返回 (标题, 当前地址)。地址以 chrome-error:// 开头说明页面根本没加载成功。"""
    try:
        result = cdp.call(
            "Runtime.evaluate",
            {"expression": "JSON.stringify({t: document.title, u: location.href})",
             "returnByValue": True},
            session)
        payload = json.loads(result.get("result", {}).get("value") or "{}")
        return str(payload.get("t") or ""), str(payload.get("u") or "")
    except Exception:
        return "", ""


def _passed(title: str) -> bool:
    if not title:
        return False
    lowered = title.casefold()
    return not any(marker.casefold() in lowered for marker in CHALLENGE_MARKERS)


def acquire(doi: str = "", *, proxy: str = "", timeout: float = _DEFAULT_TIMEOUT,
            on_log: Callable[[str], None] | None = None) -> AcquireResult:
    """启动浏览器通过 Cloudflare 校验并导出会话。

    ``doi`` 只用于日志定位；校验页面固定用 Wiley 首页，因为会话按域名下发，
    指定某篇文章反而可能因订阅权限或文章不存在而卡住。

    永远不抛异常：所有失败都转成 :class:`AcquireResult` 的中文原因。
    """
    log = on_log or (lambda _message: None)
    try:
        executable, browser_name, browser_version = find_browser()
    except EnvironmentError as exc:
        # 没装浏览器：重试一万次也不会变，属于永久性失败。
        return AcquireResult(reason=str(exc), transient=False)
    try:
        import websocket  # noqa: F401  确认依赖可用
    except ImportError:
        return AcquireResult(reason="缺少 websocket-client 依赖，无法获取 SI 访问权限。",
                             transient=False)

    profile = tempfile.mkdtemp(prefix="pd-wiley-cf-")
    port = _free_port()
    process: subprocess.Popen | None = None
    cdp: _Cdp | None = None
    try:
        arguments = [
            executable,
            f"--remote-debugging-port={port}",
            f"--user-data-dir={profile}",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-background-networking",
            "--disable-features=Translate,MediaRouter",
            "--window-size=1100,800",
        ]
        if proxy:
            arguments.append(f"--proxy-server={proxy}")
        arguments.append("about:blank")
        log(f"正在启动 {browser_name} 通过 Wiley 安全校验…")
        process = subprocess.Popen(
            arguments,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )

        ws_url = _wait_for_devtools(port, time.time() + _MAX_CDP_WAIT)
        if not ws_url:
            return AcquireResult(reason="浏览器调试接口未就绪，可能被安全软件拦截。")

        cdp = _Cdp(ws_url)
        target = cdp.call("Target.createTarget", {"url": _WILEY_HOME})
        session = cdp.call("Target.attachToTarget",
                           {"targetId": target["targetId"], "flatten": True})["sessionId"]

        deadline = time.time() + timeout
        failure = ""
        while time.time() < deadline:
            time.sleep(2.5)
            title, url = _page_state(cdp, session)
            if url.startswith("chrome-error://"):
                failure = "浏览器无法加载 Wiley 页面，请检查代理地址是否可用。"
                break
            if _passed(title):
                break
        else:
            return AcquireResult(reason=f"Wiley 安全校验未在 {int(timeout)} 秒内完成，请重试。")
        if failure:
            return AcquireResult(reason=failure)
        raw = cdp.call("Storage.getCookies", {})
        cookies = {item["name"]: item["value"] for item in raw.get("cookies", [])
                   if "wiley" in str(item.get("domain", ""))}
        if not cookies.get("cf_clearance"):
            return AcquireResult(reason="Wiley 未下发访问凭据，请稍后重试。")
        user_agent = str(cdp.call("Runtime.evaluate",
                                  {"expression": "navigator.userAgent", "returnByValue": True},
                                  session).get("result", {}).get("value") or "")
        if not user_agent:
            return AcquireResult(reason="无法读取浏览器标识，请重试。")

        try:
            cdp.call("Browser.close")
        except Exception:
            pass

        return AcquireResult(session=CfSession(
            cookies=cookies,
            user_agent=user_agent,
            egress_ip=egress_ip(proxy),
            proxy=proxy,
            captured_at=time.time(),
            browser_name=browser_name,
            browser_version=browser_version,
        ))
    except Exception as exc:  # 浏览器交互失败一律降级为可读原因
        return AcquireResult(reason=f"获取 SI 访问权限失败（{type(exc).__name__}）。")
    finally:
        if cdp is not None:
            cdp.close()
        if process is not None:
            try:
                process.wait(timeout=5)
            except Exception:
                try:
                    process.kill()
                except Exception:
                    pass
        shutil.rmtree(profile, ignore_errors=True)


def environment_report() -> dict:
    """供 EXE 自检使用：报告浏览器与代理可用性，不启动浏览器。"""
    report: dict = {"browser_found": False, "browser_name": "", "browser_version": "",
                    "proxy": "", "proxy_reachable": False}
    try:
        executable, name, version = find_browser()
        report.update({"browser_found": True, "browser_name": name,
                       "browser_version": version, "browser_path": executable})
    except EnvironmentError:
        pass
    proxy = resolve_proxy()
    report["proxy"] = proxy
    report["proxy_reachable"] = bool(proxy)
    try:
        import websocket  # noqa: F401
        report["websocket_available"] = True
    except ImportError:
        report["websocket_available"] = False
    return report
