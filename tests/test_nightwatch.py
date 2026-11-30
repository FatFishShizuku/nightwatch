#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""nightwatch 的单元测试：不连网，用假的抓取器跑。"""

import io
import unittest
from contextlib import redirect_stdout

import nightwatch as nw


class FakeFetcher:
    """按 URL 返回事先准备好的结果，用来替掉真的网络请求。"""

    def __init__(self, table):
        self.table = table
        self.calls = []

    def fetch(self, url, want_body=False):
        self.calls.append(url)
        entry = self.table.get(url)
        if entry is None:
            return None, url, "FakeFetcher: 没这一个", 0.0
        status, final_url, body = entry
        return status, final_url, (body if want_body else ""), 0.01


class ClassifyTest(unittest.TestCase):
    def test_ok(self):
        res = nw.classify("https://a/x", 200, "https://a/x", 0.1)
        self.assertEqual(res.state, nw.OK)
        self.assertFalse(res.dead)

    def test_redirect_when_final_url_differs(self):
        res = nw.classify("https://a/x", 200, "https://a/y", 0.1)
        self.assertEqual(res.state, nw.REDIRECT)

    def test_broken_on_404(self):
        res = nw.classify("https://a/x", 404, "https://a/x", 0.1)
        self.assertEqual(res.state, nw.BROKEN)
        self.assertTrue(res.dead)

    def test_error_when_no_status(self):
        res = nw.classify("https://a/x", None, "https://a/x", 0.1, note="超时")
        self.assertEqual(res.state, nw.ERROR)
        self.assertTrue(res.dead)


class NormaliseTest(unittest.TestCase):
    def test_adds_scheme_and_slash(self):
        self.assertEqual(nw.normalise_base("nyacchan.qzz.io"), "https://nyacchan.qzz.io/")

    def test_keeps_existing_scheme(self):
        self.assertEqual(nw.normalise_base("http://a.b/c/"), "http://a.b/c/")

    def test_rejects_empty(self):
        with self.assertRaises(SystemExit):
            nw.normalise_base("   ")


class SameSiteTest(unittest.TestCase):
    def test_www_is_same(self):
        self.assertTrue(nw.same_site("https://www.a.com/x", "https://a.com/y"))

    def test_other_host_is_not(self):
        self.assertFalse(nw.same_site("https://a.com", "https://b.com"))


class DedupeTest(unittest.TestCase):
    def test_keeps_order(self):
        self.assertEqual(nw.dedupe(["b", "a", "b", "c"]), ["b", "a", "c"])

    def test_empty(self):
        self.assertEqual(nw.dedupe([]), [])


class TidyTest(unittest.TestCase):
    def test_unescapes_and_squeezes(self):
        self.assertEqual(nw.tidy("  A &amp;  B\n C "), "A & B C")

    def test_plain(self):
        self.assertEqual(nw.tidy("标题"), "标题")


class DiscoverTest(unittest.TestCase):
    def test_reads_sitemap(self):
        fetcher = FakeFetcher({
            "https://a.com/sitemap.xml": (
                200, "https://a.com/sitemap.xml",
                "<urlset><url><loc>https://a.com/1</loc></url>"
                "<url><loc>https://a.com/2</loc></url></urlset>",
            )
        })
        pages, source = nw.discover(fetcher, "https://a.com/", lambda m: None)
        self.assertEqual(source, "sitemap.xml")
        self.assertEqual(pages, ["https://a.com/1", "https://a.com/2"])

    def test_falls_back_to_atom(self):
        fetcher = FakeFetcher({
            "https://a.com/sitemap.xml": (404, "https://a.com/sitemap.xml", ""),
            "https://a.com/atom.xml": (
                200, "https://a.com/atom.xml",
                '<feed><link href="https://a.com/p1.html"/></feed>',
            ),
        })
        pages, source = nw.discover(fetcher, "https://a.com/", lambda m: None)
        self.assertEqual(source, "atom.xml")
        self.assertEqual(pages, ["https://a.com/p1.html"])

    def test_falls_back_to_homepage(self):
        fetcher = FakeFetcher({
            "https://a.com/sitemap.xml": (404, "https://a.com/sitemap.xml", ""),
            "https://a.com/atom.xml": (404, "https://a.com/atom.xml", ""),
            "https://a.com/": (200, "https://a.com/", '<a href="/about/">关于</a>'),
        })
        pages, source = nw.discover(fetcher, "https://a.com/", lambda m: None)
        self.assertEqual(source, "homepage")
        self.assertEqual(pages, ["https://a.com/about/"])


class RenderTest(unittest.TestCase):
    def _report(self, dead):
        return {
            "site": "https://a.com/",
            "generated_at": "2026-11-30T22:00:00",
            "source": "sitemap.xml",
            "pages_checked": 2,
            "assets_checked": 0,
            "dead": dead,
            "results": dead,
        }

    def test_all_alive(self):
        text = nw.render(self._report([]))
        self.assertIn("全部 2 个都在。", text)

    def test_lists_dead(self):
        dead = [{"url": "https://a.com/x", "code": "page", "state": nw.BROKEN,
                 "status": 404, "final_url": "https://a.com/x", "elapsed_ms": 5, "note": ""}]
        text = nw.render(self._report(dead))
        self.assertIn("有 1 个没应声", text)
        self.assertIn("404", text)
        self.assertIn("https://a.com/x", text)

    def test_error_without_status_shows_note(self):
        dead = [{"url": "https://a.com/y", "code": "image", "state": nw.ERROR,
                 "status": None, "final_url": "https://a.com/y", "elapsed_ms": 5, "note": "超时"}]
        text = nw.render(self._report(dead))
        self.assertIn("图片  超时  https://a.com/y", text)


class MainTest(unittest.TestCase):
    def test_strict_exits_one_when_dead(self):
        args = nw.build_parser().parse_args(["https://a.com", "--strict"])
        original = nw.run
        nw.run = lambda _args: {"site": "https://a.com/", "generated_at": "x",
                                "source": "sitemap.xml", "pages_checked": 1,
                                "assets_checked": 0,
                                "dead": [{"url": "https://a.com/x", "code": "page",
                                          "state": nw.BROKEN, "status": 404,
                                          "final_url": "https://a.com/x",
                                          "elapsed_ms": 1, "note": ""}],
                                "results": []}
        try:
            with redirect_stdout(io.StringIO()):
                self.assertEqual(nw.main(["https://a.com", "--strict"]), 1)
        finally:
            nw.run = original
        self.assertEqual(args.url, "https://a.com")

    def test_clean_exits_zero(self):
        original = nw.run
        nw.run = lambda _args: {"site": "https://a.com/", "generated_at": "x",
                                "source": "sitemap.xml", "pages_checked": 1,
                                "assets_checked": 0, "dead": [], "results": []}
        try:
            with redirect_stdout(io.StringIO()):
                self.assertEqual(nw.main(["https://a.com"]), 0)
        finally:
            nw.run = original


if __name__ == "__main__":
    unittest.main(verbosity=2)
