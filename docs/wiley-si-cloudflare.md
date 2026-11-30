# Wiley SI 下载：Cloudflare 会话方案技术设计

设计日期：2026-11-27。适用版本：源码 1.9.5。状态：设计稿，尚未实施。

本文档描述为 Wiley 出版社补充材料（SI）下载增加一条「浏览器会话」通道的完整技术方案。现有正文下载、检索、其他出版社逻辑均不改动，现有代理配置（各 `_Client` 的 `trust_env = False` 直连）保持不变。

---

## 1. 问题定义

### 1.1 现状

现有 SI 链路在 `paper_downloader/wiley_supplements.py` 中，由 `_process()`（[wiley.py](../paper_downloader/wiley.py) 第 441 行起）调用：

```
_process
  └─ si.discover(client, doi, core)        发现附件，产出 request_url 列表
  └─ si.fetch_attachment(client, cands, …) 逐个候选下载 + 校验
```

用 DOI `10.1002/anie.202103151` 实测现有代码（未做任何修改）：

```
session.trust_env = False
proxies(merged)   = {}

--- 1) Crossref 元数据 ---   OK  is_wiley = True, journal = Angewandte Chemie International Edition
--- 2) SI 发现 ---            status = complete, selected_total = 1
   candidate: SI_aac80e809ec2e3d934e3.pdf
   request_url: https://onlinelibrary.wiley.com/action/downloadSupplement?doi=10.1002%2Fanie.202103151&file=anie202103151-sup-0001-misc_information.pdf
   candidate: SI_603763ee25117063dd48.pdf
   request_url: ...&file=anie_202103151_sm_miscellaneous_information.pdf
--- 3) SI 下载 ---            FAIL: Wiley 拒绝访问此论文（HTTP 403）
```

结论：**发现链路完全正常**。ANIE 文件名推断（`wiley_supplements.py` 第 264–277 行）、URL 生成、候选顺序、`_validate()` 校验、`_digest()` 去重全部正确。唯一失败点是下载阶段 `onlinelibrary.wiley.com` 被 Cloudflare 人机校验拦截，返回 HTTP 403。

### 1.2 拦截机制

`onlinelibrary.wiley.com` 前置 Cloudflare。未通过校验时返回固定页面：

```html
<title>Just a moment...</title>
<!-- 中文区域显示 <title>请稍候…</title> -->
```

通过校验后 Cloudflare 下发 `cf_clearance` cookie，该 cookie 同时绑定三项身份：

| 绑定维度 | 表现 |
|---|---|
| 出口 IP | cookie 只对签发时的公网出口 IP 有效 |
| User-Agent | 精确到小版本号，逐字符匹配 |
| 浏览器指纹 | TLS/JA3、HTTP/2 帧序、header 顺序等，由真实浏览器天然满足 |

### 1.3 实测证据

以下均为 Windows + Chrome 158 环境下的实测结果（本地代理监听 `127.0.0.1:7897`）：

**cookie 维度**

| 条件 | 结果 |
|---|---|
| 不带 cookie | 403，`<title>` = `Just a moment...` |
| 带有效 cookie + Chrome/158 UA | **200**，3,427,376 B |
| 只保留 `cf_clearance`，删掉 MAID/JSESSIONID | **200** |
| 伪造 `cf_clearance`（200 个 `A`） | 403 |
| 删掉 `cf_clearance` 只留其它 cookie | 403 |

**UA 维度**（均带有效 cookie）

| UA | 结果 |
|---|---|
| Chrome/158.0.0.0（cookie 原生 UA） | **200** |
| Chrome/157（差一个小版本） | 403 |
| Chrome/131（差 27 个大版本） | 403 |
| Firefox/130 | 403 |
| Chrome/158 但删掉 ` Safari/537.36` 后缀 | 403 |
| `python-requests/2.32.3` | 403 |

**网络出口维度**（均带有效 cookie + 原生 UA）

| 出口 | 结果 |
|---|---|
| 直连（`trust_env=False`，无代理） | 403 |
| 经 `127.0.0.1:7897` | **200** |

**时效性**

