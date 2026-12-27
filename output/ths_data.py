#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""同花顺金融数据扩展端点（2026-12-27 按用户要求「全面覆盖数据」新增）。

在五地股市联动已用同花顺 hithink（A股快照/日K，见 market_linkage.py）基础上，
接同一套官方 REST 契约（Hithink-Tech-Org/Financial-API，``https://fuyao.aicubes.cn``，
信封 ``code==0``、限流 4001/5xxx 退避重试，客户端复用 market_linkage.ThsClient）
的公开端点组，覆盖面与栏目落点（按用户「全面覆盖」要求，口径沿用 002 的
docs/hithink_coverage.md 审查结论，本仓落点见 pipeline 模块说明第 48 条）：

- ``hot_stocks()``     热股榜        → 【舆情】媒体热点尾注
- ``topic_topics()``   专题热榜      → 【舆情】媒体热点尾注（列表键是 data.items 复数）
- ``limit_stats()``    涨停/跌停/炸板三池 → 【事实】行情复盘尾注（计数取 pagination.total）
- ``valuations()``     估值快照      → 【事实】行情复盘尾注（30 只大盘篮子 PE/PB 中位，
                      只报中位与区间，不作高低估结论——接口本身也不给）
- ``anomaly_counts()`` 异动四类      → 【事实】行情复盘尾注（只取非涨跌停标签，与涨停池去重）
- ``dragon_tiger()``   龙虎榜        → 【策略】板块轮动尾注（净买入 Top3，省略 date =
                      最近交易日的完整盘后榜，与盘后推送时点匹配）

