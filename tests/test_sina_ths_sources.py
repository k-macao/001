#!/usr/bin/env python3
"""📰🐠 新增数据源（sina_token / ths_token）回归测试 —— 全部离线 fixture，不发网络。

守护四件事：
  ① token 兼容链：新浪读 SINA_TOKEN > sina_token；同花顺在既有
     HITHINK_FINANCE_API_KEY 链上追加 THS_TOKEN/ths_token（官方名仍优先）；
  ② 解析口径：新浪 MCP 七组解析（涨跌分布 11 桶、热榜、重大事项、信披、美股资金）
     与日K 倒序→升序去重；同花顺六组（涨停三池计数取 pagination.total、
     热股/专题、估值中位与区间不作结论、异动四类计数、龙虎榜净买入换算）；
  ③ 降级口径：无 token/key 不发请求、整线 unavailable；组级失败只少一组不抛；
  ④ 落点口径：pipeline 三处尾注 + 总结重大事项行、market_db 的 sina_mcp 末位备用源
     与 freshness 登记；不新增栏目、不改栏目序号。
"""
import os
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "output"))

import market_db  # noqa: E402
import market_linkage as ml  # noqa: E402
import pipeline  # noqa: E402
import sina_mcp  # noqa: E402
import ths_data  # noqa: E402


# ---------------------------------------------------------------------- 新浪 token
class SinaTokenTests(unittest.TestCase):
    def test_token_env_priority_and_fallback(self):
        self.assertEqual(sina_mcp.token_from_env({"SINA_TOKEN": " A ", "sina_token": "b"}), "A")
        self.assertEqual(sina_mcp.token_from_env({"sina_token": "b"}), "b")
        self.assertEqual(sina_mcp.token_from_env({}), "")
        self.assertFalse(sina_mcp.has_token({}))

    def test_hq_headers_bearer_only_with_token(self):
        bare = sina_mcp.hq_headers({})
        self.assertEqual(bare["Referer"], "https://finance.sina.com.cn/")
        self.assertNotIn("Authorization", bare)
        with_token = sina_mcp.hq_headers({"SINA_TOKEN": "tok123"})
        self.assertEqual(with_token["Authorization"], "Bearer tok123")

    def test_overview_no_token_never_calls_network(self):
        calls = []

        def fake_post(*args, **kwargs):  # pragma: no cover - 不应被调用
            calls.append(args)
            raise AssertionError("no token must not call network")

        sina_mcp.clear_cache()
        with patch.object(sina_mcp, "POST_JSON", fake_post), \
                patch.dict(os.environ, {}, clear=True):
            report = sina_mcp.overview()
        self.assertFalse(report["available"])
        self.assertFalse(report["token_configured"])
        self.assertEqual(report["groups"], {})
        self.assertEqual(calls, [])

    def test_pipeline_fetch_sina_no_token_unavailable(self):
        sina_mcp.clear_cache()
        with patch.dict(os.environ, {}, clear=True):
            # 清空后模块级开关在 import 时已定为默认开；fetch 内部以 has_token 为准
            res = pipeline.fetch_sina_mcp_data()
        self.assertEqual(res["status"], "unavailable")
        self.assertIn("SINA_TOKEN", res["error"])


