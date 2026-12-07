#!/usr/bin/env python3
"""🌏 五地股市联动（2026-12-07 新增栏目）回归测试。

守护四件事：

  ① **取数口径**：A股 / 港股先走同花顺（Key 只从环境变量读），同花顺没有港股行情时
     落到腾讯；美股 / 韩国 / 日本走 Yahoo Finance 免费源，东财日K 兜底；任一路失败只让
     该市场标「暂缺」，绝不补零、不用别的市场顶替；
  ② **指标口径**：同步率 / 相关系数 / 隔夜传导在共同交易日不足 8 个时一律给 None
     （页面写「样本不足」），量比优先成交额、没有成交额才退到成交量；
  ③ **栏目落点**：kicker 进 REPORT_SECTION_ORDER（事实组），标题常量 / 分类 / 五套主题
     的图标映射齐全，区块由 `_collect_report_parts` 建成、数据缺失时整栏缺席；
  ④ **合规红线**：正文不出现涨跌概率 / 几率条 / 偏多偏空判断（2026-12-06 用户定的全站口径）。
"""
import datetime
import json
import os
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "output"))

import market_linkage as ml          # noqa: E402
import octopus_ren as ren            # noqa: E402
import pipeline                      # noqa: E402

TODAY = datetime.date(2026, 12, 6)


# ----------------------------------------------------------------------
# 夹具：合成日线 / 假抓取器（全部离线，不打网络）
# ----------------------------------------------------------------------
def make_bars(closes, start=datetime.date(2026, 11, 10), amount=1e11, volume=1e8,
              last_amount=None, last_volume=None):
    """等差日期 + 给定收盘；金额 / 成交量可单独给最后一根（造「放量」样本）。"""
    out = []
    for i, close in enumerate(closes):
        day = start + datetime.timedelta(days=i)
        last = i == len(closes) - 1
        out.append({
            "date": day.isoformat(), "close": float(close),
            "amount": (last_amount if (last and last_amount is not None) else amount),
            "volume": (last_volume if (last and last_volume is not None) else volume),
        })
    return out


def yahoo_payload(bars):
    """把合成日线打成 Yahoo Chart 响应（close + volume）。"""
    stamps = [int(datetime.datetime.strptime(b["date"], "%Y-%m-%d")
                  .replace(tzinfo=datetime.timezone.utc).timestamp()) for b in bars]
    return {"chart": {"result": [{
        "timestamp": stamps,
        "indicators": {"quote": [{
            "close": [b["close"] for b in bars],
            "volume": [b.get("volume") for b in bars],
        }]},
    }]}}


YAHOO_SYMBOL_KEY = {"000001.SS": "cn", "^HSI": "hk", "^GSPC": "us",
                    "^KS11": "kr", "^N225": "jp"}


def linkage_fetch(bars_by_key, *, fail=(), fail_yahoo=()):
    """假抓取器：按 URL 分派 Yahoo / 腾讯 / 东财；``fail`` 里的市场整路失败。"""

    def fetch(url, headers=None, timeout=20):
        if "yahoo" in url:
            symbol = url.split("/chart/")[1].split("?")[0]
            key = YAHOO_SYMBOL_KEY.get(symbol)
            if key and key not in fail and key not in fail_yahoo and bars_by_key.get(key):
                return json.dumps(yahoo_payload(bars_by_key[key]), ensure_ascii=False).encode()
            raise OSError("yahoo unavailable")
        if "hkfqkline" in url:
            if "hk" in fail:
                raise OSError("tencent unavailable")
            rows = [[b["date"], b["close"], b["close"], b["close"], b["close"],
                     b.get("volume") or 0, b.get("amount") or 0]
                    for b in bars_by_key.get("hk") or []]
            return json.dumps({"data": {"hkHSI": {"qfqday": rows}}}).encode()
        raise OSError("eastmoney unavailable")

    return fetch


def full_barset():
    return {
        "cn": make_bars([3000, 3010, 3020, 3015, 3030, 3040, 3035, 3050, 3060, 3055,
                         3070, 3080], last_amount=1.6e11),
        "hk": make_bars([17000, 17050, 17100, 17020, 17150, 17200, 17180, 17230, 17280,
                         17260, 17300, 17290], last_amount=1.1e11),
        "us": make_bars([5900, 5890, 5870, 5880, 5860, 5850, 5860, 5840, 5850, 5860,
                         5870, 5865]),
        "kr": make_bars([2500, 2510, 2505, 2520, 2530, 2525, 2540, 2550, 2545, 2560,
                         2570, 2565]),
        "jp": make_bars([38000, 38100, 38200, 38150, 38300, 38400, 38350, 38500, 38600,
                         38550, 38700, 38800]),
    }


