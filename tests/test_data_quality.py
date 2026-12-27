"""🧪 前置数据检查回归测试：全部数据源的正确性 + 完整性（2026-12-27）。

覆盖：
  ① 完整性：核心八源缺键 → error；status 非 success → warn；success 但
     关键载荷为空（quotes/indices/headlines/result）→ error；
  ② 正确性：价格 ≤0、|涨跌幅|>60%、成交额/家数负数、NaN/Inf、不可解析
     数值、javascript: 链接、空标题 → error；滞后/不可用源 → warn（不阻塞）；
  ③ 取数顺序：backup_sources 每条线候选类别优先级非递减（API/Feed 在前、
     抓取垫底），主源为结构化源的线不得以 scrape 打头（gov_policy 纯页面线除外）；
  ④ pipeline 接线：collect_all_data 尾部写入 data["_data_quality"]、
     OCTOPUS_DATA_QUALITY=0 时跳过；总结含「数据检查」行。
全部离线，不发网络请求。
"""
import importlib.util
import os
import sys
import types
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

sys.modules.setdefault("requests", types.SimpleNamespace())

REPO_ROOT = Path(__file__).parents[1]
OUTPUT_DIR = REPO_ROOT / "output"
if str(OUTPUT_DIR) not in sys.path:
    sys.path.insert(0, str(OUTPUT_DIR))

import backup_sources as bk  # noqa: E402
import data_quality as dq  # noqa: E402

MODULE_PATH = OUTPUT_DIR / "pipeline.py"
spec = importlib.util.spec_from_file_location("pipeline_under_data_quality_test", MODULE_PATH)
pipeline = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pipeline)

HKT = timezone(timedelta(hours=8))
TODAY = datetime.now(HKT).date()


def _today_str():
    return TODAY.isoformat()


def _ok_source(**extra):
    src = {"status": "success", "is_today": True, "content_date": _today_str()}
    src.update(extra)
    return src


def _healthy_data():
    """八核心源全部齐备且数值正常的最小样本（供正例）。"""
    return {
        "_freshness": {"total": 1, "summary": "内部键应被跳过"},
        "实时行情": _ok_source(quotes={
            "恒生指数": {"price": 26000.0, "change_pct": 0.46, "as_of": _today_str()},
        }),
        "A股大盘全景": _ok_source(
            indices=[{"code": "000001", "name": "上证指数", "price": 4100.0,
                      "chg_pct": -0.72, "amount": 1.2e12, "up": 1500, "down": 900, "flat": 100}],
            breadth={"up": 1500, "down": 900, "flat": 100},
            turnover={"total": 1.2e12},
            sectors={"leading": [{"name": "稀土", "chg_pct": 5.12, "up": 10, "down": 2}],
                     "lagging": [{"name": "视频媒体", "chg_pct": -9.34, "up": 1, "down": 9}]},
        ),
        "国家政策": _ok_source(headlines=[
            {"title": "国务院召开常务会议", "url": "https://www.gov.cn/x.htm",
             "date": _today_str()}]), 
        "港股名家频道": _ok_source(channels=[
            {"name": "测试频道", "videos": [
                {"title": "晨报", "url": "https://www.youtube.com/watch?v=x",
                 "time": _today_str()}]}]),
        "全球头条": _ok_source(headlines=[
            {"title": "港股午后走强", "url": "https://example.com/a"}]),
        "东财快讯": _ok_source(headlines=[
            {"title": "沪指收跌", "url": "https://example.com/b"}]),
        "热门榜单": _ok_source(markets={
            "A股": {"stocks": [{"code": "600519", "name": "贵州茅台", "price": 1500.0,
                                 "change_pct": 1.2, "amount": 3.0e9}]},
            "港股": {"stocks": []}, "美股": {"stocks": []},
        }),
        "港股量化": _ok_source(result={"available": True, "indices": [{"code": "^HSI"}]}),
    }


def _issue_kinds(report, source):
    for d in report["details"]:
        if d["source"] == source:
            return [(i["level"], i["kind"]) for i in d["issues"]]
    return None