`cf_clearance` 声明 `expires` 为 2027-11-27，但实测**取得约 2 小时后即失效**（同样 cookie、同样代理、同样 UA 返回 403），重新获取后立即恢复 200。声明有效期不可作为可靠性依据。

**关键推论**

1. 代理不是「绕过」手段，而是**保证下载请求与获取 cookie 的请求从同一出口发出**。
2. 直连 + 有效 cookie 仍然 403，说明现有直连配置无法直接复用。
3. cookie 无法预置分发，**必须在目标机器上现场获取**。

---

## 2. 设计目标与约束

### 2.1 目标

| 编号 | 目标 |
|---|---|
| G1 | 增加 Wiley SI 下载通道，使被 Cloudflare 拦截的 SI 可正常下载 |
| G2 | 现有正文下载、检索、Elsevier/Springer 逻辑零改动 |
| G3 | 现有代理配置（`trust_env = False` 直连）保持不变 |
| G4 | 环境依赖全部运行时探测，不硬编码路径、端口、版本 |
| G5 | 打包为 EXE 后可在其他 Windows 机器运行 |
| G6 | 环境不满足时优雅降级，只下正文，不阻断整批任务 |

### 2.2 硬约束

| 编号 | 约束 | 依据 |
|---|---|---|
| C1 | 必须有可用代理（或与获取 cookie 时一致的网络出口） | 1.3 网络出口维度 |
| C2 | 必须有 Chrome 或 Edge（Chromium 内核） | CDP 需要 |
| C3 | 必须有桌面会话，浏览器窗口需可见 | `--headless` 实测过不了校验 |
| C4 | cookie 与 UA 必须在目标机器现场获取 | 1.3 cookie/UA 维度 |
| C5 | 下载通道不能复用 `wl._Client.request()` | 该方法主动删除 `Cookie` 头并清空代理，见 3.2 |

### 2.3 非目标

- 不实现 Cloudflare 挑战的纯协议破解（JS 执行 + 指纹伪造），工程上不可维护。
- 不改变正文 PDF 下载路径。正文走 `api.wiley.com` 的 TDM API，不经过 Cloudflare。
- 不尝试绕过 Wiley 的访问授权（订阅、TDM 权限）。本方案只解决人机校验，不解决授权。

---

## 3. 现有代码约束分析

### 3.1 可复用的部分

| 能力 | 位置 | 复用方式 |
|---|---|---|
| 附件发现 | `wiley_supplements.discover()` 第 260 行 | 直接调用，不改 |
| ANIE 文件名推断 | 同上第 264–277 行 | 直接使用其产出 |
| HTML 误判检测 | `downloader._looks_html()` 第 348 行 | 直接调用 |
| PDF 完整性校验 | `downloader.is_valid_pdf()` 第 184 行 | 直接调用 |
| 文件摘要 | `downloader._digest()` 第 352 行 | 直接调用 |
| 原子写入 | `wiley_supplements.download()` 第 402 行的 `.part` 模式 | 照搬模式 |
| 凭据加密 | `credentials._crypt()` 第 24 行（DPAPI） | 用于 cookie 落盘 |
| 设置目录 | `settings.settings_path()` 第 11 行 | cookie 文件默认位置 |

### 3.2 不可复用的部分及原因

`wl._Client.request()`（`wiley.py` 第 196–276 行）有两处与 Cloudflare 会话冲突：

```python
# 第 210–213 行：主动删除 Cookie 头
for name in list(prepared.headers):
    if (name.lower().startswith(("wiley-", "x-els-"))
            or name.lower() in {"authorization", "proxy-authorization", "cookie", "x-api-key"}):
        del prepared.headers[name]

# 第 218 行：传入空字典，强制清空环境代理
settings = self.session.merge_environment_settings(prepared.url, {}, True, None, None)
```

第一处使 cookie 无法携带；第二处使代理无法生效。实测给 `_Client` 打补丁回填 Cookie（子类覆写 `request()`，在删除之后重新插入 `Cookie` 头并设置 `session.proxies`）**仍然返回 403**，因为 `merge_environment_settings()` 的空字典参数会覆盖 `session.proxies`，请求依旧直连。

因此下载通道必须独立实现，不复用 `_Client.request()`。