# ----------------------------------------------------------------------
# ① 解析层
# ----------------------------------------------------------------------
class ParseTests(unittest.TestCase):
    def test_parse_ths_history_converts_ms_to_beijing_date(self):
        # 2026-12-04 07:00 UTC = 2026-12-04 15:00 北京时间
        stamp = int(datetime.datetime(2026, 12, 4, 7, 0, tzinfo=datetime.timezone.utc)
                    .timestamp() * 1000)
        data = {"item": [{"thscode": "000001.SH", "item": [
            {"date_ms": stamp, "open_price": 3600.0, "high_price": 3620.0,
             "low_price": 3590.0, "close_price": 3618.5, "volume": 1e8, "turnover": 9.3e11},
        ]}]}
        bars = ml.parse_ths_history(data)
        self.assertEqual(len(bars), 1)
        self.assertEqual(bars[0]["date"], "2026-12-04")
        self.assertEqual(bars[0]["close"], 3618.5)
        self.assertEqual(bars[0]["amount"], 9.3e11)

    def test_parse_ths_history_rejects_mismatched_code(self):
        """返回组里的 thscode 与请求代码不一致 → 一律判空（不把别的标的当成本市场）。"""
        stamp = int(datetime.datetime(2026, 12, 4, 7, 0,
                                      tzinfo=datetime.timezone.utc).timestamp() * 1000)
        data = {"item": [{"thscode": "000001.SH", "item": [
            {"date_ms": stamp, "close_price": 3618.5, "turnover": 9.3e11}]}]}
        self.assertEqual(ml.parse_ths_history(data, expect_code="HSI.HK"), [])
        self.assertEqual(len(ml.parse_ths_history(data, expect_code="000001.SH")), 1)
        # 响应没带 thscode 时不做该校验（按顺序取第一组）
        data["item"][0].pop("thscode")
        self.assertEqual(len(ml.parse_ths_history(data, expect_code="HSI.HK")), 1)

    def test_parse_ths_history_empty_and_garbage(self):
        self.assertEqual(ml.parse_ths_history({}), [])
        self.assertEqual(ml.parse_ths_history({"item": []}), [])
        self.assertEqual(ml.parse_ths_history({"item": [{"item": [{"close_price": 1}]}]}), [])

    def test_parse_yahoo_bars_sorted_and_no_fake_amount(self):
        bars = ml.parse_yahoo_bars(yahoo_payload(make_bars([100, 101, 102])))
        self.assertEqual([b["close"] for b in bars], [100.0, 101.0, 102.0])
        self.assertEqual(bars[0]["date"], "2026-11-10")
        self.assertIsNone(bars[0]["amount"])      # Yahoo 不给成交额 → None，不是 0
        self.assertIsNotNone(bars[0]["volume"])

    def test_parse_yahoo_bars_bad_payload(self):
        self.assertEqual(ml.parse_yahoo_bars(None), [])
        self.assertEqual(ml.parse_yahoo_bars({"chart": {"result": []}}), [])

    def test_parse_em_bars_uses_amount_field(self):
        payload = {"data": {"klines": [
            "2026-12-03,3600,3610,3620,3590,123456,9.3e11",
            "2026-12-04,3610,3618,3625,3605,223456,9.8e11",
        ]}}
        bars = ml.parse_em_bars(payload)
        self.assertEqual([b["date"] for b in bars], ["2026-12-03", "2026-12-04"])
        self.assertEqual(bars[-1]["amount"], 9.8e11)
        self.assertEqual(bars[-1]["volume"], 223456.0)

    def test_parse_tencent_quote_line_field_indices(self):
        fields = [""] * 40
        fields[0] = "100"                     # 腾讯行首是市场代码
        fields[1], fields[3], fields[4] = "恒生指数", "17290.12", "17300.00"
        fields[30], fields[32], fields[37] = "2026/12/04 16:08:00", "-0.06", "1234.5"
        line = "v_hkHSI=\"" + "~".join(fields) + "\";"
        quote = ml.parse_tencent_quote_line(line)
        self.assertIsNotNone(quote)
        self.assertEqual(quote["name"], "恒生指数")
        self.assertAlmostEqual(quote["close"], 17290.12)
        self.assertAlmostEqual(quote["chg_pct"], -0.06)
        self.assertAlmostEqual(quote["amount_wan"], 1234.5)
        self.assertEqual(ml.parse_tencent_quote_line("garbage"), None)

    def test_parse_tencent_hk_kline(self):
        payload = {"data": {"hkHSI": {"qfqday": [
            ["2026-12-03", "17200", "17300", "17350", "17100", "1.2e9", "1.5e11"],
            ["2026-12-04", "17300", "17290", "17350", "17200", "1.1e9", "1.4e11"],
        ]}}}
        bars = ml.parse_tencent_hk_kline(payload)
        self.assertEqual([b["close"] for b in bars], [17300.0, 17290.0])
        self.assertEqual(bars[-1]["amount"], 1.4e11)
        self.assertEqual(ml.parse_tencent_hk_kline({}), [])