端内专用端点（资金流/筹码/高频等 9 个，API Key 无调用权限）按契约禁区不接。
鉴权：key 按 market_linkage.API_KEY_ENV_VARS 链读取（HITHINK_FINANCE_API_KEY →
THS_TOKEN → THS_API_KEY → THS_KEY → ths_token → API_KEY），无 key → 每组
``{ok: False, error: \"no key\"}`` 如实降级，永不抛异常阻塞日报。
"""
import os

from market_linkage import ThsClient, ThsError, _num, api_key_from_env

SOURCE = "同花顺金融数据"

# 估值篮子：30 只大盘蓝筹（选样口径与 002 的 A+H 看板 A 侧同批；≤100 只/次契约内）
VALUATION_CODES = (
    "601398.SH", "601988.SH", "601939.SH", "601288.SH", "601328.SH",
    "600036.SH", "601318.SH", "601628.SH", "601601.SH", "600028.SH",
    "601857.SH", "601088.SH", "601600.SH", "600019.SH", "600029.SH",
    "601111.SH", "601390.SH", "601186.SH", "600941.SH", "601728.SH",
    "600050.SH", "600030.SH", "601888.SH", "600585.SH", "002594.SZ",
    "000338.SZ", "601899.SH", "000002.SZ", "601607.SH", "600011.SH",
)
# 异动标签：只取四类非涨跌停异动（涨停/跌停已由涨停池与东财广度覆盖 → 去重）
ANOMALY_TAGS = "SHARP_RISE,SHARP_FALL,RAPID_RALLY,RAPID_DECLINE"


def has_key(environ=None) -> bool:
    """是否配置了同花顺 key（任一别名环境变量非空）。"""
    return bool(api_key_from_env(environ))


def _client(fetch=None):
    return ThsClient(api_key=api_key_from_env(), fetch=fetch)


def _call(client, path, params=None):
    """{ok, data, error, code}——业务/网络错一律收敛为 ok=False（永不抛）。"""
    try:
        return {"ok": True, "data": client.get(path, params), "error": "", "code": 0}
    except ThsError as exc:
        return {"ok": False, "data": {}, "error": str(exc), "code": exc.code}
    except Exception as exc:  # noqa: BLE001 兜底：扩展数据源永不拖垮日报
        return {"ok": False, "data": {}, "error": f"{type(exc).__name__}: {exc}",
                "code": None}


def _items(data) -> list:
    """data.item[] → 列表（缺 item / 非列表 → []，不补零）。"""
    value = (data or {}).get("item")
    return value if isinstance(value, list) else []


def _clamp(value, low, high, default) -> int:
    """整数参数夹取到 [low, high]；非法值用 default（防 1002/1003 参数错）。"""
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, number))


def _norm_code(code) -> str:
    text = str(code or "").strip().upper()
    return text


# ---------------------------------------------------------------- 热股榜 / 专题热榜
def hot_stocks(client=None, period: str = "day", limit: int = 10) -> dict:
    """同花顺热股榜：``{ok, source, items, error}``。

    ``GET /api/a-share/special-data/hot-stock-list``；``period`` 只认
    ``day``（24 小时级）/ ``hour``（小时级），其余归一为 ``day``；``limit`` 夹取 1..100。
    items 字段：thscode / ticker / name / rank / heat（上游原始字符串）/ rank_trend。
    """
    client = client or _client()
    period = period if period in ("day", "hour") else "day"
    limit = _clamp(limit, 1, 100, 30)
    result = _call(client, "/api/a-share/special-data/hot-stock-list",
                   {"period": period, "limit": limit})
    if not result["ok"]:
        return {"ok": False, "source": SOURCE, "items": [],
                "error": result["error"], "code": result.get("code")}
    items = []
    for row in _items(result.get("data") or {}):
        if not isinstance(row, dict):
            continue
        name = str(row.get("name") or "").strip()
        if not name:
            continue
        items.append({
            "thscode": str(row.get("thscode") or ""),
            "ticker": str(row.get("ticker") or ""),
            "name": name,
            "rank": row.get("rank"),
            "heat": str(row.get("heat") or ""),
            "rank_change": row.get("rank_change"),
            "rank_trend": str(row.get("rank_trend") or "unknown"),
        })
    return {"ok": True, "source": SOURCE, "items": items, "error": ""}


def topic_topics(client=None, limit: int = 10) -> dict:
    """热门深度专题：``{ok, source, items, error}``。

    ``GET /api/news/topic/hot-list``；``limit`` 夹取 1..10（契约上限）。
    items 字段：id / title / url / important_flag / propagation_chain（可 None）。
    契约注意：该端点列表键是 ``data.items``（复数），其余端点为 ``data.item``。
    """
    client = client or _client()
    limit = _clamp(limit, 1, 10, 10)
    result = _call(client, "/api/news/topic/hot-list", {"limit": limit})
    if not result["ok"]:
        return {"ok": False, "source": SOURCE, "items": [],
                "error": result["error"], "code": result.get("code")}
    items = []
    data = result.get("data") or {}
    rows = data.get("items") if isinstance(data.get("items"), list) else _items(data)
    for row in rows:
        if not isinstance(row, dict):
            continue
        title = str(row.get("title") or "").strip()
        if not title:
            continue
        items.append({
            "id": str(row.get("id") or ""),
            "title": title,
            "url": str(row.get("url") or ""),
            "important_flag": row.get("important_flag"),
            "pinned_flag": row.get("pinned_flag"),
            "pin_label": str(row.get("pin_label") or ""),
            "propagation_chain": row.get("propagation_chain"),
            "source_created_at": str(row.get("source_created_at") or ""),
        })
    return {"ok": True, "source": SOURCE, "items": items, "error": ""}


# ---------------------------------------------------------------- 涨停池三连
def limit_stats(client=None) -> dict:
    """涨停池三连：``{ok, source, up, down, broken, max_streak, reasons, partial, error}``。

    - 计数（up/down/broken）取各池 ``pagination.total``（服务端总数，精确）；
    - 涨停池按 ``continue_day_cnt`` 倒序取首页 ≤200 条，用于最高连板与涨停原因归因
      （``limit_up_reason`` 为 null 的不计）；总数大于首页条数时 ``partial=True``，
      归因与连板基于首页样本，如实标注；
    - 任一子请求失败 → ``ok: False``（上层降级，不补零）。
    """
    client = client or _client()
    up_result = _call(client, "/api/a-share/special-data/limit-up-pool",
                      {"page": 1, "size": 200,
                       "sort_field": "continue_day_cnt", "sort_dir": "desc"})
    if not up_result["ok"]:
        return {"ok": False, "source": SOURCE, "error": up_result["error"],
                "code": up_result.get("code")}
    down_result = _call(client, "/api/a-share/special-data/limit-down-pool",
                        {"page": 1, "size": 1})
    if not down_result["ok"]:
        return {"ok": False, "source": SOURCE, "error": down_result["error"],
                "code": down_result.get("code")}
    break_result = _call(client, "/api/a-share/special-data/limit-break-pool",
                         {"page": 1, "size": 1})
    if not break_result["ok"]:
        return {"ok": False, "source": SOURCE, "error": break_result["error"],
                "code": break_result.get("code")}

    def _total(payload) -> int | None:
        pagination = (payload or {}).get("pagination") or {}
        total = _num(pagination.get("total"))
        return int(total) if total is not None else None

    up_data = up_result.get("data") or {}
    up_total = _total(up_data)
    up_items = [row for row in _items(up_data) if isinstance(row, dict)]

    max_streak = 0
    reason_counts: dict = {}
    for row in up_items:
        streak = _num(row.get("continue_day_cnt"))
        if streak is not None and streak > max_streak:
            max_streak = int(streak)
        reason = str(row.get("limit_up_reason") or "").strip()
        if reason:
            reason_counts[reason] = reason_counts.get(reason, 0) + 1
    reasons = [{"reason": reason, "count": count}
               for reason, count in sorted(
                   reason_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:4]]

    return {
        "ok": True, "source": SOURCE, "error": "",
        "up": up_total, "down": _total(down_result.get("data") or {}),
        "broken": _total(break_result.get("data") or {}),
        "max_streak": max_streak, "reasons": reasons,
        "partial": bool(up_total is not None and up_total > len(up_items)),
    }


# ---------------------------------------------------------------- 估值 / 异动 / 龙虎榜
def valuations(client=None, thscodes=None) -> dict:
    """估值快照：``{ok, source, items, error}``。

    ``GET /api/a-share/valuations/snapshot``；契约上限 100 只/次（篮子 30 → 1 次）。
    items = ``[{thscode, name, pe_ttm, pe_mrq, pb_mrq, ps_ttm, pcf_ttm}]``，
    数值缺失保持 None（不补零）；接口只透传指标，不给高低估结论。
    """
    client = client or _client()
    source_codes = VALUATION_CODES if thscodes is None else thscodes
    codes = [_norm_code(c) for c in source_codes if _norm_code(c)]
    if not codes:
        return {"ok": False, "source": SOURCE, "items": [], "error": "no codes"}
    if len(codes) > 100:                      # 契约硬上限，超出即参数错（1003）
        return {"ok": False, "source": SOURCE, "items": [], "error": "over 100 codes"}
    result = _call(client, "/api/a-share/valuations/snapshot",
                   {"thscodes": ",".join(codes)})
    if not result["ok"]:
        return {"ok": False, "source": SOURCE, "items": [],
                "error": result["error"], "code": result.get("code")}
    items = []
    for row in _items(result.get("data") or {}):
        if not isinstance(row, dict):
            continue
        code = _norm_code(row.get("thscode"))
        if not code:
            continue
        items.append({
            "thscode": code, "name": str(row.get("name") or ""),
            "pe_ttm": _num(row.get("pe_ttm")), "pe_mrq": _num(row.get("pe_mrq")),
            "pb_mrq": _num(row.get("pb_mrq")), "ps_ttm": _num(row.get("ps_ttm")),
            "pcf_ttm": _num(row.get("pcf_ttm")),
        })
    if not items:
        return {"ok": False, "source": SOURCE, "items": [], "error": "empty snapshot"}
    return {"ok": True, "source": SOURCE, "items": items, "error": ""}


def _median(values):
    """中位数（纯算术；空 → None，不补零）。"""
    vals = sorted(v for v in values if v is not None)
    if not vals:
        return None
    mid = len(vals) // 2
    if len(vals) % 2:
        return vals[mid]
    return (vals[mid - 1] + vals[mid]) / 2.0


def valuation_summary(items) -> dict:
    """估值篮子汇总：PE-TTM / PB-MRQ 的样本数、中位与区间（不作高低估结论）。"""
    items = [it for it in (items or []) if isinstance(it, dict)]
    out = {"n": len(items)}
    for key, label in (("pe_ttm", "pe"), ("pb_mrq", "pb")):
        vals = [it.get(key) for it in items if it.get(key) is not None]
        out[f"{label}_n"] = len(vals)
        out[f"{label}_median"] = _median(vals)
        out[f"{label}_min"] = min(vals) if vals else None
        out[f"{label}_max"] = max(vals) if vals else None
    return out


def anomaly_counts(client=None, tag_codes: str = ANOMALY_TAGS) -> dict:
    """个股异动解读计数：``{ok, source, counts, total, error}``。

    ``GET /api/a-share/special-data/anomaly-analysis-list?tag_codes=...``（当日全量，
    不分页）；``counts`` = ``{服务端 tag_name: 条数}``，``total`` = 当日命中总条数。
    业务错 3002（当日数据暂缺）如实返回 ok=False。默认只取非涨跌停四类（去重口径）。
    """
    client = client or _client()
    tags = str(tag_codes or "").strip()
    if not tags:
        return {"ok": False, "source": SOURCE, "counts": {}, "total": 0,
                "error": "no tags"}
    result = _call(client, "/api/a-share/special-data/anomaly-analysis-list",
                   {"tag_codes": tags})
    if not result["ok"]:
        return {"ok": False, "source": SOURCE, "counts": {}, "total": 0,
                "error": result["error"], "code": result.get("code")}
    counts: dict = {}
    total = 0
    for row in _items(result.get("data") or {}):
        if not isinstance(row, dict):
            continue
        name = str(row.get("tag_name") or "").strip() or "未标注"
        counts[name] = counts.get(name, 0) + 1
        total += 1
    return {"ok": True, "source": SOURCE, "counts": counts, "total": total,
            "error": ""}


def dragon_tiger(client=None, board_type: str = "all") -> dict:
    """龙虎榜榜单：``{ok, source, trade_date, stock_count, top, error}``。

    ``GET /api/a-share/special-data/dragon-tiger-list?board_type=...``；省略 ``date``
    = 最近一个交易日的完整盘后榜。``top`` = 按 ``net_value``（净买入，元）降序前 5，
    字段 ``{name, net_yi, change_pct, reason, range_days}``（net_yi 亿元，纯算术换算）。
    """
    client = client or _client()
    board = str(board_type or "all").strip()
    if board not in ("all", "org", "hot_money"):
        board = "all"
    result = _call(client, "/api/a-share/special-data/dragon-tiger-list",
                   {"board_type": board})
    if not result["ok"]:
        return {"ok": False, "source": SOURCE, "trade_date": "", "stock_count": 0,
                "top": [], "error": result["error"], "code": result.get("code")}
    data = result.get("data") or {}
    rows = [r for r in _items(data) if isinstance(r, dict)]
    # stock_items / hot_money_items：普通榜与游资榜字段容器不同（契约：互斥填充）
    if not rows and isinstance(data.get("stock_items"), list):
        rows = [r for r in data["stock_items"] if isinstance(r, dict)]
    ranked = sorted(rows, key=lambda r: -(_num(r.get("net_value")) or 0.0))
    top = []
    for row in ranked[:5]:
        net = _num(row.get("net_value"))
        top.append({
            "name": str(row.get("name") or ""),
            "net_yi": round((net or 0.0) / 1e8, 1),
            "change_pct": round((_num(row.get("change")) or 0.0) * 100, 2),
            "reason": str(row.get("limit_reason") or ""),
            "range_days": int(_num(row.get("range_days")) or 1),
        })
    return {"ok": True, "source": SOURCE,
            "trade_date": str(data.get("trade_date") or ""),
            "stock_count": int(_num(data.get("stock_count")) or len(rows)),
            "top": top, "error": ""}


# ---------------------------------------------------------------- 聚合（整轮采集共用一个客户端）
GROUP_FUNCS = ("limit_stats", "hot_stocks", "topic_topics",
               "valuations", "anomaly_counts", "dragon_tiger")


def fetch_all(client=None, fetch=None) -> dict:
    """六组端点一次拉齐 → ``{available, source, key_configured, groups, errors}``。

    组级降级（单组失败不影响其余组）；无 key 时直接整线降级、不发任何请求
    （调用方显式注入 client 对象视为测试替身，不在此列）。永不抛异常。
    """
    key_ok = has_key()
    if client is None and not key_ok:
        return {"available": False, "source": SOURCE, "key_configured": False,
                "groups": {},
                "errors": {name: "未配置 THS_TOKEN / HITHINK_FINANCE_API_KEY"
                                 "（同花顺金融数据未接入）"
                           for name in GROUP_FUNCS}}
    client = client or _client(fetch=fetch)
    groups, errors = {}, {}
    for name in GROUP_FUNCS:
        try:
            res = globals()[name](client)
        except Exception as exc:  # noqa: BLE001 函数内已收敛，这里仅兜底
            res = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        if res.get("ok"):
            if name == "valuations":
                res["summary"] = valuation_summary(res.get("items") or [])
            groups[name] = res
        else:
            errors[name] = res.get("error") or "failed"
    return {"available": bool(groups), "source": SOURCE,
            "key_configured": key_ok, "groups": groups, "errors": errors}