### 3.3 与现有代理配置的隔离

新通道使用**自己的** `requests.Session`，显式设置 `proxies`。现有各 `_Client` 的 `trust_env = False` 与直连行为完全不变，两套配置并存互不影响。这不构成对现有代理配置的修改。

---

## 4. 架构

### 4.1 分层

```
_process()  [wiley.py 第 441 行起]
    │
    ├─ si.discover()                    ← 不变，直连，Crossref/Wiley API
    │
    └─ SI 下载（新增分支）
         ├─ si.fetch_attachment()       ← 不变，直连，遇 403 抛 AccessDenied
         └─ wiley_si_cf.fetch_attachment()   ← 新增
              ├─ cf_session.is_usable()       状态判定
              ├─ cf_browser.acquire()         按需获取 cookie/UA
              └─ 独立 Session + 显式代理 + cookie  →  流式下载 + 复用校验
```

### 4.2 新增模块

三个模块按「纯数据 / 浏览器交互 / 下载」拆分，便于独立测试：

| 模块 | 职责 | 可测性 |
|---|---|---|
| `paper_downloader/cf_session.py` | 会话状态持久化、有效性判定。纯数据，无 IO 依赖 | 单元测试全覆盖 |
| `paper_downloader/cf_browser.py` | 启动浏览器、通过校验、导出 cookie/UA/出口 IP。依赖外部进程 | 集成测试，可 mock |
| `paper_downloader/wiley_si_cf.py` | 带会话的 SI 下载，复用 `discover()` 产出 | 单元测试 + 真实网络 |

### 4.3 数据流

```
[发现]  Crossref → request_url 列表（每个候选一个备选文件名）
   ↓
[判定]  cf_session.is_usable()  ── 不可用 ──→ cf_browser.acquire()
   ↓ 可用                                          ↓
[下载]  Session(cookie, UA, proxy) → GET request_url → 流式写入 .part
   ↓ 403
[重试]  cf_browser.acquire() 重新获取一次 → 再下载
   ↓ 仍 403
[降级]  抛出 AccessDenied，记录原因，正文不受影响
```

---

## 5. 详细设计

### 5.1 `cf_session.py`

会话状态模型与持久化。

```python
@dataclass(frozen=True)
class CfSession:
    cookies: dict[str, str]      # name -> value
    user_agent: str              # navigator.userAgent 原值
    egress_ip: str               # 获取 cookie 时的公网出口 IP
    proxy: str                   # 获取 cookie 时使用的代理，"" 表示直连
    captured_at: float           # time.time()
    browser_name: str            # "chrome" | "edge"
    browser_version: str         # 完整版本号

def default_path() -> Path
def load(path: Path) -> CfSession | None
def save(path: Path, session: CfSession) -> None
def is_usable(session: CfSession | None, *, proxy: str,
              max_age: float = 1800.0) -> tuple[bool, str]
```

**`is_usable()` 判定顺序**（任一失败即返回 `(False, 原因)`）：

| 序 | 检查 | 失败原因文案 |
|---|---|---|
| 1 | `session is not None` | 尚未获取 SI 访问会话 |
| 2 | `time.time() - captured_at <= max_age` | 会话已超过 30 分钟，需要重新获取 |
| 3 | `session.proxy == proxy` | 代理配置已变更，需要重新获取 |
| 4 | 当前出口 IP == `session.egress_ip` | 网络出口已变更，需要重新获取 |
| 5 | 当前浏览器版本 == `session.browser_version` | 浏览器已更新，UA 变化，需要重新获取 |

`max_age` 默认 30 分钟是保守值。依据：实测声明 2027 年到期的 cookie 在 2 小时后失效，无法预测真实寿命，因此宁可多获取一次。出口 IP 与浏览器版本检查是真正的硬失效条件。

**持久化**：复用 `credentials._crypt()` 的 DPAPI 加密（`CRYPTPROTECT_UI_FORBIDDEN`，绑定当前 Windows 用户），文件格式沿用 `elsevier.credentials.json` 的版本化结构：

```json
{
  "version": 1,
  "protection": "windows-dpapi-current-user",
  "ciphertext": "<base64>"
}
```