class CompletenessTests(unittest.TestCase):
    def test_healthy_data_passes_all_cores(self):
        report = dq.check_all(_healthy_data(), today=TODAY)
        self.assertTrue(report["passed"], report["summary"])
        self.assertEqual(report["error_sources"], 0)
        for core in dq.CORE_SOURCES:
            self.assertEqual(_issue_kinds(report, core), [], core)

    def test_missing_core_source_is_error(self):
        data = _healthy_data()
        del data["热门榜单"]
        report = dq.check_all(data, today=TODAY)
        self.assertFalse(report["passed"])
        self.assertIn(("error", "missing"), _issue_kinds(report, "热门榜单"))

    def test_success_with_empty_payload_is_error(self):
        data = _healthy_data()
        data["实时行情"] = _ok_source(quotes={})
        data["A股大盘全景"] = _ok_source(indices=[])
        data["全球头条"] = _ok_source(headlines=[])
        data["港股量化"] = _ok_source(result={})
        report = dq.check_all(data, today=TODAY)
        for src in ("实时行情", "A股大盘全景", "全球头条", "港股量化"):
            kinds = [k for _lv, k in _issue_kinds(report, src)]
            self.assertIn("structure", kinds, src)
            self.assertTrue(
                any(lv == "error" for lv, _k in _issue_kinds(report, src)
                    if _k == "structure"), src)

    def test_unavailable_source_warns_not_errors(self):
        data = _healthy_data()
        data["全球头条"] = {"status": "unavailable", "error": "网络超时"}
        report = dq.check_all(data, today=TODAY)
        kinds = _issue_kinds(report, "全球头条")
        self.assertIn(("warn", "unavailable"), kinds)
        self.assertTrue(report["passed"], report["summary"])  # 不阻塞、仅警告

    def test_internal_keys_skipped(self):
        report = dq.check_all(_healthy_data(), today=TODAY)
        self.assertNotIn("_freshness", [d["source"] for d in report["details"]])


class CorrectnessTests(unittest.TestCase):
    def _report_with(self, mutate):
        data = _healthy_data()
        mutate(data)
        return dq.check_all(data, today=TODAY)

    def test_bad_price_and_pct_flagged(self):
        def mut(data):
            data["实时行情"]["quotes"]["恒生指数"]["price"] = -5
            data["实时行情"]["quotes"]["恒生指数"]["change_pct"] = 999
        report = self._report_with(mut)
        kinds = [k for _lv, k in _issue_kinds(report, "实时行情")]
        self.assertIn("value", kinds)
        self.assertFalse(report["passed"])

    def test_nan_inf_and_unparseable_flagged(self):
        def mut(data):
            data["实时行情"]["quotes"]["恒生指数"]["price"] = float("inf")
            data["A股大盘全景"]["indices"][0]["chg_pct"] = "涨幅待定"
            data["A股大盘全景"]["indices"][0]["amount"] = -1
        report = self._report_with(mut)
        self.assertTrue(any(k == "value" for _l, k in _issue_kinds(report, "实时行情")))
        self.assertTrue(any(k == "value" for _l, k in _issue_kinds(report, "A股大盘全景")))

    def test_javascript_url_and_empty_title_flagged(self):
        def mut(data):
            data["全球头条"]["headlines"] = [
                {"title": "  ", "url": "javascript:alert(1)"}]
        report = self._report_with(mut)
        kinds = [k for _l, k in _issue_kinds(report, "全球头条")]
        self.assertIn("structure", kinds)
        self.assertIn("url", kinds)

    def test_stale_snapshot_warns_only(self):
        def mut(data):
            data["港股量化"] = {"status": "success", "snapshot": True,
                               "content_date": "2020-01-01",
                               "result": {"available": True, "indices": [{"code": "^HSI"}]}}
        report = self._report_with(mut)
        kinds = _issue_kinds(report, "港股量化")
        self.assertTrue(all(lv == "warn" for lv, _k in kinds), kinds)
        self.assertTrue(report["passed"])

    def test_future_date_flagged_by_freshness(self):
        def mut(data):
            data["全球头条"]["content_date"] = "2999-01-01"
            data["全球头条"]["is_today"] = False
        report = self._report_with(mut)
        kinds = _issue_kinds(report, "全球头条")
        self.assertTrue(any(k == "freshness" for _l, k in kinds), kinds)

    def test_format_report_lists_sources(self):
        report = dq.check_all(_healthy_data(), today=TODAY)
        text = dq.format_report(report)
        self.assertIn("数据检查", text)
        for core in dq.CORE_SOURCES:
            self.assertIn(core, text)


