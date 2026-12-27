#!/usr/bin/env python3
"""🌏 五地股市联动 · 跨市场互动与量价流动（2026-12-07 新增栏目数据层）

一个栏目、一条数据线：把 **A股 → 港股 → 美股 → 韩国 → 日本** 五个市场放进同一张
表里，回答两个问题——

  ① **互动关系**：五个市场最近怎么轮着涨跌？谁领涨、谁跟跌、同步率多高、跨市场
     开盘（美股昨夜 → A股 / 港股今天）到底有没有传导？
  ② **量价流动**：钱是「放量上涨（真承接）」还是「缩量反弹 / 放量下跌（派发）」？
     成交额是相对过去 20 日均值放大还是收缩？

数据来源（按用户要求，**A股 / 港股走 01-kindle 的同花顺数据接口，其余接免费源**）：

| 市场 | 主源 | 备用源 | 说明 |
|---|---|---|---|
| A股 | 同花顺金融数据服务（hithink-finance）`/api/a-share-index/prices/snapshot` + `historical-batch` | 东方财富日K（免费） | 需要 API Key，键名见 `API_KEY_ENV_VARS` |
| 港股 | 同花顺同一套接口（`00000.HK` 类试探）→ 实测无港股行情（`code=1002`），自动落到腾讯 `qt.gtimg.cn` + `hkfqkline` | 东方财富日K（免费） | 与 k-macao/04-kindle 的结论一致：同花顺只公开 A 股 |
| 美股 | Yahoo Finance Chart `^DJI / ^GSPC / ^IXIC / ^SOX` | 东方财富日K（免费） | 免费、无需 Key |
| 韩国 | Yahoo Finance Chart `^KS11 / ^KQ11` | 东方财富日K（免费） | 免费、无需 Key |
| 日本 | Yahoo Finance Chart `^N225 / ^TOPX` | 东方财富日K（免费） | 免费、无需 Key |

口径（与整仓「防自欺」一致）：

- **缺什么就写缺**：任何一路取不到 → 该市场标「暂缺」，不补零、不拿别的市场顶替；
  五路全缺 → 本栏整栏缺席（pipeline 不建块）；
- 只用**已收盘日线**做同步率 / 量价判断；当日未收盘的最后一根 K 线在「量价」里标注
  「盘中」且不参与「放量 / 缩量」定档；
- 「互动」只用**同日 / 隔日**关系：隔日传导 = 前一交易日美股涨跌 vs 当日 A股 / 港股涨跌，
  样本不足 8 对就不给结论（写「样本不足」）；
- 相关系数、同步率、量比、β 全部是**描述统计**，不是预测概率，也不是买卖信号；
- 不写涨跌概率 —— 与 2026-12-06 用户要求一致（全篇不再输出「涨跌概率 / 几率条」）。

产物结构（供渲染层与测试共用，绝不各算一套）::

    {
      "available": True,
      "as_of": "2026-12-04",            # 五地里最近一个共同可见的收盘日
      "markets": [                       # 固定顺序：A股 → 港股 → 美股 → 韩国 → 日本
        {"key": "cn", "name": "A股", "proxy": "上证指数", "code": "000001.SH",
         "status": "success", "source": "同花顺 hithink-finance", "source_role": "主源",
         "date": "2026-12-04", "close": 3618.69, "chg_pct": -1.24,
         "amount_yi": 9341.6, "amount_ratio": 1.24, "volume_state": "放量下跌",
         "volume_note": "...", "is_today": False, "stale_days": 1},
        …
      ],
      "interaction": {
        "spread": [...],                # 当日涨跌横向对比（强 → 弱）
        "sync": {...},                  # 两两 20 日涨跌同步率
        "lead": {...},                  # 领涨 / 领跌 / 分化度
        "transmission": {...},          # 美股隔夜 → A股 / 港股次日
        "corr_60d": {...},              # 近 60 日收益相关系数（vs A股）
      },
      "volume": {...},                  # 量价流动汇总（真承接 / 派发 / 缩量）
      "notes": [...],                   # 数据缺口与口径提示（页面上如实打印）
    }

本模块**只取数与归一化**，判断与排版在 `pipeline`（题目要求「加入栏目」＝进日报正文）。
所有网络失败都退化成 `status="unavailable"`，绝不抛异常拖垮整份日报。
"""
from __future__ import annotations

import json
import math
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

CST = timezone(timedelta(hours=8))
BEIJING_OFFSET = timedelta(hours=8)

# ------------------------------------------------------------------
# 数据线标识（页面「数据覆盖」与备用源审计都用同一个名字）
# ------------------------------------------------------------------
SOURCE_NAME = "五地股市联动"
SOURCE_LABEL = "同花顺（A股/港股） + Yahoo Finance（美股/韩国/日本）"

# 同花顺金融数据服务（官方 GitHub 仓库 Hithink-Tech-Org/Financial-API；
# 01-kindle / 04-kindle 用的就是这一套）。Key 只从环境变量读，绝不写进日志或产物。
DEFAULT_BASE_URL = "https://fuyao.aicubes.cn"
# 2026-12-27 按用户要求：ths_token 兼容——secret ths_token 经 workflow 注入为
# THS_TOKEN（本地直传可用小写 ths_token），排在官方名之后、旧名之前，旧配置不破。
API_KEY_ENV_VARS = ("HITHINK_FINANCE_API_KEY", "THS_TOKEN", "THS_API_KEY",
                    "THS_KEY", "ths_token", "API_KEY")
RETRYABLE_CODES = (4001, 5001, 5002, 5003)
MAX_ATTEMPTS = 3
USER_AGENT = "001-daily/linkage/1.0"

# 港股在腾讯的公开行情（同花顺的港股域只公开新股 IPO 接口，见 k-macao/04-kindle 实测）
TENCENT_QUOTE = "https://qt.gtimg.cn/q={codes}"
TENCENT_HK_KLINE = ("https://web.ifzq.gtimg.cn/appstock/app/hkfqkline/get"
                    "?param={code},day,,,{days},qfq")