默认位置 `%LOCALAPPDATA%\PaperDownloader\wiley_cf.json`（`settings_path().with_name("wiley_cf.json")`）。

DPAPI 绑定当前用户意味着 **cookie 天然不可跨机器、跨用户迁移**。这符合 C4 约束，也是安全收益。

### 5.2 `cf_browser.py`

浏览器自动化，通过 Chrome DevTools Protocol 驱动。

#### 5.2.1 浏览器探测

按顺序查找，返回 `(Path, name)`：

| 序 | 探测方式 |
|---|---|
| 1 | 注册表 `HKLM\SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\chrome.exe` |
| 2 | `%ProgramFiles%\Google\Chrome\Application\chrome.exe` |
| 3 | `%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe` |
| 4 | `%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe`（用户级安装） |
| 5 | `HKLM\SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\msedge.exe` |
| 6 | `%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe` |
| 7 | `%ProgramFiles%\Microsoft\Edge\Application\msedge.exe` |

全部失败抛出 `EnvironmentError("需要安装 Chrome 或 Edge 才能获取 Wiley SI 访问权限")`。

版本号通过 `Path.version_info.file_version` 或 `--version` 子进程获取。实测 Chrome 与 Edge 的 CDP 接口一致，可互为备份。

#### 5.2.2 代理探测

```python
def resolve_proxy(configured: str) -> str:
```

优先级：`configured`（配置项）> 环境变量 `CF_PROXY` > 自动探测。

自动探测候选端口，逐个尝试 TCP 连接 `127.0.0.1:<port>`，超时 200 ms：

```
7897, 7890, 1080, 10809, 10808, 8889, 8080, 3128
```

7897 是 Clash Verge 的混合端口，并非标准值；其他代理软件的默认端口各不相同，因此必须可配置而非写死。

全部不可达时返回 `""`，表示直连。此时仍继续尝试——在某些网络环境下直连可以工作（例如目标机器位于能正常访问的地区，或已有其他网络路径）。若下载阶段返回 403，则明确提示需要代理。

#### 5.2.3 CDP 交互流程

```
1. 分配空闲端口
   - 绑定 socket 到 ("127.0.0.1", 0) 取得端口号后立即关闭
   - 存在理论竞态，实践中可接受；失败时在 9300–9399 随机重试 3 次

2. 创建临时 profile 目录
   - tempfile.mkdtemp(prefix="pd-cf-")
   - 必须在 finally 中递归清理

3. 启动浏览器
   chrome --remote-debugging-port=<port>
          --user-data-dir=<temp>
          --no-first-run --no-default-browser-check
          --disable-background-networking
          初始 URL: about:blank
   - 禁止使用 --headless（实测无法通过校验）
   - stdin/stdout/stderr 全部 DEVNULL（见 6.1）

4. 等待 DevTools 端点就绪
   - 轮询 GET http://127.0.0.1:<port>/json/version
   - 间隔 500 ms，上限 60 次
   - 取 webSocketDebuggerUrl

5. 建立 WebSocket 连接（websocket-client）

6. Target.createTarget(url=文章页)
   Target.attachToTarget(flatten=True) → sessionId

7. 轮询校验状态
   - Runtime.evaluate("document.title")
   - 间隔 3 s，上限 150 s
   - title 不再匹配 "Just a moment|请稍候|Performing security" 即视为通过

8. 导出状态
   - Storage.getCookies()            ← 必须用 Browser 域，不是 Network 域
   - Runtime.evaluate("navigator.userAgent")
   - 用同一代理请求 https://api.ipify.org?format=json 取出口 IP

9. 关闭
   - 发送 Browser.close，等待进程退出，超时则 terminate
   - 清理临时 profile 目录
```

**第 8 步的坑**：`Network.getCookies` 在 Browser target 上不存在，调用会返回 `-32601 'Network.getCookies' wasn't found`。必须使用 `Storage.getCookies`（无参数，返回全部 cookie），或在 page target 上先 `Network.enable`。推荐前者。

#### 5.2.4 对外接口