# ----------------------------------------------------------------------
# ② 同花顺客户端：只认 code==0、限流重试、无 Key 不调用
# ----------------------------------------------------------------------
class ThsClientTests(unittest.TestCase):
    def _raw(self, payload):
        return json.dumps(payload, ensure_ascii=False).encode()

    def test_success_requires_code_zero_envelope(self):
        client = ml.ThsClient(api_key="k", fetch=lambda url, h, t: self._raw(
            {"code": 0, "data": {"item": [{"item": []}]}}))
        self.assertEqual(client.get("/x"), {"item": [{"item": []}]})

    def test_non_retryable_business_code_raises_immediately(self):
        calls = []

        def fetch(url, headers, timeout):
            calls.append(url)
            return self._raw({"code": 1002, "message": "no hk quote"})

        client = ml.ThsClient(api_key="k", fetch=fetch, sleep=lambda s: None)
        with self.assertRaises(ml.ThsError) as ctx:
            client.get("/x")
        self.assertEqual(ctx.exception.code, 1002)
        self.assertEqual(len(calls), 1)           # 1002 不重试

    def test_rate_limit_is_retried_then_succeeds(self):
        seq = [{"code": 4001, "message": "rate limit"}, {"code": 0, "data": {"ok": 1}}]
        sleeps = []

        def fetch(url, headers, timeout):
            return self._raw(seq.pop(0))

        client = ml.ThsClient(api_key="k", fetch=fetch, sleep=sleeps.append)
        self.assertEqual(client.get("/x"), {"ok": 1})
        self.assertEqual(len(sleeps), 1)          # 退避一次

    def test_retry_budget_is_bounded(self):
        calls = []

        def fetch(url, headers, timeout):
            calls.append(1)
            return self._raw({"code": 5001, "message": "server"})

        client = ml.ThsClient(api_key="k", fetch=fetch, sleep=lambda s: None, max_attempts=3)
        with self.assertRaises(ml.ThsError):
            client.get("/x")
        self.assertEqual(len(calls), 3)

    def test_invalid_json_is_reported_as_error(self):
        client = ml.ThsClient(api_key="k", fetch=lambda url, h, t: b"<html>403</html>")
        with self.assertRaises(ml.ThsError):
            client.get("/x")

    def test_api_key_env_precedence_and_absence(self):
        self.assertEqual(ml.api_key_from_env({"THS_API_KEY": "b", "THS_KEY": "c"}), "b")
        self.assertEqual(ml.api_key_from_env({"HITHINK_FINANCE_API_KEY": "a",
                                              "THS_API_KEY": "b"}), "a")
        self.assertEqual(ml.api_key_from_env({"API_KEY": "d"}), "d")
        self.assertEqual(ml.api_key_from_env({}), "")

    def test_no_key_means_no_ths_call(self):
        """没配 Key 时不构造客户端 → A股直接落到免费备用源（不会打空请求）。"""
        called = []

        def fetch(url, headers=None, timeout=20):
            called.append(url)
            raise OSError("offline")

        with patch.dict(os.environ, {}, clear=False):
            for name in ml.API_KEY_ENV_VARS:
                os.environ.pop(name, None)
            ml.fetch_market(ml.MARKET_BY_KEY["cn"], fetch=fetch)
        self.assertFalse(any("fuyao.aicubes.cn" in u for u in called))


