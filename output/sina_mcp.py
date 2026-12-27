#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""新浪财经 MCP 数据源（2026-12-27 按用户要求新增，全面覆盖数据）。

`sina_token`（GitHub secret ``sina_token`` → 环境变量 ``SINA_TOKEN``）的真实
用途——新浪财经 MCP（芝麻开门智研平台，官方文档 github.com/sinafinance/mcpserver；
契约经 k-macao/002 三轮 Actions 出网探针实测，见 002 的 docs/sina_column.md）：

- 端点：``https://mcp.finance.sina.com.cn/mcp-http``（Streamable HTTP）
- 鉴权：header ``X-Auth-Token: <TOKEN>``（**不是** Authorization Bearer）
- 会话：initialize 回 ``mcp-session-id`` 响应头，后续请求必须携带，随后发
  ``notifications/initialized``，再 ``tools/call``（无会话态两次独立 POST 不可行）。
- 响应：JSON 或 SSE（``data:`` 行）双形态，按最后一条 data 解析。

七个工具组（探针逐一实测的参数与字段序，解析口径不猜测、沿用 002 已验证实现）：
  1. cnMarketUpdownDistribution {}           A股全市场涨跌分布（11 桶 var 字符串）
  2. usMarketStatisticsUpdown {}             美股市场涨跌分布（rise/ping/fall 明名桶）
  3. hkStockHotBoard {}                      港股热度榜（带涨跌幅 percent）
  4. globalStockHotBoard {type:"d",num:"10"} 股票热搜榜（天级，热度 pv）
  5. globalStockMajorEvents {market,symbols,pageSize} 重大事项（按日期倒序分组）
  6. cnStockRatingHistory {symbol,page,num}  信披考评（必填 symbol 非 code）
  7. usTradingFundFlow1Day {symbol}          美股个股今日资金（末行汇总口径）
另有日 K 工具 ``globalStockKlineDaily {market:cn|hk, symbol, num, fq_type:qfq}``
→ ``{"code":0,"data":[...]}`` 倒序日 K（day/open/high/low/close/volume/amount
全字符串），供市场数据库作备用源（见 market_db.fetch_sina_mcp_kline）。

hq.sinajs.cn 公开端点实测不校验 token（002 探针：Bearer/X-Token/query 三种带法
均放行同数据），本模块仍提供 Bearer 头注入——留作接口收紧时的鉴权位，不编造用途。

