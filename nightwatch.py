#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""nightwatch - 博客守夜人

一个只用标准库的小工具：把博客的 sitemap 拆开，逐页探一遍，
顺手查页面里的图片和外链，最后给一张人看的表。

    python nightwatch.py https://nyacchan.qzz.io
    python nightwatch.py https://nyacchan.qzz.io --images --json report.json

不装依赖，不写配置，一条命令就跑完。
"""

from __future__ import annotations

import argparse
import concurrent.futures
import datetime as _dt
import html
import json
import re
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Iterable
from urllib.parse import urljoin, urlparse

__version__ = "1.0.0"
USER_AGENT = f"nightwatch/{__version__} (+https://github.com/FatFishShizuku)"

DEFAULTS = {
    "timeout": 10.0,
    "workers": 8,
    "retries": 1,
}

# 状态怎么叫
OK = "ok"
REDIRECT = "redirect"
BROKEN = "broken"
ERROR = "error"

LOC_RE = re.compile(r"<loc>\s*(.*?)\s*</loc>", re.I | re.S)
IMG_RE = re.compile(r"<img\b[^>]*?\bsrc\s*=\s*[\"']([^\"']+)[\"']", re.I)
A_RE = re.compile(r"<a\b[^>]*?\bhref\s*=\s*[\"']([^\"']+)[\"']", re.I)
TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)


@dataclass
class Result:
    url: str
    status: int | None = None
    state: str = ERROR
    final_url: str = ""
    elapsed: float = 0.0
    note: str = ""
    code: str = "page"

    @property
    def dead(self) -> bool:
        return self.state in (BROKEN, ERROR)

    def as_dict(self) -> dict:
        return {
            "url": self.url,
            "code": self.code,
            "state": self.state,
            "status": self.status,
            "final_url": self.final_url,
            "elapsed_ms": round(self.elapsed * 1000),
            "note": self.note,
        }


class Fetcher:
    """带超时、重试和重定向追踪的最小 HTTP 客户端。"""

    def __init__(self, timeout: float = DEFAULTS["timeout"], retries: int = DEFAULTS["retries"]):
        self.timeout = timeout
        self.retries = retries
        self._opener = urllib.request.build_opener()

    def fetch(self, url: str, want_body: bool = False) -> tuple[int | None, str, str, float]:
        """返回 (状态码, 最终 URL, 正文片段, 耗时秒)。出错时状态码为 None。"""
        last_err = ""
        started = time.monotonic()
        for attempt in range(self.retries + 1):
            req = urllib.request.Request(url, headers={
                "User-Agent": USER_AGENT,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            })
            try:
                with self._opener.open(req, timeout=self.timeout) as resp:
                    body = ""
                    if want_body:
                        raw = resp.read(400_000)
                        body = raw.decode(_charset(resp.headers.get_content_charset()), "replace")
                    return resp.status, resp.geturl(), body, time.monotonic() - started
            except urllib.error.HTTPError as exc:
                # 404 / 5xx 的页面里也有内容，标题和死链说不定就藏在里面
                body = ""
                if want_body:
                    body = _read_quietly(exc)
                return exc.code, url, body, time.monotonic() - started
            except Exception as exc:  # 连接超时、DNS、TLS 都落这儿
                last_err = f"{type(exc).__name__}: {exc}"
                if attempt < self.retries:
                    time.sleep(0.8 * (attempt + 1))
        return None, url, last_err, time.monotonic() - started


def _charset(raw: str | None) -> str:
    return raw or "utf-8"


def _read_quietly(exc) -> str:
    try:
        return exc.read(400_000).decode("utf-8", "replace")
    except Exception:
        return ""


def tidy(text: str) -> str:
    """把标题里的 HTML 实体和多余空白收拾掉。"""
    return html.unescape(re.sub(r"\s+", " ", text)).strip()


def classify(url: str, status: int | None, final_url: str, elapsed: float, note: str = "", code: str = "page") -> Result:
    res = Result(url=url, status=status, final_url=final_url or url, elapsed=elapsed, note=note, code=code)
    if status is None:
        res.state = ERROR
    elif 200 <= status < 300:
        res.state = REDIRECT if final_url and final_url != url else OK
    else:
        res.state = BROKEN
    return res


def probe(fetcher: Fetcher, url: str, want_body: bool = False) -> tuple[Result, str]:
    status, final_url, body, elapsed = fetcher.fetch(url, want_body=want_body)
    return classify(url, status, final_url, elapsed, note="" if status is not None else body), body


def same_site(a: str, b: str) -> bool:
    ha, hb = urlparse(a).netloc.lower(), urlparse(b).netloc.lower()
    return ha.removeprefix("www.") == hb.removeprefix("www.")


def discover(fetcher: Fetcher, base: str, log) -> tuple[list[str], str]:
    """按 sitemap → atom → 首页链接 的顺序找出要探的页面。"""
    base = base.rstrip("/") + "/"
    for candidate in ("sitemap.xml", "atom.xml"):
        url = urljoin(base, candidate)
        res, body = probe(fetcher, url, want_body=True)
        if res.dead or not body:
            log(f"  {candidate}: 没拿到（{res.state} {res.status or res.note}）")
            continue
        if candidate == "sitemap.xml":
            locs = [m.group(1) for m in LOC_RE.finditer(body)]
            if locs:
                return locs, "sitemap.xml"
        else:
            locs = re.findall(r"<link\s+href=\"([^\"]+)\"", body)
            locs = [u for u in locs if urlparse(u).path not in ("", "/")]
            if locs:
                return locs, "atom.xml"
        log(f"  {candidate}: 拿到了但里面没链接")
    res, body = probe(fetcher, base, want_body=True)
    locs = [urljoin(base, m.group(1)) for m in A_RE.finditer(body)] if body else []
    return locs, "homepage"


def run(args) -> dict:
    log = (lambda msg: print(msg, file=sys.stderr)) if not args.quiet else (lambda msg: None)
    fetcher = Fetcher(timeout=args.timeout, retries=args.retries)
    base = normalise_base(args.url)

    log(f"nightwatch 出门了，盯 {base}")
    started = _dt.datetime.now()
    pages, source = discover(fetcher, base, log)
    pages = dedupe([p for p in pages if not p.endswith(".json")])
    if args.limit:
        pages = pages[: args.limit]
    log(f"  从 {source} 拿到 {len(pages)} 个页面")

    results: list[Result] = []
    bodies: dict[str, str] = {}

    def check_page(url: str) -> Result:
        res, body = probe(fetcher, url, want_body=True)
        if body:
            bodies[url] = body
            m = TITLE_RE.search(body)
            if m:
                res.note = tidy(m.group(1))[:80]
        return res

    with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
        for res in pool.map(check_page, pages):
            results.append(res)
            log(f"  [{res.state:>8}] {res.status or '-'} {res.url}")

    page_like = {r.url: r for r in results if not r.dead}

    # 页面里引用到的资源：图片、外链
    assets: list[Result] = []
    if args.images or args.links:
        wanted: dict[str, str] = {}
        for url, body in bodies.items():
            if args.images:
                for src in IMG_RE.findall(body):
                    u = urljoin(url, src)
                    if urlparse(u).scheme in ("http", "https"):
                        wanted.setdefault(u, "image")
            if args.links:
                for href in A_RE.findall(body):
                    u = urljoin(url, href)
                    if not same_site(base, u) and urlparse(u).scheme in ("http", "https"):
                        wanted.setdefault(u, "link")
        log(f"  顺带查 {len(wanted)} 个图片/外链")

        def check_asset(item):
            url, kind = item
            res, _ = probe(fetcher, url)
            res.code = kind
            return res

        with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
            assets = list(pool.map(check_asset, wanted.items()))

    all_results = results + assets
    dead = [r for r in all_results if r.dead]
    report = {
        "site": base,
        "generated_at": started.isoformat(timespec="seconds"),
        "source": source,
        "pages_checked": len(results),
        "assets_checked": len(assets),
        "dead": [r.as_dict() for r in dead],
        "results": [r.as_dict() for r in all_results],
    }
    return report


def normalise_base(raw: str) -> str:
    raw = raw.strip()
    if not raw:
        raise SystemExit("得给个网址，比如 https://nyacchan.qzz.io")
    if "://" not in raw:
        raw = "https://" + raw
    return raw.rstrip("/") + "/"


def dedupe(items: Iterable[str]) -> list[str]:
    seen, out = set(), []
    for item in items:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


def render(report: dict) -> str:
    lines = []
    total = report["pages_checked"] + report["assets_checked"]
    dead = report["dead"]
    lines.append(f"守夜报告  {report['site']}")
    lines.append(f"时间      {report['generated_at']}")
    lines.append(f"来源      {report['source']}")
    lines.append(f"查过      {report['pages_checked']} 个页面、{report['assets_checked']} 个资源")
    lines.append("")
    if dead:
        lines.append(f"有 {len(dead)} 个没应声：")
        for item in dead:
            kind = {"page": "页面", "image": "图片", "link": "外链"}.get(item["code"], item["code"])
            detail = item["status"] if item["status"] is not None else item["note"] or "连不上"
            lines.append(f"  {kind}  {detail}  {item['url']}")
    else:
        lines.append(f"全部 {total} 个都在。")
    redirects = [r for r in report["results"] if r["state"] == REDIRECT]
    if redirects:
        lines.append("")
        lines.append(f"{len(redirects)} 个跳转了：")
        for item in redirects[:20]:
            lines.append(f"  {item['url']} -> {item['final_url']}")
        if len(redirects) > 20:
            lines.append(f"  ……还有 {len(redirects) - 20} 个")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="nightwatch",
        description="博客守夜人：把站里每一页探一遍，看看谁没应声。",
    )
    p.add_argument("url", help="站点根地址，比如 https://nyacchan.qzz.io")
    p.add_argument("--images", action="store_true", help="顺带查页面里的图片")
    p.add_argument("--links", action="store_true", help="顺带查指向别的站的外链")
    p.add_argument("--json", metavar="PATH", help="把完整结果写成 JSON")
    p.add_argument("--limit", type=int, default=0, help="最多查多少个页面")
    p.add_argument("--timeout", type=float, default=DEFAULTS["timeout"], help="单个请求超时秒数")
    p.add_argument("--workers", type=int, default=DEFAULTS["workers"], help="并发数")
    p.add_argument("--retries", type=int, default=DEFAULTS["retries"], help="失败重试次数")
    p.add_argument("--quiet", action="store_true", help="不打印过程")
    p.add_argument("--strict", action="store_true", help="有死链就以状态码 1 退出，方便接 CI")
    p.add_argument("--version", action="version", version=f"nightwatch {__version__}")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    report = run(args)
    if args.json:
        with open(args.json, "w", encoding="utf-8") as fh:
            json.dump(report, fh, ensure_ascii=False, indent=2)
        print(f"完整结果写进 {args.json}", file=sys.stderr)
    print(render(report))
    if args.strict and report["dead"]:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