# ---------------------------------------------------------------------- 新浪解析
class SinaParseTests(unittest.TestCase):
    def test_cn_breadth_buckets(self):
        # id,date,11桶(涨幅降序→平→跌幅升序),time
        text = ('var hq_str_zdp_updown="1,2026-12-27,10,20,30,40,50,60,70,80,90,100,110,15:00:00";')
        out = sina_mcp._group_cn_breadth(text)
        self.assertEqual(out["date"], "2026-12-27")
        self.assertEqual(out["up"], 10 + 20 + 30 + 40 + 50)
        self.assertEqual(out["flat"], 60)
        self.assertEqual(out["down"], 70 + 80 + 90 + 100 + 110)
        self.assertEqual(out["total"], 660)

    def test_hot_and_events_and_kline(self):
        hot_text = '{"result":{"data":[{"name":"腾讯控股","symbol":"00700","percent":1.234},' \
                   '{"name":"x","symbol":"y","percent":"-2.5"}]}}'
        rows = sina_mcp._group_hot(hot_text, key_pct=True)
        self.assertEqual(rows[0]["pct"], 1.23)
        self.assertEqual(rows[1]["pct"], -2.5)

        ev_text = '{"result":{"data":[{"date":"2026-12-27","value":[' \
                  '{"name":"甲公司","title":"重大事项A","symbol":"sh600000"},' \
                  '{"name":"乙公司","title":"事项B"}]}]}}'
        ev = sina_mcp._group_events(ev_text)
        self.assertEqual(ev["items"][0]["name"], "甲公司")
        self.assertEqual(len(ev["items"]), 2)

        kline_text = '{"code":0,"data":[' \
            '{"day":"2026-12-26","open":"10","high":"11","low":"9","close":"10.5","volume":"100","amount":"1000"},' \
            '{"day":"2026-12-25","open":"9","high":"10","low":"8","close":"9.5","volume":"80","amount":"800"},' \
            '{"day":"2026-12-25","open":"9","high":"10","low":"8","close":"9.6","volume":"81","amount":"801"}]}'
        bars = sina_mcp.parse_kline(kline_text)  # 倒序入、升序出、同日去重取后值
        self.assertEqual([b["day"] for b in bars], ["2026-12-25", "2026-12-26"])
        self.assertEqual(bars[0]["close"], 9.6)

    def test_us_flow_net_is_self_proved_sum(self):
        rows = ([{"r0_in": 0, "r1_in": 0, "r2_in": 0, "r3_in": 0,
                  "r0_out": 0, "r1_out": 0, "r2_out": 0, "r3_out": 0,
                  "amount": 1, "transcnt": 1},
                 {"r0_in": 100, "r1_in": 50, "r2_in": 20, "r3_in": 10,
                  "r0_out": 30, "r1_out": 20, "r2_out": 10, "r3_out": 5,
                  "amount": 9999, "transcnt": 42, "date": "2026-12-26"}])
        import json as _json
        out = sina_mcp._group_us_flow(_json.dumps({"result": {"data": rows}}))
        self.assertEqual(out["net"], 180 - 65)
        self.assertEqual(out["amount"], 9999)


# ---------------------------------------------------------------------- 同花顺 token
class ThsTokenCompatTests(unittest.TestCase):
    def test_env_vars_include_ths_token_after_official_name(self):
        self.assertIn("THS_TOKEN", ml.API_KEY_ENV_VARS)
        self.assertIn("ths_token", ml.API_KEY_ENV_VARS)
        # 官方名仍在最前：既有配置（HITHINK_FINANCE_API_KEY）不被别名顶掉
        self.assertEqual(ml.API_KEY_ENV_VARS[0], "HITHINK_FINANCE_API_KEY")
        self.assertLess(ml.API_KEY_ENV_VARS.index("THS_TOKEN"),
                        ml.API_KEY_ENV_VARS.index("THS_API_KEY"))

    def test_api_key_from_env_priority(self):
        self.assertEqual(
            ml.api_key_from_env({"HITHINK_FINANCE_API_KEY": "old", "THS_TOKEN": "new"}), "old")
        self.assertEqual(ml.api_key_from_env({"THS_TOKEN": "new", "THS_API_KEY": "x"}), "new")
        self.assertEqual(ml.api_key_from_env({"ths_token": "lower"}), "lower")
        self.assertEqual(ml.api_key_from_env({}), "")

    def test_fetch_all_no_key_no_network(self):
        calls = []

        def boom_fetch(*args, **kwargs):  # pragma: no cover - 不应被调用
            calls.append(args)
            raise AssertionError("no key must not call network")

        with patch.dict(os.environ, {}, clear=True):
            report = ths_data.fetch_all(fetch=boom_fetch)
        self.assertFalse(report["available"])
        self.assertFalse(report["key_configured"])
        self.assertEqual(set(report["errors"]), set(ths_data.GROUP_FUNCS))
        self.assertEqual(calls, [])

    def test_pipeline_fetch_ths_no_key_short_circuits(self):
        with patch.dict(os.environ, {}, clear=True):
            with patch.object(ths_data, "has_key", return_value=False):
                res = pipeline.fetch_ths_data()
        self.assertEqual(res["status"], "unavailable")
        self.assertIn("THS_TOKEN", res["error"])