# ----------------------------------------------------------------------
# ③ 取数顺序：同花顺 → 腾讯 → Yahoo → 东财，一路失败继续下一路
# ----------------------------------------------------------------------
class FetchOrderTests(unittest.TestCase):
    def test_hk_falls_back_to_tencent_when_ths_has_no_hk_quotes(self):
        barset = full_barset()
        client = ml.ThsClient(api_key="k", fetch=lambda u, h, t: json.dumps(
            {"code": 1002, "message": "no hk quote"}).encode(), sleep=lambda s: None)
        fetched = ml.fetch_market(ml.MARKET_BY_KEY["hk"], fetch=linkage_fetch(barset),
                                  client=client, days=30)
        self.assertTrue(fetched["bars"])
        self.assertEqual(fetched["source"], "腾讯公开行情")
        self.assertEqual(fetched["source_role"], "港股专用源")
        self.assertTrue(any("同花顺" in e for e in fetched["errors"]))
        # 数据缺口说明里把这条固定口径讲清楚（不在来源名里重复）
        res = ml.fetch_all(fetch=linkage_fetch(barset), client=client, today=TODAY)
        self.assertTrue(any(note.startswith("港股：同花顺无港股行情")
                            for note in res["notes"]), res["notes"])

    def test_cn_uses_ths_when_key_present(self):
        stamp = int(datetime.datetime(2026, 12, 4, 7, 0,
                                      tzinfo=datetime.timezone.utc).timestamp() * 1000)
        payload = {"code": 0, "data": {"item": [{"item": [
            {"date_ms": stamp, "close_price": 3618.5, "turnover": 9.3e11, "volume": 1e8},
        ]}]}}

        def fetch(url, headers=None, timeout=20):
            raise AssertionError("有同花顺数据时不该再打免费源")

        client = ml.ThsClient(api_key="k", fetch=lambda u, h, t: json.dumps(payload).encode())
        fetched = ml.fetch_market(ml.MARKET_BY_KEY["cn"], fetch=fetch, client=client)
        self.assertEqual(fetched["source_role"], "主源")
        self.assertEqual(fetched["bars"][-1]["close"], 3618.5)

    def test_us_kr_jp_use_free_yahoo_source(self):
        barset = full_barset()
        for key in ("us", "kr", "jp"):
            with self.subTest(market=key):
                fetched = ml.fetch_market(ml.MARKET_BY_KEY[key],
                                          fetch=linkage_fetch(barset))
                self.assertTrue(fetched["bars"])
                self.assertIn("Yahoo", fetched["source"])

    def test_market_missing_everywhere_is_unavailable_with_no_numbers(self):
        fetched = ml.fetch_market(ml.MARKET_BY_KEY["kr"],
                                  fetch=linkage_fetch({}, fail=("kr",)))
        self.assertEqual(fetched["bars"], [])
        row = ml.build_row(ml.MARKET_BY_KEY["kr"], fetched, TODAY)
        self.assertEqual(row["status"], "unavailable")
        for field in ("close", "chg_pct", "amount_yi", "amount_ratio"):
            self.assertIsNone(row[field], f"{field} 缺失时必须留 None，不许补零")
        self.assertEqual(row["volume_state"], "暂缺")