```python
@dataclass
class AcquireResult:
    session: CfSession | None
    reason: str            # 失败原因，中文，可直接展示给用户

def find_browser() -> tuple[Path, str, str]          # (exe, name, version)
def resolve_proxy(configured: str) -> str
def acquire(doi_or_url: str, *, proxy: str, timeout: float = 180.0) -> AcquireResult
```

`acquire()` 是唯一对外入口，内部完成 5.2.3 全流程。所有异常转换为 `AcquireResult.reason`，不向上抛。

### 5.3 `wiley_si_cf.py`

下载逻辑，与 `wiley_supplements.fetch_attachment()` 的候选语义保持一致。

```python
def fetch_attachment(session: CfSession, candidates: list[dict],
                     directory: Path) -> dict
```

**流程**

```
1. 建立 Session
   s = requests.Session()
   s.trust_env = False                       # 与项目现有约定一致
   if session.proxy:
       s.proxies = {"http": session.proxy, "https": session.proxy}
   s.cookies.update(session.cookies)
   headers = {"User-Agent": session.user_agent, "Accept": "*/*",
              "Referer": "https://onlinelibrary.wiley.com/doi/<doi>"}

2. 按候选顺序尝试
   for cand in candidates:
       url = cand["request_url"]
       target = directory / cand["file"]
       response = s.get(url, headers=headers, timeout=(15, 120), stream=True)
       if response.status_code == 403:  记录并试下一个候选
       if response.status_code != 200:  记录并试下一个候选
       流式写入 .part，同步累计 sha256 与前 4096 字节

3. 校验（复用现有函数）
   _looks_html(prefix)              → AccessDenied("返回 HTML 登录或错误页面")
   is_valid_pdf(path)               → ValueError("补充材料 PDF 不完整")
   Content-Length 一致性             → ValueError("传输不完整")
   大小上限 150 MB                   → ValueError("补充材料超过 150 MB")

4. 原子替换
   .part.replace(target)

5. 返回
   {**{k: v for k, v in cand.items() if k != "request_url"},
    "status": "success", "bytes": size, "sha256": digest.hexdigest()}
```

**与现有实现的一致性要求**

- 候选顺序、失败继续下一个候选的行为，必须与 `wiley_supplements.fetch_attachment()` 第 457 行一致。
- 返回的 dict 结构必须与 `download()` 第 435 行一致，以便 `_process()` 第 494–495 行无差别写入 manifest。
- `.part` 命名与清理必须与 `download()` 第 402 行一致。

### 5.4 接入点

唯一需要改动的现有文件是 `paper_downloader/wiley.py`，在第 468–496 行的 SI 循环内增加回退分支：

```python
for index, candidates in enumerate(groups):
    _check_cancel(client.event)
    if candidates[0]["status"] == "manual_required":
        manual_total += 1
        continue
    try:
        asset = si.fetch_attachment(client, candidates, directory, old_assets)
    except AccessDenied as exc:
        if client.config.si_mode in {"auto", "browser"}:
            asset = _fetch_via_browser(client, candidates, directory, exc)
        else:
            raise
    ...
```

`_fetch_via_browser()` 是本文件内新增的私有函数，职责：

1. `cf_session.load()` + `is_usable()`
2. 不可用则 `cf_browser.acquire()`
3. 成功则 `wiley_si_cf.fetch_attachment()`
4. 下载遇 403 则重新 `acquire()` 一次后重试
5. 仍失败则抛 `AccessDenied`，附带明确原因

**不改动的部分**：`_Client.__init__` 的 `trust_env = False`、`_Client.request()`、`discover()`、`fetch_attachment()`、`download()`、`_validate()`、`reuse()` 全部保持原样。

---

## 6. 打包与可移植性

### 6.1 无窗口模式的子进程坑

`PaperDownloader.spec` 第 30 行 `console=False`。此模式下进程没有标准流句柄，`subprocess.Popen(..., stdout=subprocess.PIPE)` 会失败或挂起。

**必须**：

```python
subprocess.Popen(args,
                 stdin=subprocess.DEVNULL,
                 stdout=subprocess.DEVNULL,
                 stderr=subprocess.DEVNULL,
                 creationflags=subprocess.CREATE_NO_WINDOW)   # 可选，避免闪黑框
```