class FetchOrderTests(unittest.TestCase):
    """取数顺序总则：API / Feed 先，抓取垫底（2026-12-27 用户要求）。"""

    def test_every_line_structured_first(self):
        for lid in bk.DATA_LINES:
            with self.subTest(line=lid):
                self.assertTrue(bk.fetch_order_ok(lid),
                                f"{lid} 候选顺序回退到抓取优先："
                                f"{[k for *_, k in bk.candidate_kinds(lid)]}")

    def test_primary_is_structured_except_pure_scrape_lines(self):
        # gov_policy 三路都是 gov.cn 官方页面（纯抓取线），其余线主源必须结构化。
        for lid in bk.DATA_LINES:
            if lid == "gov_policy":
                continue
            with self.subTest(line=lid):
                kind = bk.candidate_kind(bk.DATA_LINES[lid]["primary"][1],
                                         bk.DATA_LINES[lid]["primary"][0])
                self.assertIn(kind, ("api", "feed"), f"{lid} 主源类别={kind}")

    def test_two_free_backups_per_line(self):
        for lid, line in bk.DATA_LINES.items():
            with self.subTest(line=lid):
                self.assertEqual(len(line["backups"]), 2, lid)
                for label, url, _same in [(line["primary"][0], line["primary"][1], None)] + \
                        list(line["backups"]):
                    url = url.replace("{symbol}", "AAPL").replace("{channel_id}", "UCx") \
                             .replace("{community}", "stocks").replace("{limit}", "5") \
                             .replace("{feed}", "https://example.com/feed") \
                             .replace("{host}", "example.com").replace("{query}", "财经")
                    self.assertTrue(url.startswith("https://"), (lid, url))

    def test_known_classifications(self):
        self.assertEqual(bk.candidate_kind("https://hq.sinajs.cn/list=s_sh000001"), "api")
        self.assertEqual(bk.candidate_kind("https://news.google.com/rss/search?q=x"), "feed")
        self.assertEqual(bk.candidate_kind("https://www.youtube.com/feeds/videos.xml?channel_id=x"), "feed")
        self.assertEqual(bk.candidate_kind("https://www.gov.cn/zhengce/zuixin/"), "scrape")


class PipelineWiringTests(unittest.TestCase):
    """接线：collect_all_data 写入 _data_quality；总结出「数据检查」行。"""

    def test_summary_pairs_include_quality_row(self):
        pairs = pipeline._summary_pairs(
            {}, None, {}, [("实时行情", {"status": "success", "is_today": True})],
            1, 1, quality_summary="数据检查通过（无错误）：1 源有警告（共 9 源，问题 1 项）")
        labels = [k for k, _v in pairs]
        self.assertIn("数据检查", labels)
        value = dict(pairs)["数据检查"]
        self.assertIn("无错误", value)

    def test_summary_pairs_skip_quality_row_when_absent(self):
        pairs = pipeline._summary_pairs(
            {}, None, {}, [("实时行情", {"status": "success", "is_today": True})], 1, 1)
        self.assertNotIn("数据检查", [k for k, _v in pairs])

    def _collect_with_stubs(self):
        """全 fetch_* 打桩离线跑 collect_all_data（同 test_data_lines 口径）。"""
        stub = pipeline._source_result("x", "unavailable", error="stub")
        names = [n for n in dir(pipeline) if n.startswith("fetch_")]
        patches = [patch.object(pipeline, n, return_value=({} if n == "fetch_public_sites" else stub))
                   for n in names]
        with patch.object(pipeline, "_fetch_hk_index_reference", return_value={}), \
                patch.object(pipeline.time, "sleep", return_value=None):
            for p in patches:
                p.start()
            try:
                return pipeline.collect_all_data()
            finally:
                for p in patches:
                    p.stop()

    def test_collect_all_data_runs_quality_check(self):
        with patch.dict(os.environ, {"OCTOPUS_DATA_QUALITY": "1"}, clear=False):
            data = self._collect_with_stubs()
        self.assertIn("_data_quality", data)
        report = data["_data_quality"]
        self.assertIn("summary", report)
        checked = {d["source"] for d in report["details"]}
        for core in dq.CORE_SOURCES:
            self.assertIn(core, checked)

    def test_quality_check_can_be_disabled_by_env(self):
        with patch.dict(os.environ, {"OCTOPUS_DATA_QUALITY": "0"}, clear=False):
            data = self._collect_with_stubs()
        self.assertNotIn("_data_quality", data)


if __name__ == "__main__":
    unittest.main()