# ---------------------------------------------------------------------- 同花顺解析
class FakeThsClient:
    """按 path 回放 data 的假客户端（与 ThsClient.get 的「返回 data」契约一致）。"""

    def __init__(self, mapping):
        self.mapping = mapping
        self.calls = []

    def get(self, path, params=None):
        self.calls.append((path, params or {}))
        value = self.mapping[path]
        if isinstance(value, Exception):
            raise value
        return value


def _ths_client():
    return FakeThsClient({
        "/api/a-share/special-data/limit-up-pool": {
            "item": [{"thscode": "600001.SH", "continue_day_cnt": 3,
                      "limit_up_reason": "并购重组"},
                     {"thscode": "600002.SH", "continue_day_cnt": 6,
                      "limit_up_reason": "并购重组"},
                     {"thscode": "600003.SH", "continue_day_cnt": 1,
                      "limit_up_reason": None}],
            "pagination": {"total": 88}},
        "/api/a-share/special-data/limit-down-pool": {"item": [], "pagination": {"total": 5}},
        "/api/a-share/special-data/limit-break-pool": {"item": [], "pagination": {"total": 12}},
        "/api/a-share/special-data/hot-stock-list": {
            "item": [{"thscode": "600001.SH", "name": "示例热股", "heat": "9999",
                      "rank": 1, "rank_trend": "up"}]},
        "/api/news/topic/hot-list": {
            "items": [{"id": 1, "title": "热门专题标题", "url": "https://example.com/t"}]},
        "/api/a-share/valuations/snapshot": {
            "item": [{"thscode": "600001.SH", "name": "甲", "pe_ttm": 10, "pb_mrq": 1.0},
                     {"thscode": "600002.SH", "name": "乙", "pe_ttm": 20, "pb_mrq": 2.0},
                     {"thscode": "600003.SH", "name": "丙", "pe_ttm": None, "pb_mrq": 3.0}]},
        "/api/a-share/special-data/anomaly-analysis-list": {
            "item": [{"tag_name": "急速拉升"}, {"tag_name": "急速拉升"},
                     {"tag_name": "大幅下跌"}]},
        "/api/a-share/special-data/dragon-tiger-list": {
            "trade_date": "2026-12-26", "stock_count": 2,
            "item": [{"name": "龙头股", "net_value": 250_000_000, "change": 0.1,
                      "limit_reason": "涨幅偏离", "range_days": 3},
                     {"name": "次席股", "net_value": -50_000_000, "change": -0.02,
                      "limit_reason": "", "range_days": 1}]},
    })