CDP 通信走 WebSocket 回环，不依赖子进程 stdio，因此 DEVNULL 不影响功能。

### 6.2 依赖变更

| 文件 | 变更 |
|---|---|
| `requirements.txt` | 新增 `websocket-client==1.8.0` |
| `requirements-build.txt` | 无需改（`-r requirements.txt` 已传递） |
| `PaperDownloader.spec` | `hiddenimports` 由 `[]` 改为 `["websocket"]` |

该版本与 Python 3.12 兼容，无需额外原生依赖。

### 6.3 `sys.executable` 不可用于启动脚本

打包后 `sys.executable` 指向 EXE 自身。任何需要「用 Python 跑一段脚本」的逻辑（例如当前验证用的 `node _grab.js`）在打包环境中不可用。CDP 客户端必须用 Python 原生实现，这已在 5.2.3 设计中体现。

### 6.4 环境依赖矩阵

目标机器需要满足：

| 依赖 | 必需性 | 检测方式 | 缺失时的行为 |
|---|---|---|---|
| Windows 10/11 | 必需 | 平台判断 | 方案不可用 |
| Chrome 或 Edge | 必需 | 5.2.1 探测 | 提示安装，SI 降级跳过 |
| 可用代理 | 视网络而定 | 5.2.2 探测 | 尝试直连，403 则提示配置代理 |
| 桌面会话 | 必需 | 无可靠检测，靠失败反馈 | 提示需要可见桌面 |
| 写入 `%LOCALAPPDATA%` | 必需 | 尝试创建目录 | 提示权限问题 |

### 6.5 跨机器迁移结论

| 项目 | 能否迁移 | 说明 |
|---|---|---|
| EXE 本体 | ✅ | 含 CDP 客户端，可正常启动 |
| `wiley_cf.json` | ❌ | DPAPI 绑定用户；且 IP/UA 均不同 |
| 代理配置 | ⚠️ | 需重新配置，端口可能不是 7897 |
| 期刊目录 `journals.json` | ✅ | 已打包进 EXE（spec 第 9 行） |
| 设置 `settings.json` | ⚠️ | 每机器独立，`%LOCALAPPDATA%` |

**核心结论**：cookie 永远不能预置。每台新机器首次使用时，用户需执行一次「获取 SI 访问权限」，之后在会话有效期内（实测约 30 分钟到 2 小时）可连续下载。

### 6.6 `.gitignore` 补充

现有第 27 行 `*_cookies.json` 无法匹配 `_cf_cookies2.json` 这类文件名（需 `_cookies2.json`）。建议补充：

```gitignore
# Wiley Cloudflare session state
wiley_cf.json
*.cf_session.json
_cf_cookies*.json
```

---

## 7. 配置设计

`WileyConfig`（`wiley.py` 第 51 行）新增字段，全部有默认值，不影响现有构造调用：

```python
si_mode: str = "direct"       # "direct" | "auto" | "browser" | "off"
cf_proxy: str = ""            # 空 = 自动探测（5.2.2）
cf_session_path: str = ""     # 空 = %LOCALAPPDATA%\PaperDownloader\wiley_cf.json
cf_max_age: float = 1800.0    # 会话最长复用时长（秒）
```

**`si_mode` 语义**

| 值 | 行为 | 用途 |
|---|---|---|
| `direct` | 只走现有直连路径（**默认，向后兼容**） | 有机构 IP 授权的环境 |
| `auto` | 先直连，遇 403 回退浏览器会话 | **推荐** |
| `browser` | 只走浏览器会话 | 直连必失败的环境 |
| `off` | 不下 SI | 无 SI 需求 |

默认值选 `direct` 而非 `auto`，理由是保证升级后行为完全不变；用户显式开启后才启用新通道。

GUI 侧在 Wiley 选项区增加：
- 下拉框「SI 下载方式」（四选一）
- 输入框「代理地址」（占位符 `留空自动探测`）
- 按钮「获取 SI 访问权限」，点击后执行 `cf_browser.acquire()` 并显示结果

---

## 8. 错误处理与降级

### 8.1 错误分类