# 免费源：Yahoo Finance Chart（美股 / 韩国 / 日本）
YAHOO_CHART = "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?range=6mo&interval=1d"
YAHOO_CHART_MIRROR = "https://query2.finance.yahoo.com/v8/finance/chart/{symbol}?range=6mo&interval=1d"

# 东方财富日 K（免费兜底；secid 前缀 1=A股 0=深/京 100=港股指数 105/106=美股 100=日韩）
EM_KLINE = ("https://push2his.eastmoney.com/api/qt/stock/kline/get"
            "?secid={secid}&fields1=f1,f2,f3&fields2=f51,f52,f53,f54,f55,f56,f57"
            "&klt=101&fqt=1&end=20500101&lmt={limit}")

# 五个市场（固定阅读顺序：A股 → 港股 → 美股 → 韩国 → 日本）
#   ths：同花顺 thscode（A股 / 港股各试一次，港股实测会被拒 → 自动转腾讯）
#   yahoo：免费源代码；em：东方财富 secid（免费兜底）
MARKETS: Tuple[Dict, ...] = (
    {"key": "cn", "name": "A股", "proxy": "上证指数", "ths": "000001.SH",
     "tencent": None, "yahoo": "000001.SS", "em": "1.000001", "market": "A股"},
    {"key": "hk", "name": "港股", "proxy": "恒生指数", "ths": "HSI.HK",
     "tencent": "hkHSI", "yahoo": "^HSI", "em": "100.HSI", "market": "港股"},
    {"key": "us", "name": "美股", "proxy": "标普 500", "ths": None,
     "tencent": None, "yahoo": "^GSPC", "em": "105.SPX", "market": "美股"},
    {"key": "kr", "name": "韩国", "proxy": "韩国综合指数", "ths": None,
     "tencent": None, "yahoo": "^KS11", "em": "100.KS11", "market": "韩国"},
    {"key": "jp", "name": "日本", "proxy": "日经 225", "ths": None,
     "tencent": None, "yahoo": "^N225", "em": "100.N225", "market": "日本"},
)
MARKET_KEYS = tuple(m["key"] for m in MARKETS)
MARKET_BY_KEY = {m["key"]: m for m in MARKETS}

# 量价定档（成交额相对过去 20 日均值）
VOLUME_BANDS = (
    (1.20, "放量"), (0.85, "量能持平"), (0.00, "缩量"),
)
# 同步率 / 传导样本门槛：不足就不给结论（写「样本不足」）
MIN_PAIRS = 8
SYNC_WINDOW = 20          # 同步率窗口（交易日）
CORR_WINDOW = 60          # 相关系数窗口（交易日）
TRANSMIT_WINDOW = 20      # 隔夜传导窗口（配对样本）