class ThsParseTests(unittest.TestCase):
    def test_limit_stats_counts_from_pagination_total(self):
        out = ths_data.limit_stats(_ths_client())
        self.assertTrue(out["ok"])
        self.assertEqual(out["up"], 88)          # 服务端总数，不是首页 3 条
        self.assertEqual(out["down"], 5)
        self.assertEqual(out["broken"], 12)
        self.assertEqual(out["max_streak"], 6)
        self.assertTrue(out["partial"])           # 88 > 首页 3 条 → 归因按首页样本
        self.assertEqual(out["reasons"][0], {"reason": "并购重组", "count": 2})

    def test_valuation_summary_median_and_range_no_conclusion(self):
        out = ths_data.valuations(_ths_client())
        self.assertTrue(out["ok"])
        self.assertIsNone(out["items"][2]["pe_ttm"])   # 缺值保持 None，不补零
        summary = ths_data.valuation_summary(out["items"])
        self.assertEqual(summary["n"], 3)
        self.assertEqual(summary["pe_median"], 15.0)
        self.assertEqual((summary["pe_min"], summary["pe_max"]), (10, 20))
        self.assertEqual(summary["pb_median"], 2.0)

    def test_anomaly_and_dragon_tiger(self):
        an = ths_data.anomaly_counts(_ths_client())
        self.assertEqual(an["counts"], {"急速拉升": 2, "大幅下跌": 1})
        self.assertEqual(an["total"], 3)
        dt = ths_data.dragon_tiger(_ths_client())
        self.assertEqual(dt["trade_date"], "2026-12-26")
        self.assertEqual(dt["top"][0]["name"], "龙头股")
        self.assertEqual(dt["top"][0]["net_yi"], 2.5)   # 2.5 亿
        self.assertEqual(dt["top"][1]["net_yi"], -0.5)

    def test_group_failure_degrades_not_raises(self):
        client = _ths_client()
        client.mapping["/api/a-share/special-data/hot-stock-list"] = \
            ml.ThsError("无权限", code=2003)
        report = ths_data.fetch_all(client=client)
        self.assertTrue(report["available"])            # 其余组照常
        self.assertIn("hot_stocks", report["errors"])   # 失败组点名
        self.assertNotIn("hot_stocks", report["groups"])
        self.assertIn("limit_stats", report["groups"])


# ---------------------------------------------------------------------- 落点口径
class _Kit:
    def kv(self, pairs):
        return "<kv>" + "; ".join(f"{k}={v}" for k, v in pairs) + "</kv>"


def _sina_res():
    return {"groups": {
        "cn_breadth": {"total": 5000, "up": 3000, "flat": 100, "down": 1900,
                       "date": "2026-12-27"},
        "hk_hot": [{"name": "腾讯控股", "pct": 1.23}],
        "cn_hot": [{"name": "贵州茅台", "pv": 12345}],
        "events": {"date": "2026-12-27",
                   "items": [{"name": "示例公司", "title": "重要事项公告"}]},
        "us_breadth": {"rise": 4000, "ping": 100, "fall": 2000},
        "rating": {"symbol": "sz000002", "years": [{"year": "2025", "level": "A"}]},
        "us_flow": {"symbol": "AAPL", "amount": 1e9, "net": 2e7},
    }}


def _ths_res():
    return {"groups": {
        "limit_stats": {"ok": True, "up": 88, "down": 5, "broken": 12,
                        "max_streak": 6,
                        "reasons": [{"reason": "并购重组", "count": 10}],
                        "partial": True},
        "hot_stocks": {"items": [{"name": "示例热股", "heat": "9999"}]},
        "topic_topics": {"items": [{"title": "热门专题标题"}]},
        "valuations": {"summary": {"n": 20, "pe_median": 12.3, "pe_min": 8.0,
                                   "pe_max": 25.0, "pb_median": 1.5,
                                   "pb_min": 0.9, "pb_max": 3.0}},
        "anomaly_counts": {"ok": True, "counts": {"急速拉升": 33}},
        "dragon_tiger": {"ok": True, "trade_date": "2026-12-26",
                         "top": [{"name": "龙头股", "net_yi": 2.5,
                                  "reason": "涨幅偏离"}]},
    }}