| 场景 | 异常类型 | 用户可见文案 |
|---|---|---|
| 未找到浏览器 | `EnvironmentError` | 需要安装 Chrome 或 Edge 才能获取 Wiley SI 访问权限 |
| 代理不可达 | `EnvironmentError` | 未检测到可用代理，Wiley SI 下载需要代理；已跳过 SI |
| 校验超时 | `AccessDenied` | Wiley 安全校验未在 150 秒内完成，请重试 |
| 会话失效（403） | 自动重取一次 | 首次静默重试；再失败提示重新获取 |
| 浏览器启动失败 | `EnvironmentError` | 无法启动浏览器（可能被安全软件拦截） |
| 权限不足 | `EnvironmentError` | 无法写入会话文件，请检查目录权限 |

### 8.2 降级原则

- **SI 失败绝不阻断正文**。现有代码在 `_process()` 第 502–508 行已实现「正文成功 + SI 失败 = `partial`」的状态合成，新通道沿用该逻辑。
- 环境完全不满足时（无浏览器/无代理），`si_mode` 自动按 `off` 处理，在 `record["errors"]` 中写入原因，并在批次结束时汇总提示。
- 一次批次内只允许一次自动重取 cookie（避免在失效循环中反复弹窗）。

### 8.3 用户体验

「获取 SI 访问权限」会弹出真实浏览器窗口，持续 3–10 秒后自动关闭。需要在 GUI 上明确提示，避免用户以为程序异常。

---

## 9. 测试计划

### 9.1 单元测试（新增 `tests/test_cf_session.py`）

| 用例 | 覆盖 |
|---|---|
| `is_usable(None)` | 返回 False，原因正确 |
| 超龄会话 | `max_age` 边界（`==`、`>`） |
| 代理变更 | `session.proxy != proxy` |
| 出口 IP 变更 | mock `egress_ip` 查询 |
| 浏览器版本变更 | mock 版本探测 |
| 全部通过 | 返回 `(True, "")` |
| 加密往返 | `save()` → `load()` 字段完全一致 |
| 文件损坏 | 返回 `None`，不抛异常 |

### 9.2 单元测试（新增 `tests/test_cf_browser.py`）

| 用例 | 覆盖 |
|---|---|
| 浏览器探测 | mock `Path.exists` / 注册表，验证优先级顺序 |
| 全部缺失 | 抛 `EnvironmentError`，文案正确 |
| 代理探测 | mock `socket.create_connection`，验证候选顺序与超时 |
| 全部不可达 | 返回 `""` |
| 端口分配 | 多次调用不返回同一端口 |

### 9.3 单元测试（新增 `tests/test_wiley_si_cf.py`）

| 用例 | 覆盖 |
|---|---|
| 首个候选成功 | 不请求第二个候选 |
| 首个候选 403 | 继续第二个候选 |
| 全部候选 403 | 抛 `AccessDenied`，消息含候选计数 |
| HTML 响应 | 抛 `AccessDenied` |
| PDF 不完整 | 抛 `ValueError` |
| 返回结构 | 与 `download()` 的 key 集合一致 |
| `.part` 清理 | 异常后无残留 |

### 9.4 集成测试（手动触发，标记 `@unittest.skipUnless(os.environ.get("PD_LIVE_CF"))`）

用 DOI `10.1002/anie.202103151` 跑完整链路，断言：

- `discover()` 返回 `status == "complete"`
- `wiley_si_cf.fetch_attachment()` 返回 `bytes == 3427376`
- `is_valid_pdf()` 通过
- 文件末尾含 `%%EOF`

### 9.5 回归

`build.py` 第 33 行会执行 `python -m unittest discover -s tests -v`，新增测试须全部通过。现有 `tests/test_download_direct_network.py` 断言 `proxies == {}`，该测试覆盖的是 `_Client`，新通道独立 session 不影响它——需确认新代码没有修改 `_Client` 的任何行为。

### 9.6 EXE 自检扩展

`app.py` 的 `self_test()` 增加环境探测项，输出到 JSON：

```json
{
  "wiley_cf": {
    "browser_found": true,
    "browser_name": "chrome",
    "browser_version": "158.0.8127.37",
    "proxy_reachable": true,
    "proxy": "http://127.0.0.1:7897",
    "session_file_writable": true
  }
}
```