# ----------------------------------------------------------------------
# ④ 指标口径
# ----------------------------------------------------------------------
class MetricTests(unittest.TestCase):
    def test_volume_state_bands(self):
        self.assertTrue(ml.volume_state(1.0, 1.5)[0].startswith("放量上涨"))
        self.assertTrue(ml.volume_state(-1.0, 1.5)[0].startswith("放量下跌"))
        self.assertTrue(ml.volume_state(1.0, 0.5)[0].startswith("缩量上涨"))
        self.assertTrue(ml.volume_state(-1.0, 0.5)[0].startswith("缩量下跌"))
        self.assertTrue(ml.volume_state(0.1, 1.0)[0].startswith("量能持平"))
        self.assertEqual(ml.volume_state(None, 1.2)[0], "暂缺")
        self.assertEqual(ml.volume_state(1.0, None)[0], "量能暂缺")

    def test_volume_state_note_names_the_basis(self):
        self.assertIn("成交额", ml.volume_state(1.0, 1.5, "成交额")[1])
        self.assertIn("成交量", ml.volume_state(1.0, 1.5, "成交量")[1])

    def test_liquidity_ratio_prefers_amount_then_volume(self):
        amount_bars = make_bars([1, 2, 3, 4, 5, 6, 7, 8], last_amount=2e11)
        got = ml.liquidity_ratio(amount_bars)
        self.assertEqual(got["basis"], "成交额")
        self.assertAlmostEqual(got["ratio"], 2.0, places=2)

        volume_only = [dict(b, amount=None) for b in make_bars(
            [1, 2, 3, 4, 5, 6, 7, 8], last_volume=3e8)]
        got = ml.liquidity_ratio(volume_only)
        self.assertEqual(got["basis"], "成交量")
        self.assertAlmostEqual(got["ratio"], 3.0, places=2)

    def test_liquidity_ratio_needs_five_samples(self):
        self.assertIsNone(ml.liquidity_ratio(make_bars([1, 2, 3], amount=None,
                                                       volume=None)))

    def test_sync_rate_and_correlation_need_enough_pairs(self):
        small_a = {"2026-12-01": 1.0, "2026-12-02": -1.0}
        small_b = {"2026-12-01": 0.8, "2026-12-02": -0.9}
        self.assertIsNone(ml.sync_rate(small_a, small_b))
        self.assertIsNone(ml.correlation(small_a, small_b))
        self.assertIsNone(ml.transmission(small_a, small_b))

    def test_sync_rate_counts_direction_and_tolerance(self):
        a = {f"2026-11-{d:02d}": v for d, v in
             zip(range(1, 13), [1, -1, 1, -1, 1, -1, 1, -1, 1, -1, 1, -1])}
        b = {f"2026-11-{d:02d}": v for d, v in
             zip(range(1, 13), [0.9, -0.8, 0.95, -0.9, 0.85, -0.95,
                                0.9, -0.9, 0.9, -0.9, 0.9, -0.9])}
        got = ml.sync_rate(a, b)
        self.assertEqual(got["n"], 12)
        self.assertEqual(got["same_dir"], 12)
        self.assertEqual(got["rate"], 100.0)
        self.assertEqual(got["tolerant_rate"], 100.0)

    def test_correlation_perfect_and_inverse(self):
        a = {f"d{i}": v for i, v in enumerate([1, 2, 3, -1, -2, -3, 1, 2])}
        self.assertAlmostEqual(ml.correlation(a, a), 1.0)
        inv = {k: -v for k, v in a.items()}
        self.assertAlmostEqual(ml.correlation(a, inv), -1.0)

    def test_transmission_beta_and_rate(self):
        lead = {f"d{i:02d}": float(i + 1) for i in range(12)}
        follow = {f"d{i:02d}": 0.5 * float(i + 1) for i in range(12)}
        # follower 的每个日期都配对「之前最近一个有收益的 leader 日」→ 整体平移一位
        got = ml.transmission(lead, follow)
        self.assertIsNotNone(got)
        self.assertEqual(got["n"], 11)
        self.assertEqual(got["rate"], 100.0)
        self.assertAlmostEqual(got["beta"], 0.5, places=2)