# ------------------------------------------------------------------
# 小工具
# ------------------------------------------------------------------
def _num(value) -> Optional[float]:
    """接口数字 → float；None / 非数字一律 None（不补零）。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return None


def _pct(value) -> Optional[float]:
    """涨跌幅统一保留 2 位（页面与测试共用同一口径）。"""
    num = _num(value)
    return None if num is None else round(num, 2)


def _default_fetch(url, headers, timeout):
    request = Request(url, headers=headers, method="GET")
    with urlopen(request, timeout=timeout) as response:  # noqa: S310 固定公开源
        return response.read()


def api_key_from_env(environ=None) -> str:
    """按官方名优先顺序取同花顺 API Key；没有就返回空串（本栏自动走免费备用源）。"""
    env = os.environ if environ is None else environ
    for name in API_KEY_ENV_VARS:
        value = (env.get(name) or "").strip()
        if value:
            return value
    return ""


class ThsError(RuntimeError):
    """同花顺接口业务错误（code != 0）或网络失败。"""

    def __init__(self, message, code=None):
        super().__init__(message)
        self.code = code


class ThsClient:
    """同花顺金融数据服务 REST 客户端：只认信封 ``code == 0``，限流 / 5xxx 退避重试。

    与 k-macao/04-kindle 的 `tools/fetch_stocks.py` 同一套约定（同一份官方文档）：
    成功 = HTTP 200 **且** 信封 code==0；1xxx（参数）/ 2xxx（未认证）不重试；
    4001（限流）与 5xxx（服务端）退避重试，最多 3 次。
    """

    def __init__(self, base_url=DEFAULT_BASE_URL, api_key="", fetch=None,
                 timeout=20, sleep=None, max_attempts=MAX_ATTEMPTS):
        import time as _time
        self.base_url = (base_url or DEFAULT_BASE_URL).rstrip("/")
        self.api_key = api_key or ""
        self.fetch = fetch or _default_fetch
        self.timeout = timeout
        self.sleep = sleep or _time.sleep
        self.max_attempts = max(1, max_attempts)

    def get(self, path, params=None):
        query = urlencode(params or {})
        url = self.base_url + path + (("?" + query) if query else "")
        headers = {"X-api-key": self.api_key, "User-Agent": USER_AGENT,
                   "Accept": "application/json"}
        last_error = None
        for attempt in range(1, self.max_attempts + 1):
            try:
                raw = self.fetch(url, headers, self.timeout)
            except HTTPError as exc:
                last_error = ThsError(f"同花顺接口 HTTP {exc.code}")
                if exc.code < 500 or attempt == self.max_attempts:
                    raise last_error from exc
                self.sleep(2 ** (attempt - 1))
                continue
            except (URLError, TimeoutError, OSError) as exc:
                last_error = ThsError(f"连接同花顺接口失败：{exc}")
                if attempt == self.max_attempts:
                    raise last_error from exc
                self.sleep(2 ** (attempt - 1))
                continue
            try:
                envelope = json.loads(raw.decode("utf-8"))
            except (ValueError, UnicodeDecodeError) as exc:
                raise ThsError(f"同花顺接口返回的不是有效 JSON：{exc}") from exc
            if not isinstance(envelope, dict) or "code" not in envelope:
                raise ThsError("同花顺接口响应缺少 code 信封")
            code = envelope.get("code")
            if code == 0:
                data = envelope.get("data")
                return data if isinstance(data, dict) else {}
            message = str(envelope.get("message") or "未知错误")
            last_error = ThsError(f"同花顺接口 code={code}：{message}", code=code)
            if code not in RETRYABLE_CODES or attempt == self.max_attempts:
                raise last_error
            self.sleep(2 ** (attempt - 1))
        raise last_error or ThsError("同花顺接口请求重试次数用尽")


# ------------------------------------------------------------------
# 日线归一化（五个市场共用同一种 bar 结构）
# ------------------------------------------------------------------
def _bar(day, close, amount=None, volume=None, **extra) -> Optional[Dict]:
    """一条日线：日期 + 收盘 + 成交额（元 / 当地货币）+ 可选成交量。"""
    text = str(day or "").strip()[:10]
    if len(text) != 10 or text[4] != "-":
        return None
    close = _num(close)
    if close is None or close <= 0:
        return None
    bar = {"date": text, "close": round(close, 4),
           "amount": _num(amount), "volume": _num(volume)}
    bar.update(extra)
    return bar


def _sort_bars(bars) -> List[Dict]:
    """按日期升序去重（同一天只留最后一条）。"""
    table = {}
    for bar in bars or []:
        if isinstance(bar, dict) and bar.get("date"):
            table[bar["date"]] = bar
    return [table[d] for d in sorted(table)]


def parse_ths_history(data, limit=None, expect_code=None) -> List[Dict]:
    """同花顺 `historical-batch` 响应 → 升序日线（取 item 里第一组）。

    官方文档字段：``date_ms`` / ``open_price`` / ``high_price`` / ``low_price`` /
    ``close_price`` / ``volume`` / ``turnover``。日期按北京时间折成 YYYY-MM-DD。

    ``expect_code``：要求返回组自带的 ``thscode`` 与请求代码一致——多代码批量接口
    偶尔会把别的标的的数据塞在同一信封里，宁可这一路判失败也不要「张冠李戴」
    （响应里没带 thscode 时不做此校验，仍按顺序取第一组）。
    """
    groups = (data or {}).get("item") or []
    if not groups:
        return []
    group = next((g for g in groups if isinstance(g, dict) and g.get("item")), None)
    if not group:
        return []
    if expect_code:
        got = str(group.get("thscode") or group.get("code") or "").strip()
        if got and got.upper() != str(expect_code).strip().upper():
            return []
    bars = []
    for raw in group.get("item") or []:
        if not isinstance(raw, dict):
            continue
        stamp = raw.get("date_ms")
        if not isinstance(stamp, (int, float)):
            continue
        day = (datetime.fromtimestamp(stamp / 1000, tz=timezone.utc) + BEIJING_OFFSET)
        bars.append(_bar(day.strftime("%Y-%m-%d"), raw.get("close_price"),
                         raw.get("turnover"), raw.get("volume")))
    bars = _sort_bars(bars)
    return bars[-limit:] if limit and limit > 0 else bars


def parse_yahoo_bars(payload) -> List[Dict]:
    """Yahoo Chart 响应 → 升序日线（收盘 + 成交额；成交额缺失时为 None，不补零）。"""
    try:
        result = (payload or {})["chart"]["result"][0]
        stamps = result.get("timestamp") or []
        quote = result["indicators"]["quote"][0]
        closes = quote.get("close") or []
        volumes = quote.get("volume") or []
    except (KeyError, TypeError, IndexError, AttributeError):
        return []
    bars = []
    for i, ts in enumerate(stamps):
        if i >= len(closes) or closes[i] is None:
            continue
        try:
            day = datetime.fromtimestamp(int(ts), CST).strftime("%Y-%m-%d")
        except (ValueError, OSError, OverflowError):
            continue
        bars.append(_bar(day, closes[i], None, volumes[i] if i < len(volumes) else None,
                         from_yahoo=True))
    return _sort_bars(bars)


def parse_em_bars(payload, limit=None) -> List[Dict]:
    """东方财富日 K → 升序日线（金额在 f57，成交量在 f56；缺失就 None）。"""
    klines = ((payload or {}).get("data") or {}).get("klines") or []
    bars = []
    for line in klines:
        parts = str(line).split(",")
        if len(parts) < 7:
            continue
        bars.append(_bar(parts[0], parts[2], parts[6], parts[5], from_eastmoney=True))
    bars = _sort_bars(bars)
    return bars[-limit:] if limit and limit > 0 else bars


def parse_tencent_quote_line(line) -> Optional[Dict]:
    """腾讯 ``v_hkHSI="100~恒生指数~HSI~...";`` 一行 → 快照 dict（字段下标同 04-kindle）。"""
    line = (line or "").strip()
    if not line.startswith("v_") or '="' not in line:
        return None
    head, _, payload = line.partition('="')
    code = head[2:].strip()
    fields = payload.rstrip('";').split("~")
    if not code or len(fields) <= 37:
        return None
    return {
        "code": code,
        "name": fields[1].strip(),
        "close": _num(fields[3]),
        "prev_close": _num(fields[4]),
        "chg_pct": _num(fields[32]),
        "amount_wan": _num(fields[37]),      # 腾讯给的是万元
        "quote_time": fields[30].strip(),
    }


def parse_tencent_hk_kline(payload) -> List[Dict]:
    """腾讯港股日线（``data[code]["qfqday"]`` 或 ``day``）→ 升序日线。"""
    try:
        data = (payload or {}).get("data") or {}
        block = next(iter(data.values())) if data else {}
        rows = block.get("qfqday") or block.get("day") or []
    except (AttributeError, TypeError):
        return []
    bars = []
    for row in rows:
        if not isinstance(row, (list, tuple)) or len(row) < 3:
            continue
        # [日期, 开, 收, 高, 低, 成交量(手), 成交额(元)]（位数不足时后两项为 None）
        amount = row[6] if len(row) > 6 else None
        bars.append(_bar(row[0], row[2], amount, row[5] if len(row) > 5 else None,
                         from_tencent=True))
    return _sort_bars(bars)


# ------------------------------------------------------------------
# 取数：每个市场「同花顺 → 腾讯 → Yahoo → 东财」按顺序退让
# ------------------------------------------------------------------
def _fetch_json(fetch, url, timeout=20):
    """GET 一个 JSON；任何失败返回 None（单路失败不抛异常）。"""
    try:
        raw = fetch(url, {"User-Agent": USER_AGENT, "Accept": "application/json"}, timeout)
        return json.loads(raw.decode("utf-8"))
    except Exception:      # noqa: BLE001 单路失败只影响该市场
        return None


def _history_ths(client, thscode, days) -> List[Dict]:
    """同花顺历史批（1d / forward 前复权），近 ``days`` 根。"""
    if not client or not thscode:
        return []
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    start_ms = now_ms - (days * 2 + 10) * 24 * 3600 * 1000
    data = client.get("/api/a-share-index/prices/historical-batch",
                      {"thscodes": thscode, "interval": "1d",
                       "start": start_ms, "end": now_ms, "adjust": "forward"})
    return parse_ths_history(data, limit=days, expect_code=thscode)


def _history_tencent(fetch, code, days, timeout=20) -> Tuple[List[Dict], Optional[Dict]]:
    """腾讯港股：日线 + 当日快照（快照用来补成交额与盘中表现）。"""
    if not code:
        return [], None
    payload = _fetch_json(fetch, TENCENT_HK_KLINE.format(code=code, days=max(30, days)),
                          timeout)
    bars = parse_tencent_hk_kline(payload)
    quote = None
    try:
        raw = fetch(TENCENT_QUOTE.format(codes=code),
                    {"User-Agent": USER_AGENT, "Referer": "https://finance.qq.com/"},
                    timeout)
        text = raw.decode("gbk") if isinstance(raw, bytes) else str(raw)
        for line in text.split(";"):
            quote = parse_tencent_quote_line(line) or quote
    except Exception:      # noqa: BLE001 快照失败不影响日线
        quote = None
    return bars, quote


def _history_yahoo(fetch, symbol, timeout=20) -> List[Dict]:
    """Yahoo 日线（query1 → query2 同格式镜像）。"""
    for template in (YAHOO_CHART, YAHOO_CHART_MIRROR):
        payload = _fetch_json(fetch, template.format(symbol=symbol), timeout)
        bars = parse_yahoo_bars(payload)
        if bars:
            return bars
    return []


def _history_em(fetch, secid, days, timeout=20) -> List[Dict]:
    """东方财富日 K（免费兜底），近 ``days`` 根。"""
    payload = _fetch_json(fetch, EM_KLINE.format(secid=secid, limit=max(30, days)), timeout)
    return parse_em_bars(payload, limit=days)


def fetch_market(spec: Dict, *, fetch=None, client=None, days=90, timeout=20) -> Dict:
    """抓一个市场的日线，返回 ``{"bars", "source", "source_role", "errors"}``。

    顺序（A股 / 港股先走同花顺，其余直接走免费源）：

      A股  同花顺（有 Key 时）→ 东财日K
      港股 同花顺（实测无港股行情，必然被拒）→ 腾讯日线 + 快照 → 东财日K
      美股 / 韩国 / 日本   Yahoo → 东财日K

    每一路失败都记进 ``errors``，全部失败返回空 bars（调用方标「暂缺」）。
    """
    fetch = fetch or _default_fetch
    errors: List[str] = []
    thscode = spec.get("ths")
    if client and thscode:
        try:
            bars = _history_ths(client, thscode, days)
            if bars:
                return {"bars": bars, "source": "同花顺 hithink-finance",
                        "source_role": "主源", "errors": errors}
            errors.append("同花顺历史批返回空")
        except ThsError as exc:
            # 港股实测 code=1002（同花顺只有 A 股行情），这是预期内的路径，不算故障。
            errors.append(f"同花顺：{exc}")
        except Exception as exc:      # noqa: BLE001
            errors.append(f"同花顺：{type(exc).__name__}")
    if spec.get("tencent"):
        try:
            bars, quote = _history_tencent(fetch, spec["tencent"], days, timeout)
            if bars:
                if quote and quote.get("close") is not None:
                    bars = _apply_quote(bars, quote)
                # 来源名只写「腾讯公开行情」；「同花顺没有港股行情」这件事写在数据缺口说明里，
                # 不在来源名里重复，也不冒充备用源编号（见 fetch_all 的 notes）。
                return {"bars": bars, "source": "腾讯公开行情",
                        "source_role": "港股专用源", "errors": errors}
            errors.append("腾讯港股日线返回空")
        except Exception as exc:      # noqa: BLE001
            errors.append(f"腾讯：{type(exc).__name__}")
    if spec.get("yahoo"):
        try:
            bars = _history_yahoo(fetch, spec["yahoo"], timeout)
            if bars:
                return {"bars": bars, "source": "Yahoo Finance Chart",
                        "source_role": "主源" if not thscode else "备用源2",
                        "errors": errors}
            errors.append("Yahoo 日线返回空")
        except Exception as exc:      # noqa: BLE001
            errors.append(f"Yahoo：{type(exc).__name__}")
    if spec.get("em"):
        try:
            bars = _history_em(fetch, spec["em"], days, timeout)
            if bars:
                return {"bars": bars, "source": "东方财富 日K", "source_role": "备用源",
                        "errors": errors}
            errors.append("东方财富日K返回空")
        except Exception as exc:      # noqa: BLE001
            errors.append(f"东财：{type(exc).__name__}")
    return {"bars": [], "source": "", "source_role": "", "errors": errors}


def _apply_quote(bars, quote) -> List[Dict]:
    """把腾讯快照的今日成交额补进最后一根日线（日线成交额为空时才补，不覆盖真实值）。"""
    if not bars:
        return bars
    out = [dict(bar) for bar in bars]
    last = out[-1]
    if last.get("amount") is None and quote.get("amount_wan") is not None:
        last["amount"] = round(float(quote["amount_wan"]) * 10000.0, 2)
    if quote.get("chg_pct") is not None:
        last["chg_pct"] = _pct(quote["chg_pct"])
    last["intraday"] = not _quote_closed(quote.get("quote_time"))
    return out


def _quote_closed(quote_time: str) -> bool:
    """腾讯快照时间是否已过港股收盘（16:08 之后按已收盘算）。"""
    text = str(quote_time or "").strip()
    for fmt in ("%Y/%m/%d %H:%M:%S", "%Y/%m/%d %H:%M"):
        try:
            stamp = datetime.strptime(text, fmt)
        except (TypeError, ValueError):
            continue
        return (stamp.hour, stamp.minute) >= (16, 8)
    return True        # 解析不了时按已收盘处理（保守：不把盘中当收盘）


# ------------------------------------------------------------------
# 指标：涨跌、成交额量比、量价定档
# ------------------------------------------------------------------
def change_pct(bars) -> Optional[float]:
    """最近两根日线的涨跌幅（%）。"""
    if not bars or len(bars) < 2:
        return None
    prev, last = bars[-2].get("close"), bars[-1].get("close")
    if not prev or last is None:
        return None
    return _pct((float(last) / float(prev) - 1) * 100)


def liquidity_ratio(bars, window=20) -> Optional[Dict]:
    """最新一根的「量比」：优先成交额口径，没有成交额时退到成交量口径。

    返回 ``{"ratio": 1.24, "basis": "成交额"}``；样本不足 5 根返回 None
    （避免「2 天均值」冒充 20 日均值）。两个口径**不混用**：同一市场要么算成交额、
    要么算成交量，页面会标明是哪一种——Yahoo 不提供成交额，美股 / 韩国 / 日本走成交量口径。
    """
    if not bars or len(bars) < 2:
        return None
    for key, label in (("amount", "成交额"), ("volume", "成交量")):
        last = bars[-1].get(key)
        if last is None:
            continue
        history = [b.get(key) for b in bars[-(window + 1):-1] if b.get(key)]
        if len(history) < 5:
            continue
        avg = sum(history) / len(history)
        if avg <= 0:
            continue
        return {"ratio": round(float(last) / avg, 2), "basis": label}
    return None


def amount_ratio(bars, window=20) -> Optional[float]:
    """兼容旧接口：只返回量比数值（口径见 :func:`liquidity_ratio`）。"""
    item = liquidity_ratio(bars, window)
    return item["ratio"] if item else None


def volume_state(chg: Optional[float], ratio: Optional[float], basis="成交额") -> Tuple[str, str]:
    """量价定档 → (状态, 说明)。

    涨跌 × 量比两维：放量上涨=真承接、放量下跌=派发、缩量上涨=量价背离、
    缩量下跌=缩量整理；量比缺失 → 「成交额暂缺」（不猜）。
    """
    if chg is None:
        return "暂缺", "涨跌幅暂缺，不做量价判断"
    if ratio is None:
        return "量能暂缺", "日线量能样本不足 5 根，算不出量比（不猜）"
    band = next(label for floor, label in VOLUME_BANDS if ratio >= floor)
    if chg > 0 and band == "放量":
        return "放量上涨 · 真承接", f"{basis}为 20 日均值的 {ratio:.2f} 倍，价格上行有量配合"
    if chg > 0 and band == "缩量":
        return "缩量上涨 · 量价背离", f"{basis}只有 20 日均值的 {ratio:.2f} 倍，涨得虚"
    if chg < 0 and band == "放量":
        return "放量下跌 · 派发", f"{basis}放到 20 日均值的 {ratio:.2f} 倍，下跌有量说明在出货"
    if chg < 0 and band == "缩量":
        return "缩量下跌 · 缩量整理", f"{basis}只有 20 日均值的 {ratio:.2f} 倍，跌但没恐慌盘"
    return f"{band} · 方向不明", f"{basis}为 20 日均值的 {ratio:.2f} 倍，涨跌与量能都不极端"


def _returns_map(bars) -> Dict[str, float]:
    """日线 → {前一交易日: 当日涨跌幅}（只用相邻两根，不跨缺口硬算）。"""
    out = {}
    for prev, cur in zip(bars, bars[1:]):
        if not prev.get("close") or cur.get("close") is None:
            continue
        out[cur["date"]] = round((float(cur["close"]) / float(prev["close"]) - 1) * 100, 4)
    return out


def sync_rate(a_returns: Dict[str, float], b_returns: Dict[str, float],
              window=SYNC_WINDOW) -> Optional[Dict]:
    """两个市场近 ``window`` 个共同交易日的涨跌同步率。

    同步率的定义要能一句话说清：**方向相同（同涨或同跌）的天数占比**；
    另附「同向幅度 ±0.5 个百分点以内」的宽容口径与共同天数，避免把
    「都涨了 0.1%」和「都涨了 3%」当成同一件事。
    """
    days = sorted(set(a_returns) & set(b_returns))[-window:]
    if len(days) < MIN_PAIRS:
        return None
    same_dir = 0
    tolerant = 0
    for day in days:
        x, y = a_returns[day], b_returns[day]
        if (x > 0 and y > 0) or (x < 0 and y < 0):
            same_dir += 1
        if abs(x - y) <= 0.5:
            tolerant += 1
    n = len(days)
    return {"n": n, "same_dir": same_dir, "tolerant": tolerant,
            "rate": round(same_dir / n * 100, 1),
            "tolerant_rate": round(tolerant / n * 100, 1),
            "since": days[0], "until": days[-1]}


def correlation(a_returns: Dict[str, float], b_returns: Dict[str, float],
                window=CORR_WINDOW) -> Optional[float]:
    """近 ``window`` 个共同交易日收益的皮尔逊相关系数（描述统计，不是预测）。"""
    days = sorted(set(a_returns) & set(b_returns))[-window:]
    if len(days) < MIN_PAIRS:
        return None
    xs = [a_returns[d] for d in days]
    ys = [b_returns[d] for d in days]
    mx, my = sum(xs) / len(xs), sum(ys) / len(ys)
    vx = sum((x - mx) ** 2 for x in xs)
    vy = sum((y - my) ** 2 for y in ys)
    if vx <= 0 or vy <= 0:
        return None
    cov = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    return round(cov / math.sqrt(vx * vy), 2)


def transmission(leader_returns: Dict[str, float], follower_returns: Dict[str, float],
                 window=TRANSMIT_WINDOW) -> Optional[Dict]:
    """隔夜传导：leader 某日涨跌 vs follower **下一个共同交易日**涨跌。

    配对规则只用两个市场都有的交易日序列：取 follower 有收益的日期，找 leader
    在该日之前最近一个有收益的日期（美股与 A/H 时区不同，靠「上一根」对齐，
    不用日历减法硬凑）。样本 < MIN_PAIRS 返回 None（页面写「样本不足」）。
    """
    leader_days = sorted(leader_returns)
    if not leader_days:
        return None
    pairs = []
    for day in sorted(follower_returns):
        prior = [d for d in leader_days if d < day]
        if not prior:
            continue
        pairs.append((leader_returns[prior[-1]], follower_returns[day]))
    pairs = pairs[-window:]
    if len(pairs) < MIN_PAIRS:
        return None
    same = sum(1 for x, y in pairs if (x > 0 and y > 0) or (x < 0 and y < 0))
    n = len(pairs)
    # 简单 β：leader 每变动 1%，follower 平均同向变动多少（最小二乘斜率）
    mx = sum(x for x, _ in pairs) / n
    my = sum(y for _, y in pairs) / n
    vx = sum((x - mx) ** 2 for x, _ in pairs)
    beta = round(sum((x - mx) * (y - my) for x, y in pairs) / vx, 3) if vx > 0 else None
    return {"n": n, "same_dir": same, "rate": round(same / n * 100, 1), "beta": beta,
            "leader_label": "上一交易日", "follower_label": "下一交易日"}


# ------------------------------------------------------------------
# 组装：五地一张表
# ------------------------------------------------------------------
def _stale_days(day_text: str, today: date) -> Optional[int]:
    """报告日与数据日之间差几个自然日（页面标「滞后 N 天」）。"""
    try:
        day = datetime.strptime(str(day_text)[:10], "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return None
    return max(0, (today - day).days)


def build_row(spec: Dict, fetched: Dict, today: date) -> Dict:
    """一个市场 → 一行结构化结果（缺数据时 status=unavailable，字段留 None）。"""
    bars = _sort_bars(fetched.get("bars") or [])
    row = {
        "key": spec["key"], "name": spec["name"], "proxy": spec["proxy"],
        "status": "success" if bars else "unavailable",
        "source": fetched.get("source") or "", "source_role": fetched.get("source_role") or "",
        "date": None, "close": None, "chg_pct": None, "amount_yi": None, "volume": None,
        "amount_ratio": None, "ratio_basis": "", "volume_state": "", "volume_note": "",
        "is_today": False, "stale_days": None, "intraday": False,
        "errors": list(fetched.get("errors") or []),
        "bars": bars,
    }
    if not bars:
        row["volume_state"] = "暂缺"
        row["volume_note"] = "日线没取到，本市场整行标暂缺（不补零、不拿别的市场顶替）"
        return row
    last = bars[-1]
    row["date"] = last.get("date")
    row["close"] = last.get("close")
    row["chg_pct"] = last.get("chg_pct")
    if row["chg_pct"] is None:
        row["chg_pct"] = change_pct(bars)
    amount = last.get("amount")
    row["amount_yi"] = round(float(amount) / 1e8, 2) if amount else None
    # 没有成交额的市场（Yahoo 美股 / 韩国 / 日本）改显成交量，页面不出现空白的「成交额」列
    row["volume"] = last.get("volume")
    ratio = liquidity_ratio(bars)
    row["amount_ratio"] = ratio["ratio"] if ratio else None
    row["ratio_basis"] = ratio["basis"] if ratio else ""
    row["intraday"] = bool(last.get("intraday"))
    row["is_today"] = str(row["date"] or "") == today.isoformat()
    row["stale_days"] = _stale_days(row["date"], today)
    row["volume_state"], row["volume_note"] = volume_state(
        row["chg_pct"], row["amount_ratio"], row["ratio_basis"] or "成交额")
    if row["intraday"]:
        row["volume_note"] += "（当日尚未收盘，量比随时会变）"
    return row


def _lead_summary(rows: List[Dict]) -> Dict:
    """当日横向对比：最强 / 最弱 / 分化度（极差）+ 一句话定调（只描述，不预测）。"""
    scored = [(r["name"], r["chg_pct"]) for r in rows
              if r.get("status") == "success" and r.get("chg_pct") is not None]
    if not scored:
        return {"available": False}
    strong = max(scored, key=lambda x: x[1])
    weak = min(scored, key=lambda x: x[1])
    spread = round(strong[1] - weak[1], 2)
    if spread < 0.8:
        tone = "五地涨跌几乎同步，属于同一条宏观命令驱动的行情"
    elif spread < 2.5:
        tone = "五地有分化但不极端，属于各走各的局部行情"
    else:
        tone = "五地分化明显，跨市场对冲比追单边更有意义"
    return {"available": True, "strong": strong, "weak": weak, "spread": spread,
            "n": len(scored), "tone": tone}


def _volume_summary(rows: List[Dict]) -> Dict:
    """量价流动汇总：真承接 / 派发 / 缩量整理各几个市场，并点名。"""
    buckets = {"真承接": [], "派发": [], "量价背离": [], "缩量整理": [], "其他": []}
    for row in rows:
        if row.get("status") != "success":
            continue
        state = str(row.get("volume_state") or "")
        if state.startswith("放量上涨"):
            buckets["真承接"].append(row["name"])
        elif state.startswith("放量下跌"):
            buckets["派发"].append(row["name"])
        elif state.startswith("缩量上涨"):
            buckets["量价背离"].append(row["name"])
        elif state.startswith("缩量下跌"):
            buckets["缩量整理"].append(row["name"])
        else:
            buckets["其他"].append(row["name"])
    total = sum(len(v) for v in buckets.values())
    if total == 0:
        return {"available": False}
    if buckets["派发"] and not buckets["真承接"]:
        tone = "量在往外走：只有放量下跌、没有放量上涨，属于派发日"
    elif buckets["真承接"] and not buckets["派发"]:
        tone = "量在往里走：出现放量上涨、没有放量下跌，属于真承接日"
    elif buckets["真承接"] and buckets["派发"]:
        tone = "五地量能各走各的：一边放量承接、一边放量派发，属于换手剧烈的分化日"
    else:
        tone = "五地都没有放量信号，属于缩量观望日（涨跌都不算数）"
    return {"available": True, "buckets": buckets, "total": total, "tone": tone}


def fetch_all(*, fetch=None, client=None, today=None, days=90,
              markets=MARKETS, timeout=20, workers=5) -> Dict:
    """抓齐五个市场并算好互动 / 量价指标 → 本栏结构化结果。

    ``fetch`` / ``client`` 可注入（单测完全离线）；网络失败只会让对应市场「暂缺」。
    """
    fetch = fetch or _default_fetch
    today = today or datetime.now(CST).date()
    client = client if client is not None else (
        ThsClient(api_key=api_key_from_env()) if api_key_from_env() else None)
    fetched: Dict[str, Dict] = {}
    with ThreadPoolExecutor(max_workers=max(1, min(workers, len(markets)))) as pool:
        jobs = {pool.submit(fetch_market, spec, fetch=fetch, client=client,
                            days=days, timeout=timeout): spec["key"]
                for spec in markets}
        for job, key in jobs.items():
            try:
                fetched[key] = job.result()
            except Exception as exc:      # noqa: BLE001 单市场异常不拖垮整栏
                fetched[key] = {"bars": [], "source": "", "source_role": "",
                                "errors": [f"{type(exc).__name__}: {exc}"]}
    rows = [build_row(spec, fetched.get(spec["key"]) or {}, today) for spec in markets]

    notes: List[str] = []
    if not any(r["status"] == "success" for r in rows):
        notes.append("五路日线全部没取到，本栏整栏缺席（不用旧值顶替）")
        return {"available": False, "as_of": None, "markets": rows,
                "interaction": {}, "volume": {}, "notes": notes,
                "source": SOURCE_NAME}
    for row in rows:
        if row["status"] != "success":
            notes.append(f"{row['name']}：{('；'.join(row['errors'][:2]) or '日线暂缺')}")
        elif row.get("source_role") == "港股专用源":
            # 港股这条固定口径要说清楚：同花顺只公开 A 股，港股走腾讯公开行情。
            notes.append(f"港股：同花顺无港股行情，走{row['source']}")
        elif row.get("source_role") not in ("", "主源"):
            notes.append(f"{row['name']}：走{row['source_role']}（{row['source']}）")

    ok_rows = [r for r in rows if r["status"] == "success"]
    as_of = max((r["date"] for r in ok_rows if r.get("date")), default=None)

    returns = {r["key"]: _returns_map(r["bars"]) for r in ok_rows}
    spread = [{"name": r["name"], "chg_pct": r["chg_pct"], "date": r["date"],
               "status": r["status"], "volume_state": r["volume_state"]}
              for r in rows]
    spread.sort(key=lambda x: (x["chg_pct"] is None, -(x["chg_pct"] or 0)))

    # 只算「以A股为中心 + 隔夜源美股」的 5 对：读者关心的是「A股被谁带、美股带给谁」，
    # 任意两地两两求相关不是新信息，版面留给量价与传导部分（全站一页推送的字数预算）。
    pairs = [("cn", "hk"), ("cn", "us"), ("cn", "kr"), ("cn", "jp"), ("us", "jp")]
    sync_map = {}
    corr_map = {}
    labels = {m["key"]: m["name"] for m in MARKETS}
    for a, b in pairs:
        if a not in returns or b not in returns:
            continue
        label = f"{labels[a]}↔{labels[b]}"
        rate = sync_rate(returns[a], returns[b])
        if rate:
            sync_map[label] = rate
        corr = correlation(returns[a], returns[b])
        if corr is not None:
            corr_map[label] = corr

    # 隔夜传导：美股（上一交易日；A股 / 港股时区在前）→ A股 / 港股 / 韩国 / 日本
    transmit = {}
    if "us" in returns:
        for key in ("cn", "hk", "kr", "jp"):
            if key not in returns:
                continue
            item = transmission(returns["us"], returns[key])
            if item:
                transmit[f"美股→{labels[key]}"] = item

    strongest = None
    if corr_map:
        pair_label, value = max(corr_map.items(), key=lambda kv: kv[1])
        strongest = {"pair": pair_label, "corr": value}

    return {
        "available": True,
        "as_of": as_of,
        "today": today.isoformat(),
        "source": SOURCE_NAME,
        "source_label": SOURCE_LABEL,
        "markets": rows,
        "interaction": {
            "spread": spread,
            "lead": _lead_summary(rows),
            "sync": sync_map,
            "corr": corr_map,
            "strongest": strongest,
            "transmission": transmit,
            "window": {"sync": SYNC_WINDOW, "corr": CORR_WINDOW,
                       "transmit": TRANSMIT_WINDOW},
        },
        "volume": _volume_summary(rows),
        "notes": notes,
    }


# ------------------------------------------------------------------
# 渲染（供 pipeline 的 kit 排版；五套主题共用同一份结构化结果）
# ------------------------------------------------------------------
# 表格里的量价状态只写短标签（完整解释在「量价流动汇总」与说明里），省版面
_STATE_SHORT = {"放量上涨": "放量涨", "放量下跌": "放量跌",
                "缩量上涨": "缩量涨", "缩量下跌": "缩量跌", "量能持平": "量能平"}


def _short_state(state) -> str:
    text = str(state or "").strip()
    for full, short in _STATE_SHORT.items():
        if text.startswith(full):
            return short + text[len(full):]
    return text or "—"


def _compact(value) -> str:
    """大数压缩成「万 / 亿」可读形式（成交量用；单位保持原口径，不换算成金额）。"""
    try:
        num = float(value)
    except (TypeError, ValueError):
        return "—"
    if abs(num) >= 1e8:
        return f"{num / 1e8:,.2f} 亿"
    if abs(num) >= 1e4:
        return f"{num / 1e4:,.1f} 万"
    return f"{num:,.0f}"


def _amount_text(value_yi) -> str:
    if value_yi is None:
        return "—"
    value = float(value_yi)
    if value >= 10000:
        return f"{value / 10000:,.2f} 万亿"
    return f"{value:,.0f} 亿"


def render_section(res, kit) -> str:
    """把 fetch_all 的结构化结果排成正文（表格 / 键值块）。

    kit 提供 ``table(headers, rows, aligns)`` / ``kv(pairs)`` / ``sub(title)`` /
    ``note(text)`` —— 与 pipeline 其它栏目同一批原语，五个主题自动同款。
    缺数据如实写「暂缺」，没有一行是补出来的。
    """
    if not res or not res.get("available"):
        return ""
    esc = getattr(kit, "esc", str)
    parts: List[str] = []

    # ① 五地一张表（互动关系 + 量价流动，一屏读完）
    rows = []
    for row in res.get("markets") or []:
        if row.get("status") == "success":
            chg = row.get("chg_pct")
            chg_txt = "—" if chg is None else f"{chg:+.2f}%"
            amount = _amount_text(row.get("amount_yi"))
            if row.get("amount_yi") is None and row.get("volume"):
                amount = f"量 {_compact(row['volume'])}（无成交额）"
            ratio = row.get("amount_ratio")
            ratio_txt = "—" if ratio is None else f"{ratio:.2f}×"
            tone = "当日" if row.get("is_today") else f"滞后 {row.get('stale_days')} 天"
            rows.append([f'{esc(row["name"])} · {esc(row["proxy"])}',
                         f"{esc(str(row.get('date') or '—'))}（{tone}）",
                         chg_txt, amount, ratio_txt,
                         esc(_short_state(row.get("volume_state")))])
        else:
            rows.append([f'{esc(row["name"])} · {esc(row["proxy"])}', "暂缺", "—", "—", "—",
                         "暂缺（" + esc((row.get("errors") or ["日线未取到"])[0]) + "）"])
    parts.append(kit.table(
        ["市场 · 观察标的", "数据日", "涨跌", "成交额", "量比", "量价状态"],
        rows, aligns=["left", "left", "right", "right", "right", "left"]))

    lead = (res.get("interaction") or {}).get("lead") or {}
    if lead.get("available"):
        # 强弱只用一句话说完（极差已含在句子里），不再单列一行「分化定调」——定调正文下面有
        parts.append(kit.kv([
            ("当日强弱", f'{esc(str(lead["strong"][0]))} {lead["strong"][1]:+.2f}% 领涨 · '
                        f'{esc(str(lead["weak"][0]))} {lead["weak"][1]:+.2f}% 领跌 · '
                        f'极差 {lead["spread"]:.2f}pp'),
        ]))

    # ② 互动关系：同步率 + 相关系数 + 隔夜传导
    sync_map = (res.get("interaction") or {}).get("sync") or {}
    corr_map = (res.get("interaction") or {}).get("corr") or {}
    if sync_map or corr_map:
        rows = []
        for label in sync_map:
            rate = sync_map[label]
            corr = corr_map.get(label)
            rows.append([esc(label), f'{rate["rate"]:.1f}%（{rate["same_dir"]}/{rate["n"]}）',
                         f'{rate["tolerant_rate"]:.1f}%',
                         "—" if corr is None else f"{corr:+.2f}"])
        parts.append(kit.sub("互动关系（同涨同跌 / 幅度接近 / 收益相关）"))
        parts.append(kit.table(
            ["市场对", "方向同步率", "幅度接近率（±0.5pp）", "近 60 日相关系数"],
            rows, aligns=["left", "right", "right", "right"]))

    transmit = (res.get("interaction") or {}).get("transmission") or {}
    if transmit:
        rows = []
        for label, item in transmit.items():
            beta = item.get("beta")
            rows.append([esc(label),
                         f'{item["rate"]:.1f}%（{item["same_dir"]}/{item["n"]}）',
                         "—" if beta is None else f"{beta:+.2f}"])
        parts.append(kit.sub("隔夜传导（美股上一交易日 → 亚洲下一交易日）"))
        parts.append(kit.table(["传导方向", "同向天数占比", "β（美股 1% → 本地 %）"],
                               rows, aligns=["left", "right", "right"]))

    # ③ 量价流动汇总
    volume = res.get("volume") or {}
    if volume.get("available"):
        buckets = volume.get("buckets") or {}

        def _names(key):
            return "、".join(buckets.get(key) or []) or "无"

        parts.append(kit.sub("量价流动汇总"))
        parts.append(kit.kv([
            ("放量方向", f"真承接：{_names('真承接')} · 派发：{_names('派发')}"),
            ("缩量方向", f"量价背离：{_names('量价背离')} · 缩量整理：{_names('缩量整理')}"),
            ("量能定调", esc(str(volume.get("tone") or ""))),
        ]))

    notes = list(res.get("notes") or [])
    bases = sorted({r.get("ratio_basis") for r in res.get("markets") or []
                    if r.get("status") == "success" and r.get("ratio_basis")})
    if bases:
        notes.append("量比＝当日量能 ÷ 过去 20 日均值（口径：" + "、".join(bases)
                     + "；Yahoo 不提供成交额的市场按成交量算）")
    if notes:
        parts.append(kit.note(" · ".join(notes)))
    return "".join(parts)