口径纪律（不编造）：A 股分布桶序按 schema「up10」首位 + 对称推断（涨降序/跌升序），
总数自洽校验；美股资金只报可自证的合计口径（amount、净流入 = Σr_in−Σr_out
（= 末行 r0 自证）、transcnt），不标注未证实的小单/大单分档；汇率类涨跌不算。
组级降级：单工具失败该组省略、其余照常；全部失败 → available=False 如实报错。
无 token → 不发请求（available=False, error 含「未配置 SINA_TOKEN」），永不抛异常阻塞日报。
"""
import itertools
import json
import math
import os
import re
import time
from urllib.request import Request, urlopen

BASE = "https://mcp.finance.sina.com.cn/mcp-http"
TOKEN_ENVS = ("SINA_TOKEN", "sina_token")          # 兼容 secret 原名直传
RATING_SYMBOL_ENV = "SINA_RATING_SYMBOL"      # 信披考评标的（默认描述示例 sz000002）
USFLOW_SYMBOL_ENV = "SINA_USFLOW_SYMBOL"      # 美股资金标的（默认 AAPL）
SOURCE = "新浪财经MCP"
TIMEOUT = 20.0
MAX_RETRY = 2
CACHE_TTL = 300.0
TOP_N = 5                                      # 热榜类展示条数
HQ_URL = "https://hq.sinajs.cn/list={codes}"
UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0 Safari/537.36")

# A股分布桶标签（与字段序推断一致，见模块 docstring）
_CN_BUCKET_LABELS = ("≥10%", "7-10%", "5-7%", "2-5%", "0-2%", "平",
                     "0~-2%", "-2~-5%", "-5~-7%", "-7~-10%", "≤-10%")

# 七组单次调用计划（工具名 + 实测参数；rating/us_flow 的 symbol 支持环境变量覆盖）
def _plan():
    rating_symbol = os.environ.get(RATING_SYMBOL_ENV, "").strip() or "sz000002"
    usflow_symbol = os.environ.get(USFLOW_SYMBOL_ENV, "").strip() or "AAPL"
    return [
        ("cn_breadth", "cnMarketUpdownDistribution", {}, _group_cn_breadth),
        ("us_breadth", "usMarketStatisticsUpdown", {}, _group_us_breadth),
        ("hk_hot", "hkStockHotBoard", {}, lambda t: _group_hot(t, key_pct=True)),
        ("cn_hot", "globalStockHotBoard", {"type": "d", "num": "10"},
         lambda t: _group_hot(t, key_pct=False)),
        ("events", "globalStockMajorEvents",
         {"market": "0", "symbols": "", "pageSize": "10"}, _group_events),
        ("rating", "cnStockRatingHistory",
         {"symbol": rating_symbol, "page": "1", "num": "10"}, _group_rating),
        ("us_flow", "usTradingFundFlow1Day",
         {"symbol": usflow_symbol}, _group_us_flow),
    ]


# ---------------------------------------------------------------- 网络出口（可注入）
def _http_post_json(url: str, headers: dict, data: dict,
                    timeout: float = TIMEOUT):
    """POST JSON → (status, response_headers_dict, body_text)。"""
    req = Request(url, data=json.dumps(data).encode("utf-8"),
                  headers=headers, method="POST")
    with urlopen(req, timeout=timeout) as resp:  # noqa: S310 固定官方端点
        return resp.status, dict(resp.headers), resp.read().decode(
            "utf-8", "replace")


POST_JSON = _http_post_json          # 测试注入点


def token_from_env(environ=None) -> str:
    """新浪 token：优先 SINA_TOKEN，其次 secret 原名 sina_token；缺失返回空串。"""
    env = os.environ if environ is None else environ
    for name in TOKEN_ENVS:
        value = (env.get(name) or "").strip()
        if value:
            return value
    return ""


def has_token(environ=None) -> bool:
    return bool(token_from_env(environ))


def hq_headers(environ=None) -> dict:
    """hq.sinajs.cn 请求头：Referer 必需（缺失 403）；有 token 时附 Bearer 鉴权位
    （公开端点实测不校验，仅接口收紧时生效）。GBK 解码由调用方负责（见 market_db）。"""
    headers = {"Referer": "https://finance.sina.com.cn/", "User-Agent": UA}
    token = token_from_env(environ)
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _sse_payload(text: str):
    """SSE → 最后一条 data: JSON；否则直接 JSON。"""
    last = None
    for line in (text or "").splitlines():
        if line.startswith("data:"):
            last = line[5:].strip()
    if last is not None:
        try:
            return json.loads(last)
        except ValueError:
            return None
    try:
        return json.loads(text or "")
    except ValueError:
        return None


# ---------------------------------------------------------------- MCP 会话
class McpError(RuntimeError):
    pass


_RPC_IDS = itertools.count(2)


def _rpc(payload: dict, session, token: str,
         with_session: bool = True):
    """一次 JSON-RPC POST → (obj, new_session)；业务/协议错抛 McpError。"""
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "X-Auth-Token": token,
        "User-Agent": UA,
    }
    if session and with_session:
        headers["Mcp-Session-Id"] = session
    last_error = "unknown"
    for attempt in range(MAX_RETRY):
        try:
            status, rh, body = POST_JSON(BASE, headers, payload, TIMEOUT)
        except Exception as exc:  # noqa: BLE001 网络错重试一轮后如实失败
            last_error = f"network: {exc}"
            if attempt < MAX_RETRY - 1:
                time.sleep(0.5)
            continue
        new_session = rh.get("mcp-session-id") or rh.get("Mcp-Session-Id") \
            or session
        if status not in (200, 202):
            detail = body[:160].replace(token, "[redacted]") if token else body[:160]
            raise McpError(f"http {status}: {detail}")
        obj = _sse_payload(body)
        if obj is None:
            # notifications 常回空体 / 202
            return None, new_session
        if obj.get("error"):
            err = obj["error"] if isinstance(obj["error"], dict) else {}
            raise McpError(str(err.get("message") or obj["error"]))
        return obj, new_session
    raise McpError(last_error)


def open_session(token: str = ""):
    """initialize → (session, token)；无 token / 协议错抛 McpError。"""
    token = (token or token_from_env()).strip()
    if not token:
        raise McpError("no token")
    init = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2024-11-05", "capabilities": {},
                       "clientInfo": {"name": "octopus-daily", "version": "1.0"}}}
    _, session = _rpc(init, None, token, with_session=False)
    if not session:
        raise McpError("no session id from initialize")
    _rpc({"jsonrpc": "2.0", "method": "notifications/initialized"},
         session, token)                              # 空体 → obj None
    return session, token


def tool_call(name: str, args: dict, session: str, token: str) -> str:
    """tools/call → 工具文本载荷（内层 JSON 或 var 字符串正文）。"""
    payload = {"jsonrpc": "2.0", "id": next(_RPC_IDS),
               "method": "tools/call",
               "params": {"name": name, "arguments": args}}
    obj, _ = _rpc(payload, session, token)
    if not isinstance(obj, dict):
        raise McpError("empty response")
    result = obj.get("result") or {}
    if result.get("isError"):
        blocks = result.get("content") or []
        text = next((b.get("text") for b in blocks
                     if isinstance(b, dict)), None)
        raise McpError(f"tool isError: {str(text)[:160]}")
    blocks = result.get("content") or []
    text = next((b.get("text") for b in blocks
                 if isinstance(b, dict) and b.get("type") == "text"), None)
    if not text:
        raise McpError("empty content")
    return text


def _inner(text: str) -> dict:
    """工具文本 → 内层 JSON；解析失败（var 字符串类）原样包 dict。"""
    try:
        obj = json.loads(text)
    except ValueError:
        return {"_raw": text}
    return obj if isinstance(obj, dict) else {"_raw": text}


def _data_of(obj: dict):
    """内层 JSON → data 载荷（兼容 result.data / data 两层）。"""
    holder = obj.get("result") if isinstance(obj.get("result"), dict) else obj
    data = holder.get("data") if isinstance(holder, dict) else None
    status = holder.get("status") if isinstance(holder, dict) else None
    if isinstance(status, dict) and status.get("code") not in (None, 0):
        raise McpError(f"status {status.get('code')}: "
                       f"{str(status.get('msg'))[:120]}")
    if data is None and "_raw" in obj:
        return obj["_raw"]
    if isinstance(data, (list, dict)) and not data:
        raise McpError("empty data")
    return data


# ---------------------------------------------------------------- 组解析
def _num(value):
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
        return number if math.isfinite(number) else None
    except (TypeError, ValueError):
        return None


def _group_cn_breadth(text: str) -> dict:
    """A股涨跌分布：``var hq_str_zdp_updown="id,date,11桶,time"``。"""
    m = re.search(r'zdp_updown="([^"]+)"', text or "")
    if not m:
        raise McpError("zdp_updown not found")
    fields = [f.strip() for f in m.group(1).split(",")]
    if len(fields) < 14:
        raise McpError(f"bad zdp_updown fields: {len(fields)}")
    buckets = []
    for label, raw in zip(_CN_BUCKET_LABELS, fields[2:13]):
        value = _num(raw)
        if value is None:
            raise McpError(f"bad bucket value: {raw}")
        buckets.append({"label": label, "n": int(value)})
    up = sum(b["n"] for b in buckets[:5])
    flat = buckets[5]["n"]
    down = sum(b["n"] for b in buckets[6:])
    return {"date": fields[1], "time": fields[-1], "up": up, "flat": flat,
            "down": down, "total": up + flat + down,
            "up_extreme": buckets[0]["n"], "down_extreme": buckets[-1]["n"],
            "buckets": buckets}


def _group_us_breadth(text: str) -> dict:
    """美股涨跌分布：rise/ping/fall + 明名桶。"""
    data = _data_of(_inner(text))
    if not isinstance(data, dict):
        raise McpError("bad us breadth payload")
    rise, ping, fall = (_num(data.get("rise")), _num(data.get("ping")),
                        _num(data.get("fall")))
    if None in (rise, ping, fall):
        raise McpError("us breadth missing rise/ping/fall")
    return {"rise": int(rise), "ping": int(ping), "fall": int(fall),
            "up_extreme": int(_num(data.get("up_10")) or 0),
            "down_extreme": int(_num(data.get("down_10")) or 0),
            "time": str(data.get("time") or "")}


def _group_hot(text: str, key_pct: bool) -> list:
    """热榜类：result.data 列表 → top N。key_pct=True 带涨跌幅（港股），否则热度 pv。"""
    data = _data_of(_inner(text))
    if not isinstance(data, list):
        raise McpError("hot board payload not list")
    rows = []
    for item in data[:TOP_N]:
        if not isinstance(item, dict):
            continue
        row = {"name": str(item.get("name") or "").strip(),
               "symbol": str(item.get("symbol") or "").strip()}
        if not row["name"]:
            continue
        if key_pct:
            pct = _num(item.get("percent"))
            row["pct"] = round(pct, 2) if pct is not None else None
        else:
            pv = _num(item.get("pv"))
            row["pv"] = int(pv) if pv is not None else None
            news = item.get("news")
            if isinstance(news, dict):
                row["title"] = str(news.get("title") or "").strip()
        rows.append(row)
    if not rows:
        raise McpError("hot board empty rows")
    return rows


def _group_events(text: str) -> dict:
    """重大事项：按日期分组 → 取最新日期组 top 3（name+title）。"""
    data = _data_of(_inner(text))
    if not isinstance(data, list) or not data:
        raise McpError("events payload not list")
    latest = data[0]
    if not isinstance(latest, dict):
        raise McpError("bad events group")
    items = []
    for item in (latest.get("value") or [])[:3]:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        title = str(item.get("title") or "").strip()
        if name:
            items.append({"name": name, "title": title,
                          "symbol": str(item.get("symbol") or "").strip()})
    if not items:
        raise McpError("events empty items")
    return {"date": str(latest.get("date") or ""), "items": items}


def _group_rating(text: str) -> dict:
    """信披考评：按年倒序 top 3（year/level/descrip）。"""
    obj = _inner(text)
    data = obj.get("data") if isinstance(obj.get("data"), list) else None
    status = obj.get("status")
    if isinstance(status, dict) and status.get("code") not in (None, 0):
        raise McpError(f"rating status {status.get('code')}: "
                       f"{str(status.get('msg'))[:120]}")
    if not isinstance(data, list) or not data:
        raise McpError("rating empty")
    years = []
    for item in data[:3]:
        if not isinstance(item, dict):
            continue
        years.append({"year": str(item.get("year_span") or "").strip(),
                      "level": str(item.get("level") or "").strip(),
                      "descrip": str(item.get("level_descrip") or "").strip()})
    if not years:
        raise McpError("rating no years")
    return {"years": years}


def _group_us_flow(text: str) -> dict:
    """美股个股今日资金：末行汇总（成交额 / 净流入 / 笔数）。

    净流入 = Σ(r*__in) − Σ(r*__out)（自证口径；= 末行 r0，探针样本一致）。
    """
    data = _data_of(_inner(text))
    if not isinstance(data, list) or not data:
        raise McpError("us flow payload not list")
    last = data[-1]
    if not isinstance(last, dict):
        raise McpError("bad us flow row")
    ins = [_num(last.get(f"r{i}_in")) for i in range(4)]
    outs = [_num(last.get(f"r{i}_out")) for i in range(4)]
    if any(v is None for v in ins + outs):
        raise McpError("us flow missing r*_in/out on summary row")
    net = sum(ins) - sum(outs)
    amount = _num(last.get("amount"))
    if amount is None:
        raise McpError("us flow missing amount")
    transcnt = _num(last.get("transcnt"))
    return {"date": str(last.get("date") or ""), "amount": amount,
            "net": net, "transcnt": int(transcnt) if transcnt else None}


# ---------------------------------------------------------------- 日K
KLINE_TOOL = "globalStockKlineDaily"


def parse_kline(text: str) -> list:
    """日K工具载荷 → 按日期升序的 bars（day/open/high/low/close/volume/amount）。

    工具回倒序、全字符串；数值非法或日期非法整条丢弃，不补零；无可用条抛 McpError。
    """
    obj = _inner(text)
    if obj.get("code") not in (None, 0):
        raise McpError(f"kline code {obj.get('code')}")
    data = obj.get("data")
    if not isinstance(data, list) or not data:
        raise McpError("kline empty")
    bars = []
    for item in data:
        if not isinstance(item, dict):
            continue
        day = str(item.get("day") or "").strip()
        close = _num(item.get("close"))
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day) or close is None or close <= 0:
            continue
        volume = _num(item.get("volume"))
        bars.append({
            "day": day,
            "open": _num(item.get("open")), "high": _num(item.get("high")),
            "low": _num(item.get("low")), "close": close,
            "volume": volume if volume is not None and volume >= 0 else None,
            "amount": _num(item.get("amount")),
        })
    if not bars:
        raise McpError("kline no usable bars")
    unique = {}
    for bar in bars:
        unique[bar["day"]] = bar
    return [unique[d] for d in sorted(unique)]


def fetch_kline_bars(market: str, symbol: str, num: int = 140,
                     session=None, token: str = "") -> list:
    """单标的日K（前复权 qfq）：复用已开会话或自开一个会话；失败抛 McpError。"""
    own_session = session is None
    if own_session:
        session, token = open_session(token)
    text = tool_call(KLINE_TOOL,
                     {"market": market, "symbol": symbol,
                      "num": str(num), "fq_type": "qfq"},
                     session, token)
    return parse_kline(text)


# ---------------------------------------------------------------- 总览（组级降级 + 缓存，永不抛）
_GROUP_CACHE: dict = {}


def clear_cache() -> None:
    _GROUP_CACHE.clear()


def overview(force: bool = False) -> dict:
    """拉七组「市场透视」→ ``{available, source, token_configured, groups, errors, pulled_at}``。

    - 无 token → 直接 available=False（不发请求）；
    - 单组失败进 errors、该组省略，其余照常；全部失败 → available=False；
    - 组级缓存 300s（force=True 绕过）；本函数永不抛异常。
    """
    report = {"available": False, "source": SOURCE, "token_configured": False,
              "groups": {}, "errors": {}, "error": "", "pulled_at": ""}
    if not has_token():
        report["error"] = "未配置 SINA_TOKEN（新浪 MCP 未接入）"
        return report
    report["token_configured"] = True
    try:
        session, token = open_session()
    except Exception as exc:  # noqa: BLE001 会话失败整组降级
        report["error"] = f"MCP 会话失败：{exc}"
        return report
    now = time.time()
    for key, tool, args, parse in _plan():
        cached = _GROUP_CACHE.get(key)
        if not force and cached and now - cached[0] < CACHE_TTL:
            report["groups"][key] = cached[1]
            continue
        try:
            text = tool_call(tool, args, session, token)
            parsed = parse(text)
            if key in ("rating", "us_flow") and isinstance(parsed, dict):
                parsed["symbol"] = args.get("symbol") or ""
            _GROUP_CACHE[key] = (now, parsed)
            report["groups"][key] = parsed
        except Exception as exc:  # noqa: BLE001 组级降级
            report["errors"][key] = str(exc)
    if report["groups"]:
        report["available"] = True
        report["pulled_at"] = time.strftime("%H:%M")
    else:
        report["error"] = "；".join(f"{k}: {v}" for k, v in report["errors"].items()) \
            or "no groups"
    return report