# ----------------------------------------------------------------------
# ⑤ 组装 + 渲染
# ----------------------------------------------------------------------
class AssemblyTests(unittest.TestCase):
    def test_all_five_markets_present_and_partial_missing_is_named(self):
        barset = full_barset()
        res = ml.fetch_all(fetch=linkage_fetch(barset, fail=("kr",)), today=TODAY)
        self.assertTrue(res["available"])
        self.assertEqual([r["name"] for r in res["markets"]],
                         ["A股", "港股", "美股", "韩国", "日本"])   # 固定阅读顺序
        kr = next(r for r in res["markets"] if r["key"] == "kr")
        self.assertEqual(kr["status"], "unavailable")
        self.assertTrue(any("韩国" in note for note in res["notes"]))
        self.assertEqual(res["as_of"], "2026-11-21")

    def test_total_failure_makes_section_absent(self):
        res = ml.fetch_all(fetch=lambda *a, **k: (_ for _ in ()).throw(OSError("offline")),
                           today=TODAY)
        self.assertFalse(res["available"])
        self.assertEqual(res["markets"][0]["status"], "unavailable")
        self.assertEqual(ml.render_section(res, pipeline.GUIZANG_KIT), "")

    def test_interaction_and_volume_blocks_present(self):
        res = ml.fetch_all(fetch=linkage_fetch(full_barset()), today=TODAY)
        self.assertTrue(res["interaction"]["lead"]["available"])
        self.assertTrue(res["interaction"]["sync"])
        self.assertIn("美股→A股", res["interaction"]["transmission"])
        self.assertTrue(res["volume"]["available"])
        # 港股（腾讯）给成交额 → 成交额口径；美股 / 韩国 / 日本（Yahoo）只给成交量 → 成交量口径。
        # A股口径取决于有没有配同花顺 Key：有 Key 走成交额，没 Key 落到 Yahoo 就是成交量。
        hk = next(r for r in res["markets"] if r["key"] == "hk")
        us = next(r for r in res["markets"] if r["key"] == "us")
        self.assertEqual(hk["ratio_basis"], "成交额")
        self.assertIsNotNone(hk["amount_yi"])
        self.assertEqual(us["ratio_basis"], "成交量")
        self.assertIsNone(us["amount_yi"])         # 没有成交额就留 None，不补零

    def test_amount_band_marks_true_absorption(self):
        barset = full_barset()
        stamp = int(datetime.datetime(2026, 12, 4, 7, 0,
                                      tzinfo=datetime.timezone.utc).timestamp() * 1000)
        items = [{"date_ms": stamp - (len(barset["cn"]) - i) * 86400000,
                  "close_price": b["close"], "turnover": b["amount"], "volume": b["volume"]}
                 for i, b in enumerate(barset["cn"])]
        client = ml.ThsClient(api_key="k", fetch=lambda u, h, t: json.dumps(
            {"code": 0, "data": {"item": [{"item": items}]}}).encode())
        res = ml.fetch_all(fetch=linkage_fetch(barset), client=client, today=TODAY)
        cn = next(r for r in res["markets"] if r["key"] == "cn")
        self.assertEqual(cn["source_role"], "主源")
        self.assertAlmostEqual(cn["amount_ratio"], 1.6, places=2)
        self.assertTrue(cn["volume_state"].startswith("放量上涨"), cn["volume_state"])

    def test_render_marks_missing_market_and_has_no_judgement(self):
        res = ml.fetch_all(fetch=linkage_fetch(full_barset(), fail=("kr",)), today=TODAY)
        html = ml.render_section(res, pipeline.GUIZANG_KIT)
        self.assertIn("韩国", html)
        self.assertIn("暂缺", html)
        for banned in ("涨跌概率", "几率", "ODDS", "偏多", "偏空", "上涨概率"):
            self.assertNotIn(banned, html)

    def test_render_survives_empty_payload(self):
        self.assertEqual(ml.render_section({}, pipeline.GUIZANG_KIT), "")
        self.assertEqual(ml.render_section(None, pipeline.GUIZANG_KIT), "")