这样 EXE 拷到新机器后，先跑 `PaperDownloader.exe --self-test report.json` 即可判断环境是否满足，无需实际下载。

---

## 10. 风险登记

| 编号 | 风险 | 影响 | 缓解 |
|---|---|---|---|
| R1 | Cloudflare 升级校验算法 | 方案整体失效 | 无法预防；保持 `si_mode=direct` 默认，失败只降级不影响正文 |
| R2 | cookie 寿命不可预测（实测 2 小时） | 大批量任务中途失败 | 403 自动重取一次；批次内缓存复用 |
| R3 | 用户环境无代理 | SI 完全不可用 | 启动时探测并明确提示；EXE 自检提前暴露 |
| R4 | 企业策略禁用 `--remote-debugging-port` | 浏览器无法启动 | 明确报错；无法绕过 |
| R5 | 安全软件拦截浏览器启动 | 同上 | 明确报错并提示 |
| R6 | 频繁弹窗影响体验 | 用户反感 | 会话缓存 30 分钟；仅在失效时弹 |
| R7 | cookie 落盘泄露 | 账号风险 | DPAPI 加密；不跨机器迁移 |
| R8 | Wiley 认定自动化访问违规 | 服务条款风险 | 请求间隔沿用现有 10–60 秒限制；仅在 SI 下载时使用 |
| R9 | `websocket-client` 打包遗漏 | EXE 运行时 `ImportError` | spec `hiddenimports`；EXE 自检覆盖 |

---

## 11. 实施顺序

分五个阶段，每阶段可独立验收：

| 阶段 | 内容 | 验收标准 | 预估 |
|---|---|---|---|
| P1 | `cf_session.py` + 手动获取脚本 | 用现成 cookie 文件能下载成功 SI | 0.5 天 |
| P2 | `cf_browser.py` 自动化获取 | 一条命令完成获取 + 下载，无需手工导出 | 1.5 天 |
| P3 | `wiley_si_cf.py` + 接入 `_process()` | 批量任务中 SI 自动回退成功 | 1 天 |
| P4 | 打包改造 + EXE 自检 | 新机器上 `--self-test` 通过，实跑成功 | 1 天 |
| P5 | GUI 配置项 + 文档 | 四档 `si_mode` 可切换 | 0.5 天 |

**P1 已验证可行**。实测组合「`si.discover()` 复用 + 独立 cookie 会话 + 显式 7897 代理」输出：

```
discover: complete | candidates: 1
  200 application/pdf  3427376B  anie202103151-sup-0001-misc_information.pdf
  -> saved SI_61b5046ff3ab4c369d43.pdf | 完整PDF: True
```

---

## 12. 备选方案对比

| 方案 | 可行性 | 维护成本 | 结论 |
|---|---|---|---|
| 纯 requests + cookie 重放 | 需先有 cookie，获取仍需浏览器 | 低 | 本方案的下载层，采用 |
| 浏览器扩展导出 cookie | 需用户手动装扩展 | 中 | 体验差，不采用 |
| Playwright / Selenium 全自动 | 可行，但增加 ~200 MB 依赖 | 中 | 依赖过重，且同样需要非无头模式 |
| 直接 CDP（本方案） | 可行，仅需 `websocket-client` | 低 | **采用** |
| 逆向 Cloudflare JS 挑战 | 理论可行 | 极高，随时失效 | 不采用 |
| 放弃 SI，只下正文 | 可行 | 无 | 作为降级路径保留 |

---

## 13. 本地验证产物

设计验证过程在工作区产生的文件均由 `.gitignore` 排除，不会进入版本库：

| 文件 | 说明 | 状态 |
|---|---|---|
| `_cf_cookies*.json` | 验证用 cookie（含有效凭据） | 已忽略，建议用后删除 |
| `anie*_SI_*.pdf` | 验证下载的 SI 样本 | 已忽略 |
| `outputs/` | 批量验证的下载结果 | 已忽略 |
| `security_best_practices_report.md` | 含本机路径的审查笔记 | 已忽略 |
