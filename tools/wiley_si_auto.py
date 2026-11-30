"""命令行：下载 Wiley 补充材料（SI）。

复用包内实现，不重复业务逻辑：
    paper_downloader.cf_browser   浏览器探测、代理探测、CDP 采集会话
    paper_downloader.cf_session   会话加密存储与失效判定
    paper_downloader.wiley_si_cf  从文章页发现附件、带会话下载与校验

用法：
    python tools/wiley_si_auto.py <DOI> [输出目录]

代理端口不写死：留空则按「环境变量 → 系统代理 → 常见端口扫描」自动探测，
也可以用 --proxy 显式指定，例如 --proxy 127.0.0.1:10809。
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from paper_downloader import cf_browser, cf_session, wiley_si_cf  # noqa: E402
from paper_downloader.downloader import AccessDenied  # noqa: E402


def _acquire(doi: str, proxy: str, timeout: float) -> object | None:
    """获取会话并落盘；失败返回 None。"""
    started = time.time()
    result = cf_browser.acquire(doi, proxy=proxy, timeout=timeout, on_log=print)
    if not result.ok:
        print(f"获取失败：{result.reason}")
        return None
    print(f"已获取会话（{time.time() - started:.1f} 秒）")
    try:
        cf_session.save(result.session)
    except (OSError, ValueError) as exc:
        print(f"会话无法保存到磁盘（本次仍可用）：{exc}")
    return result.session


def _download(session, doi: str, output: Path) -> dict | None:
    """先按文章页上的真实链接下载，页面上没有链接时给出明确提示。"""
    candidates = wiley_si_cf.discover(session, doi)
    if not candidates:
        print("文章页没有列出可下载的附件，可能该论文没有补充材料。")
        return None
    print(f"发现 {len(candidates)} 个附件：")
    for item in candidates:
        print(f"  - {item['file']}")
    return wiley_si_cf.fetch_attachment(session, candidates, output)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="下载 Wiley 补充材料（SI）")
    parser.add_argument("doi", help="论文 DOI，例如 10.1002/anie.202103151")
    parser.add_argument("output", nargs="?", default="_si_out", help="保存目录，默认 _si_out")
    parser.add_argument("--proxy", default="", help="代理地址，留空自动探测（端口随机器不同）")
    parser.add_argument("--refresh", action="store_true", help="忽略已保存的会话，强制重新获取")
    parser.add_argument("--timeout", type=float, default=180.0, help="浏览器校验超时秒数")
    args = parser.parse_args(argv)

    output = Path(args.output)
    output.mkdir(parents=True, exist_ok=True)

    proxy = cf_browser.resolve_proxy(args.proxy)
    print(f"代理：{proxy or '直连'}")

    session = None if args.refresh else cf_session.load()
    usable, reason = cf_session.is_usable(session, proxy=proxy)
    if usable:
        print(f"复用会话：{cf_session.describe(session)}")
    else:
        print(f"{reason}正在获取…")
        session = _acquire(args.doi, proxy, args.timeout)
        if session is None:
            return 1

    try:
        asset = _download(session, args.doi, output)
    except AccessDenied as exc:
        print(f"下载被拒绝：{exc}")
        print("会话可能已失效，尝试重新获取后重试…")
        session = _acquire(args.doi, proxy, args.timeout)
        if session is None:
            return 1
        try:
            asset = _download(session, args.doi, output)
        except AccessDenied as retry_exc:
            print(f"仍然失败：{retry_exc}")
            return 1

    if asset is None:
        return 2
    target = output / asset["file"]
    print(f"成功：{target}  {asset['bytes']} 字节")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
