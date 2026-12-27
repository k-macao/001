#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
🧪 前置数据质量检查（正确性 + 完整性）· 全部数据源

2026-12-27 按用户要求新增（「前置增加功能，全部数据，检查数据正确性和
完整性。API 先，再抓取，多个免费兜底」）：

- 位置：采集完成之后、渲染/推送之前（pipeline.collect_all_data 尾部调用，
  结果存 data["_data_quality"]，总结「数据覆盖」旁出一行「数据检查」）；
  只报告、不阻塞推送（沿用本仓「组级降级永不阻塞」口径），质检本身异常
  也只打印不拖垮日报。OCTOPUS_DATA_QUALITY=0 可整段关闭。
- 完整性：核心数据源必须在 data 里且 status=success、关键载荷
  （quotes / indices / headlines / items / result…）非空；可选源缺失或
  unavailable 记警告，核心源缺键/空载荷记错误。
- 正确性：数值合理性——价格 > 0、涨跌幅有限且 |涨跌幅| ≤ 60%、成交额/家数
  非负、NaN/Inf/不可解析数值一律标错；日期可解析且不来自未来
  （复用 freshness_checker 的阈值口径判滞后，记警告）；链接 scheme
  只允许 http/https（javascript: 等注入一律标错）。
- 取数顺序（backup_sources 注册表）：结构化源优先——API 与 RSS/Atom
  Feed 在前、页面抓取（scrape）垫底，每条线 1 主源 + 2 个免费备用源；
  分类与顺序由 backup_sources.candidate_kinds() 标注、测试守护。