# ----------------------------------------------------------------------
# ⑥ 栏目接入（标题 / 分类 / 图标 / 顺序 / 区块 / 逐栏解读）
# ----------------------------------------------------------------------
class SectionWiringTests(unittest.TestCase):
    def _source(self, **kwargs):
        res = ml.fetch_all(fetch=linkage_fetch(full_barset(), **kwargs), today=TODAY)
        return pipeline._source_result(pipeline.MARKET_LINKAGE_SOURCE_NAME, "success",
                                       is_today=False, content_date=res["as_of"],
                                       result=res)

    def test_registered_in_order_under_fact_group(self):
        self.assertIn("MARKET LINKAGE", pipeline.REPORT_SECTION_ORDER)
        self.assertIn("MARKET LINKAGE", pipeline.REPORT_FACT_SECTIONS)
        order = pipeline.REPORT_SECTION_ORDER
        self.assertGreater(order.index("MARKET LINKAGE"), order.index("MARKET REVIEW"))
        self.assertLess(order.index("MARKET LINKAGE"), order.index("LIQUIDITY FLOW"))
        self.assertEqual(pipeline.SECTION_CATEGORY_OF["MARKET LINKAGE"], "事实")
        self.assertEqual(pipeline.SECTION_TITLE_MARKET_LINKAGE, "【事实】五地股市联动")

    def test_icons_registered_for_every_theme(self):
        for table in (pipeline._SECTION_ICON_META, pipeline.DOSSIER_ICONS,
                      pipeline.FORUM_ICONS):
            self.assertIn("MARKET LINKAGE", table)
        glyph, label, _color, _bg = pipeline._SECTION_ICON_META["MARKET LINKAGE"]
        self.assertTrue(glyph and label)

    def test_block_is_built_from_the_same_result(self):
        data = {pipeline.MARKET_LINKAGE_SOURCE_NAME: self._source()}
        sections = pipeline._collect_report_parts(
            data, pipeline.GUIZANG_KIT, date_str="20261206")["sections"]
        block = next(s for s in sections if s[0] == "MARKET LINKAGE")
        self.assertEqual(block[1], pipeline.SECTION_TITLE_MARKET_LINKAGE)
        for market in ("A股", "港股", "美股", "韩国", "日本"):
            self.assertIn(market, block[2])
        # 正文与结构化结果是同一份数字（A股涨跌）
        cn = next(r for r in data[pipeline.MARKET_LINKAGE_SOURCE_NAME]["result"]["markets"]
                  if r["key"] == "cn")
        self.assertIn(f"{cn['chg_pct']:+.2f}%", block[2])

    def test_unavailable_source_builds_no_block(self):
        data = {pipeline.MARKET_LINKAGE_SOURCE_NAME: pipeline._source_result(
            pipeline.MARKET_LINKAGE_SOURCE_NAME, "unavailable", result=None,
            error="五地日线全部未取到")}
        sections = pipeline._collect_report_parts(
            data, pipeline.GUIZANG_KIT, date_str="20261206")["sections"]
        self.assertNotIn("MARKET LINKAGE", [s[0] for s in sections])

    def test_env_flag_closes_the_section(self):
        with patch.object(pipeline, "MARKET_LINKAGE_ENABLED", False):
            got = pipeline.fetch_market_linkage()
        self.assertEqual(got["status"], "unavailable")
        self.assertIn("OCTOPUS_MARKET_LINKAGE", got["error"])

    def test_fetcher_never_raises_on_network_failure(self):
        with patch.object(pipeline, "_linkage_safe_fetch",
                          side_effect=OSError("offline")):
            got = pipeline.fetch_market_linkage()
        self.assertEqual(got["status"], "unavailable")
        self.assertTrue(got["error"])

    def test_ai_commentary_reads_the_same_result(self):
        data = {pipeline.MARKET_LINKAGE_SOURCE_NAME: self._source()}
        res = data[pipeline.MARKET_LINKAGE_SOURCE_NAME]["result"]
        text = ren._ren_market_linkage({"market_linkage": res, "date_str": "20261206"})
        self.assertIn("极差", text)
        self.assertIn("翻译：", text)
        for banned in ("涨跌概率", "偏多", "偏空", "%的概率"):
            self.assertNotIn(banned, text)
        # 数据不全或不给结果时不出解读
        self.assertEqual(ren._ren_market_linkage({"market_linkage": {}}), "")
        self.assertEqual(ren._ren_market_linkage({}), "")


# ----------------------------------------------------------------------
# ⑦ 数据线注册表
# ----------------------------------------------------------------------
class DataLineTests(unittest.TestCase):
    def test_line_registered_with_primary_and_two_backups(self):
        line = pipeline._backup.DATA_LINES["market_linkage"]
        self.assertEqual(line["used_by"], (pipeline.SECTION_TITLE_MARKET_LINKAGE,))
        self.assertEqual(len(line["backups"]), 2)
        urls = [line["primary"][1]] + [b[1] for b in line["backups"]]
        self.assertEqual(len(set(urls)), 3)
        for url in urls:
            self.assertTrue(url.startswith("https://"))

    def test_freshness_threshold_registered(self):
        cfg = pipeline._freshness.FRESHNESS_THRESHOLDS[pipeline.MARKET_LINKAGE_SOURCE_NAME]
        self.assertEqual(cfg["type"], "trading")
        self.assertGreaterEqual(cfg["max_lag_days"], 3)


if __name__ == "__main__":
    unittest.main(verbosity=2)