class LandingTests(unittest.TestCase):
    def test_market_tail_core_rows_and_plain_suppression(self):
        kit = _Kit()
        with patch.object(pipeline, "PLAIN", return_value=False):
            full = pipeline._sina_ths_market_tail(kit, _sina_res(), _ths_res())
        self.assertIn("A股涨跌分布（新浪MCP·2026-12-27）", full)
        self.assertIn("涨停 88", full)
        self.assertIn("估值温度", full)
        self.assertIn("只报中位与区间", full)
        # 入门版（PLAIN）压掉次级行：估值/异动/美股分布/信披/美股资金不出
        with patch.object(pipeline, "PLAIN", return_value=True):
            plain = pipeline._sina_ths_market_tail(kit, _sina_res(), _ths_res())
        self.assertIn("A股涨跌分布", plain)
        self.assertNotIn("估值温度", plain)
        self.assertNotIn("个股异动", plain)

    def test_hotlist_and_dragon_tails(self):
        kit = _Kit()
        hot = pipeline._sina_ths_hotlist_tail(kit, _sina_res(), _ths_res())
        self.assertIn("热股榜（同花顺）", hot)
        self.assertIn("专题热榜（同花顺）", hot)
        self.assertIn("港股热榜（新浪MCP）", hot)
        self.assertIn("股票热搜（新浪MCP）", hot)
        dragon = pipeline._ths_dragon_tail(kit, _ths_res())
        self.assertIn("龙虎榜（同花顺·2026-12-26）", dragon)
        self.assertIn("净买入 +2.5亿", dragon)

    def test_empty_res_no_tail(self):
        kit = _Kit()
        self.assertEqual(pipeline._sina_ths_market_tail(kit, {}, {}), "")
        self.assertEqual(pipeline._sina_ths_hotlist_tail(kit, {}, {}), "")
        self.assertEqual(pipeline._ths_dragon_tail(kit, {}), "")

    def test_summary_events_pair(self):
        pairs = pipeline._summary_pairs(
            None, {}, {}, [], 0, 0,
            sina_events=[{"name": "示例公司", "title": "重要事项公告"}])
        joined = " ".join(f"{k} {v}" for k, v in pairs)
        self.assertIn("重大事项（新浪财经MCP）", joined)
        self.assertIn("示例公司：重要事项公告", joined)

    def test_market_db_sina_mcp_last_backup_and_mapping(self):
        self.assertEqual(market_db.BACKUP_SOURCES[-1], "sina_mcp")
        self.assertIn("sina_mcp", market_db.FETCHERS)
        self.assertIn("sina_mcp", market_db.SOURCES)
        self.assertEqual(market_db._sina_mcp_symbol("600519.SS"), ("cn", "sh600519"))
        self.assertEqual(market_db._sina_mcp_symbol("0700.HK"), ("hk", "0700"))
        self.assertIsNone(market_db._sina_mcp_symbol("^HSI"))
        self.assertIsNone(market_db._sina_mcp_symbol("AAPL"))

    def test_market_db_sina_mcp_no_token_failed_without_network(self):
        with patch.dict(os.environ, {}, clear=True):
            res = market_db.fetch_sina_mcp_kline(["600519.SS"])
        self.assertEqual(res["status"], "failed")
        self.assertEqual(res["quotes"], {})

    def test_freshness_registered(self):
        import freshness_checker
        self.assertIn("新浪财经MCP", freshness_checker.FRESHNESS_THRESHOLDS)
        self.assertIn("同花顺金融数据", freshness_checker.FRESHNESS_THRESHOLDS)
        for name in ("新浪财经MCP", "同花顺金融数据"):
            entry = freshness_checker.FRESHNESS_THRESHOLDS[name]
            self.assertEqual(entry["max_lag_days"], 4)
            self.assertEqual(entry["type"], "trading")

    def test_no_new_section_kickers(self):
        # 不新增栏目：两条新线只进尾注/总结行，REPORT_SECTION_ORDER 不变
        self.assertNotIn("SINA MCP", pipeline.REPORT_SECTION_ORDER)
        self.assertNotIn("THS DATA", pipeline.REPORT_SECTION_ORDER)
        self.assertEqual(pipeline.SINA_MCP_SOURCE_NAME, "新浪财经MCP")
        self.assertEqual(pipeline.THS_DATA_SOURCE_NAME, "同花顺金融数据")


if __name__ == "__main__":
    unittest.main()