纯离线、确定性：只读本次采集结果，不发网络、不补零、不用旧值顶替。
"""

import math
from datetime import datetime

try:  # pipeline 已把 output/ 加进 sys.path；独立导入（单测）时同样可用
    import freshness_checker as _freshness
except Exception:  # pragma: no cover - freshness_checker 缺席时降级为日期自检
    _freshness = None

# 核心数据源（data 字典键名）：缺键记错误，status 非 success 记警告。
# 与 pipeline.collect_all_data 的基础八源一致；可选线（财经日历/社区平台/
# 新浪MCP/同花顺/板块轮动/MACD/策略量化等）缺席只在实际进入 data 时检查。
CORE_SOURCES = (
    "实时行情", "A股大盘全景", "国家政策", "港股名家频道",
    "全球头条", "东财快讯", "热门榜单", "港股量化",
)

# 单源问题清单上限：同类问题截断并在末尾如实披露条数，不静默丢弃。
MAX_ISSUES_PER_SOURCE = 8

# |涨跌幅| 合理上限（%）：指数/个股单日涨跌远不及此，超过必为脏数据
_MAX_ABS_CHG_PCT = 60.0

# 载荷类结果源（status=success 时 result 应为非空 dict；
# result.available=False 视为降级警告而非错误）
_RESULT_SOURCES = {
    "港股量化", "五地股市联动", "新浪财经MCP", "同花顺金融数据",
    "板块轮动量化策略", "MACD量化策略", "每周走势预测",
    "低频小因子量化策略", "申万一级行业轮动策略", "策略量化",
    "AI 七日港股走势分析概率", "UZI多流派趋势分析",
}

# 标题池类源：headlines 载荷
_HEADLINE_SOURCES = {"全球头条", "东财快讯", "国家政策", "美联储趋势", "地缘政治趋势"}

# 源头池类源：sources[].items 载荷（港股 36 源 / 内地 18 家）
_POOL_SOURCES = {"港股新闻源头", "内地财经媒体源头"}

# 社区样本类源：items 载荷
_ITEM_SOURCES = {"Reddit", "StockTwits", "TradingView", "Bogleheads"}


def _num(value):
    """解析有限数值；bool/None/不可解析/NaN/Inf 返回 None。"""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, str):
        value = value.replace("%", "").replace(",", "").strip()
        if not value:
            return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _parse_date(text):
    """YYYY-MM-DD[...] / YYYYMMDD → date；不可解析返回 None。"""
    if not text:
        return None
    s = str(text).strip()
    for fmt in ("%Y-%m-%d", "%Y/%m/%d"):
        try:
            return datetime.strptime(s[:10], fmt).date()
        except (ValueError, TypeError):
            pass
    if len(s) >= 8 and s[:8].isdigit():
        try:
            return datetime.strptime(s[:8], "%Y%m%d").date()
        except (ValueError, TypeError):
            return None
    return None


class _Issues:
    """单源问题收集：分级（error/warn）、分类、封顶并披露截断条数。"""

    def __init__(self, cap=MAX_ISSUES_PER_SOURCE):
        self.items = []
        self.cap = cap
        self.dropped = 0

    def add(self, level, kind, detail):
        if len(self.items) >= self.cap:
            self.dropped += 1
            return
        self.items.append({"level": level, "kind": kind, "detail": str(detail)[:160]})

    def error(self, kind, detail):
        self.add("error", kind, detail)

    def warn(self, kind, detail):
        self.add("warn", kind, detail)

    def finish(self, issues):
        out = list(issues)
        if self.dropped:
            out.append({"level": "warn", "kind": "truncated",
                        "detail": f"另有 {self.dropped} 项同类问题超出单源上限未逐条列出"})
        return out


def _check_url(url, iss, where, level="error"):
    """链接只允许 http/https（与正文 _public_url 同口径的底线）。"""
    if url is None or url == "":
        return  # 无链接字段不算链接错误（完整性另行判）
    u = str(url).strip().lower()
    if not (u.startswith("http://") or u.startswith("https://")):
        iss.add(level, "url", f"{where} 链接 scheme 异常：{str(url)[:60]}")


def _check_title_url(item, iss, where):
    title = item.get("title") if isinstance(item, dict) else None
    if not (isinstance(title, str) and title.strip()):
        iss.error("structure", f"{where} 标题缺失或为空")
    if isinstance(item, dict):
        _check_url(item.get("url"), iss, where)
        for key in ("published_cst", "time", "date"):
            raw = item.get(key)
            if raw and _parse_date(raw) is None:
                iss.warn("date", f"{where} {key} 不可解析：{str(raw)[:30]}")


def _check_pct(value, iss, where, field="涨跌幅"):
    """涨跌幅：可解析、有限、|·| 不超过合理上限。返回 float|None。"""
    if value is None:
        return None
    parsed = _num(value)
    if parsed is None:
        iss.error("value", f"{where} {field} 不可解析/非有限：{str(value)[:40]}")
        return None
    if abs(parsed) > _MAX_ABS_CHG_PCT:
        iss.error("value", f"{where} {field} {parsed:+.2f}% 超出合理范围（±{_MAX_ABS_CHG_PCT:.0f}%）")
    return parsed


def _check_price(value, iss, where):
    if value is None:
        return None
    parsed = _num(value)
    if parsed is None:
        iss.error("value", f"{where} 价格不可解析/非有限：{str(value)[:40]}")
        return None
    if parsed <= 0:
        iss.error("value", f"{where} 价格非正：{parsed:g}")
    return parsed


def _check_nonneg(value, iss, where, field):
    if value is None:
        return None
    parsed = _num(value)
    if parsed is None:
        iss.error("value", f"{where} {field} 不可解析/非有限：{str(value)[:40]}")
        return None
    if parsed < 0:
        iss.error("value", f"{where} {field} 为负：{parsed:g}")
    return parsed


# ----------------------------------------------------------------------
# 各源载荷检查（status=success 时调用）
# ----------------------------------------------------------------------

def _validate_quotes(name, src, iss):
    quotes = src.get("quotes") or {}
    if not isinstance(quotes, dict) or not quotes:
        iss.error("structure", "实时行情 quotes 为空（无任何报价品种）")
        return
    for label, q in quotes.items():
        where = f"报价[{label}]"
        if not isinstance(q, dict):
            iss.error("structure", f"{where} 不是字典")
            continue
        _check_price(q.get("price"), iss, where)
        _check_pct(q.get("change_pct"), iss, where)
        if q.get("as_of") and _parse_date(q.get("as_of")) is None:
            iss.warn("date", f"{where} as_of 不可解析：{str(q.get('as_of'))[:30]}")


def _validate_panorama(name, src, iss):
    indices = src.get("indices") or []
    if not indices:
        iss.error("structure", "A股全景 indices 为空（无宽基指数）")
    for row in indices if isinstance(indices, list) else []:
        if not isinstance(row, dict):
            iss.error("structure", "A股指数行不是字典")
            continue
        where = f"指数[{row.get('name') or row.get('code') or '?'}]"
        _check_price(row.get("price"), iss, where)
        _check_pct(row.get("chg_pct"), iss, where, field="涨跌幅")
        _check_nonneg(row.get("amount"), iss, where, "成交额")
        for key, cn in (("up", "上涨家数"), ("down", "下跌家数"), ("flat", "平盘家数")):
            _check_nonneg(row.get(key), iss, where, cn)
    breadth = src.get("breadth")
    if isinstance(breadth, dict):
        total = 0
        for key, cn in (("up", "上涨家数"), ("down", "下跌家数"), ("flat", "平盘家数")):
            v = _check_nonneg(breadth.get(key), iss, "涨跌家数", cn)
            total += v or 0
        if total <= 0:
            iss.error("structure", "涨跌家数合计为 0（宽度数据为空壳）")
    turnover = src.get("turnover")
    if isinstance(turnover, dict) and turnover.get("total") is not None:
        if (_check_nonneg(turnover.get("total"), iss, "成交额合计", "合计") or 0) <= 0:
            iss.warn("value", "沪深京成交额合计为 0")
    sectors = src.get("sectors") or {}
    if isinstance(sectors, dict):
        for key, cn in (("leading", "领涨板块"), ("lagging", "领跌板块")):
            for row in (sectors.get(key) or []):
                if isinstance(row, dict) and row.get("name"):
                    _check_pct(row.get("chg_pct"), iss, f"{cn}[{row['name']}]")
                    _check_nonneg(row.get("up"), iss, f"{cn}[{row['name']}]", "上涨家数")
                    _check_nonneg(row.get("down"), iss, f"{cn}[{row['name']}]", "下跌家数")
        if not sectors.get("leading") and not sectors.get("lagging"):
            iss.warn("structure", "板块热力领涨/领跌均为空（行业板块接口未返回）")


def _validate_headlines(name, src, iss):
    heads = src.get("headlines") or []
    if not heads:
        level = "error" if name in CORE_SOURCES else "warn"
        iss.add(level, "structure", f"{name} headlines 为空（无任何标题）")
        return
    for i, item in enumerate(heads):
        _check_title_url(item if isinstance(item, dict) else {}, iss, f"标题#{i + 1}")


def _validate_hot(name, src, iss):
    markets = src.get("markets") or {}
    if not isinstance(markets, dict):
        iss.error("structure", "热门榜单 markets 不是字典")
        return
    any_stock = False
    for mname, m in markets.items():
        stocks = (m or {}).get("stocks") or [] if isinstance(m, dict) else []
        any_stock = any_stock or bool(stocks)
        for st in stocks:
            if not isinstance(st, dict):
                continue
            where = f"热门[{mname}·{st.get('name') or st.get('code') or '?'}]"
            if st.get("price") is not None:
                _check_price(st.get("price"), iss, where)
            _check_pct(st.get("change_pct"), iss, where)
            _check_nonneg(st.get("amount"), iss, where, "成交额")
    if not any_stock:
        iss.error("structure", "热门榜单三个市场均无股票（成交量榜为空）")


def _validate_channels(name, src, iss):
    channels = src.get("channels") or []
    if not channels:
        iss.warn("structure", "港股名家频道 channels 为空（无可用频道）")
        return
    for ch in channels:
        if not isinstance(ch, dict):
            continue
        for v in (ch.get("videos") or []):
            _check_title_url(v if isinstance(v, dict) else {}, iss,
                             f"频道[{ch.get('name') or '?'}]视频")


def _validate_pool(name, src, iss):
    sources = src.get("sources") or []
    if not sources:
        iss.warn("structure", f"{name} sources 为空（源头池无任何源）")
        return
    n_items = 0
    for rec in sources:
        if not isinstance(rec, dict):
            continue
        for item in (rec.get("items") or []):
            n_items += 1
            if isinstance(item, dict):
                _check_title_url(item, iss, f"源头[{rec.get('name') or '?'}]")
    if n_items == 0:
        iss.warn("structure", f"{name} 窗口内零条目（已抓取但无内容）")
    an = src.get("analysis")
    if isinstance(an, dict):
        for key in ("scanned", "hk_n", "ok_n", "total", "items_n"):
            _check_nonneg(an.get(key), iss, "源头分析", key)


def _validate_items(name, src, iss):
    items = src.get("items") or []
    if not items:
        iss.warn("structure", f"{name} items 为空（无公开样本）")
        return
    for item in items:
        if isinstance(item, dict):
            _check_title_url(item, iss, name)


def _validate_calendar(name, src, iss):
    items = src.get("items") or []
    if not items:
        iss.warn("structure", "财经日历 items 为空")
        return
    for it in items:
        if not isinstance(it, dict):
            continue
        if it.get("date") and _parse_date(it.get("date")) is None:
            iss.warn("date", f"日历[{it.get('name') or '?'}] date 不可解析：{str(it.get('date'))[:30]}")
        imp = it.get("imp")
        if imp is not None and _num(imp) not in (1.0, 2.0, 3.0):
            iss.warn("value", f"日历[{it.get('name') or '?'}] imp={imp} 不在 1~3")


def _validate_result(name, src, iss):
    result = src.get("result")
    if not isinstance(result, dict) or not result:
        iss.error("structure", f"{name} result 缺失或为空（status=success 但无结果对象）")
        return
    if result.get("available") is False:
        iss.warn("structure", f"{name} 结果不可用（available=False：{result.get('reason') or '数据不足'}）")
        return
    # 港股量化可用时 indices 不应为空（引擎口径）
    if name == "港股量化" and result.get("available") and not result.get("indices"):
        iss.warn("structure", "港股量化 available 但 indices 为空")


_VALIDATORS = {
    "实时行情": _validate_quotes,
    "A股大盘全景": _validate_panorama,
    "热门榜单": _validate_hot,
    "港股名家频道": _validate_channels,
    "财经日历": _validate_calendar,
}


def _payload_present(src):
    """通用载荷探针：任一已知载荷键非空即视为有内容交付。"""
    for key in ("quotes", "indices", "headlines", "items", "sources",
                "markets", "channels", "result"):
        v = src.get(key)
        if v:
            return True
    return False


# ----------------------------------------------------------------------
# 主检查
# ----------------------------------------------------------------------

def check_source(name, src, today=None):
    """检查单个数据源：完整性（status/载荷）+ 正确性（值域/日期/链接）+ 新鲜度。

    返回 {source, ok, issues:[{level,kind,detail}]}；纯函数、不改 src。
    """
    iss = _Issues()
    if not isinstance(src, dict):
        iss.error("structure", "数据源不是字典（采集结构损坏）")
        return {"source": name, "ok": False, "issues": iss.finish(iss.items)}
    if src.get("status") != "success":
        reason = src.get("error") or "未成功"
        iss.warn("unavailable", f"数据源不可用（{str(reason)[:80]}）")
        return {"source": name, "ok": False, "issues": iss.finish(iss.items)}

    # 载荷按源分派；未登记的成功源走通用载荷探针
    if name in _VALIDATORS:
        _VALIDATORS[name](name, src, iss)
    elif name in _HEADLINE_SOURCES:
        _validate_headlines(name, src, iss)
    elif name in _POOL_SOURCES:
        _validate_pool(name, src, iss)
    elif name in _ITEM_SOURCES:
        _validate_items(name, src, iss)
    elif name in _RESULT_SOURCES:
        _validate_result(name, src, iss)
    elif not _payload_present(src):
        iss.warn("structure", "成功但无可识别载荷（quotes/headlines/items/result 均为空）")

    # 新鲜度：复用 freshness_checker 阈值；不可用源已在上面记警告，不重复记
    if _freshness is not None:
        try:
            fresh = _freshness.check_single_freshness(name, src, today=today)
            if fresh.get("status") in ("stale", "expired"):
                iss.warn("freshness", fresh.get("reason") or "数据滞后")
            elif fresh.get("status") == "unavailable":
                iss.warn("freshness", fresh.get("reason") or "新鲜度不可判")
        except Exception as exc:  # pragma: no cover - 检查器自身异常不拖垮质检
            iss.warn("freshness", f"新鲜度检查异常：{exc}")
    else:  # pragma: no cover
        cdate = _parse_date(src.get("content_date"))
        if cdate is None and not src.get("is_today") and not src.get("snapshot"):
            iss.warn("freshness", "无有效内容日期且未标记当天/快照")

    issues = iss.finish(iss.items)
    has_error = any(i["level"] == "error" for i in issues)
    return {"source": name, "ok": not issues, "has_error": has_error, "issues": issues}


def check_all(data, today=None):
    """检查全部数据源（data 字典）+ 核心源缺键。

    返回报告 dict：
      total / ok_sources / warn_sources / error_sources / passed /
      details（每源 {source, ok, issues}，含缺键的伪条目）/ summary / today
    `_` 前缀键（_freshness/_dedup/_backup_info/_data_quality 等内部键）跳过。
    """
    data = data or {}
    details = []
    seen = set()
    for name, src in data.items():
        if str(name).startswith("_") or not isinstance(src, dict):
            continue
        seen.add(name)
        details.append(check_source(name, src, today=today))
    for core in CORE_SOURCES:
        if core not in seen:
            details.append({
                "source": core, "ok": False, "has_error": True,
                "issues": [{"level": "error", "kind": "missing",
                            "detail": "核心数据源未采集（data 中无此键）"}],
            })
    error_sources = sum(1 for d in details if any(i["level"] == "error" for i in d["issues"]))
    warn_sources = sum(1 for d in details
                       if not any(i["level"] == "error" for i in d["issues"]) and d["issues"])
    ok_sources = len(details) - error_sources - warn_sources
    issue_total = sum(len(d["issues"]) for d in details)
    if error_sources:
        summary = (f"数据检查：{error_sources} 源有错误 · {warn_sources} 源有警告"
                   f"（共 {len(details)} 源，问题 {issue_total} 项）")
    elif warn_sources:
        summary = f"数据检查通过（无错误）：{warn_sources} 源有警告（共 {len(details)} 源，问题 {issue_total} 项）"
    else:
        summary = f"数据检查全部通过：{len(details)} 源完整且数值正常"
    return {
        "total": len(details),
        "ok_sources": ok_sources,
        "warn_sources": warn_sources,
        "error_sources": error_sources,
        "issue_total": issue_total,
        "passed": error_sources == 0,
        "details": details,
        "summary": summary,
        "today": (today or _freshness._today_cst()).isoformat()
                 if _freshness is not None else "",
    }


def format_report(report):
    """人类可读质检报告（采集日志用；与新鲜度报告同风格逐源列示）。"""
    lines = [f"🧪 {report.get('summary') or '数据检查'}"]
    lines.append("")
    lines.append("各源详情：")
    for d in sorted(report.get("details") or [], key=lambda x: x["source"]):
        issues = d.get("issues") or []
        if not issues:
            icon, head = "✅", "ok"
        elif any(i["level"] == "error" for i in issues):
            icon, head = "❌", "error"
        else:
            icon, head = "⚠️", "warn"
        lines.append(f"{icon} {d['source']}：{head}（{len(issues)} 项）")
        for i in issues:
            lines.append(f"   - [{i['level']}/{i['kind']}] {i['detail']}")
    return "\n".join(lines)
