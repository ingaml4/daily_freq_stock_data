"""emscan 命令行入口。

服务器上只需要配好 licence，然后让 cron / systemd / k8s 每天跑一条命令::

    python3 -m emscan run

``run`` 会自己判断"缺了什么"并逐项补齐（幂等，重复跑无副作用）：

    股票列表 → 流通股本 → 日线缺口（含新股全历史）→ 当日行情 → 技术指标缺口
    → 放量扫描 + 指标信号 → 报告（+ 可选推送）

其它常用命令::

    python3 -m emscan check --probe          # 部署后第一步：验证证书/接口/字段映射
    python3 -m emscan sync                   # 只补数据，不出报告（预热/半夜慢跑）
    python3 -m emscan scan --trade-date X    # 用本地数据回看某一天（不联网）
    python3 -m emscan signals                # 单独筛"金叉 / 布林下轨"等指标信号
    python3 -m emscan demo                   # 无网络自检：合成行情跑通全链路
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import pandas as pd

from .box import box_features
from .config import Config
from .demo import synthesize
from .doji import compute_reversal_features
from .industry import describe as describe_tags
from .industry import display_map as industry_map
from .mairui import (
    MairuiClient,
    MairuiError,
    normalize_indicator_kind,
    spot_trade_date,
)
from .notify import send as send_notify
from .pipeline import (
    SyncStats,
    reconcile_window,
    resolve_trade_days,
    sync_bars,
    sync_float_shares,
    sync_indicators,
    sync_spot,
    sync_universe,
)
from .report import print_console, print_frame, render_table, write_files
from .runtime_metrics import measured
from .scan import SCAN_COLUMNS, scan
from .signals import (
    FLAG_LABELS,
    SIGNAL_BAR_COLUMNS,
    SIGNAL_COLUMNS,
    SIGNAL_FORMATS,
    SIGNAL_LABELS,
)
from .signals import build_summary as build_signal_summary
from .signals import detect as detect_signals
from .signals import (
    normalize_rules,
)
from .store import Store
from .summary import (
    generate_summary,
)
from .summary import is_due as summary_is_due
from .summary import mode_text as summary_mode_text
from .summary import (
    summary_after,
)
from .tzutil import describe, ensure_env_tz, now_hm, shift
from .tzutil import today as tz_today

log = logging.getLogger("emscan")

# --------------------------------------------------------------------------- 常量
# 四个"主信号"：命令行筛选、缓存标记、报告都用这几个名字
PRIMARY_SIGNAL_ALIASES = {
    "vol_spike": "s_vol_spike",
    "macd_golden": "s_macd_golden",
    "kdj_golden": "s_kdj_golden",
    "boll_break_lower": "s_boll_break_lower",
    "box_range": "s_box_range",
    "low_doji": "s_low_doji",
    "reversal": "s_reversal",
}

# `hits` 命令的展示列（读的是每日信号缓存 daily_signals）
HITS_COLUMNS = (
    "date",
    "code",
    "name",
    "close",
    "pct_chg",
    "amount_yi",
    "signals",
    "vol_ratio_5",
    "vol_ratio_20",
    "vol_z60",
    "boll_pos",
    "boll_lower",
    "macd_diff",
    "macd_dea",
    "kdj_k",
    "kdj_d",
    "box_breakout_pct",
    "box_pos",
    "box_width",
    "box_high",
    "box_low",
    "box_avg_turnover",
    "box_avg_amplitude",
    "doji_pos",
    "doji_body",
    "doji_vol_ratio",
    "doji_drawdown",
)

HITS_LABELS = {
    "reversal_bars": "反转样本数",
    "date": "交易日",
    "code": "代码",
    "name": "名称",
    "close": "收盘价",
    "pct_chg": "涨跌幅%",
    "amount_yi": "成交额(亿)",
    "signals": "命中信号",
    "vol_ratio_5": "量比5",
    "vol_ratio_20": "量比20",
    "vol_z60": "Z60",
    "boll_pos": "布林位置",
    "boll_lower": "布林下轨",
    "macd_diff": "DIFF",
    "macd_dea": "DEA",
    "kdj_k": "K",
    "kdj_d": "D",
    "box_pos": "相对原箱体位置",
    "box_breakout_pct": "突破幅度",
    "box_rule_version": "箱体规则版本",
    "box_width": "箱体高度",
    "box_high": "箱顶",
    "box_low": "箱底",
    "box_avg_turnover": "日均换手%",
    "box_avg_amplitude": "日均振幅%",
    "doji_pos": "60日位置",
    "doji_body": "实体%",
    "doji_vol_ratio": "量/前5日均",
    "doji_drawdown": "距高点%",
}

HITS_FORMATS = {
    "close": "{:.2f}",
    "pct_chg": "{:+.2f}",
    "amount_yi": "{:.2f}",
    "vol_ratio_5": "{:.2f}",
    "vol_ratio_20": "{:.2f}",
    "vol_z60": "{:.1f}",
    "boll_pos": "{:.2f}",
    "boll_lower": "{:.2f}",
    "macd_diff": "{:.3f}",
    "macd_dea": "{:.3f}",
    "kdj_k": "{:.1f}",
    "kdj_d": "{:.1f}",
    "box_pos": "{:.2f}",
    "box_breakout_pct": "{:.2%}",
    "box_width": "{:.1%}",
    "box_high": "{:.2f}",
    "box_low": "{:.2f}",
    "box_avg_turnover": "{:.2f}",
    "box_avg_amplitude": "{:.2f}",
    "doji_pos": "{:.2f}",
    "doji_body": "{:.2%}",
    "doji_vol_ratio": "{:.2f}",
    "doji_drawdown": "{:+.1%}",
}


# --------------------------------------------------------------------------- 工具
def setup_logging(cfg: Config, verbose: bool = False) -> Path:
    logs_dir = cfg.path("store.logs_dir")
    logs_dir.mkdir(parents=True, exist_ok=True)
    log_file = logs_dir / "emscan.log"
    level = logging.DEBUG if verbose else logging.INFO
    root = logging.getLogger()
    root.setLevel(level)
    for handler in list(root.handlers):
        root.removeHandler(handler)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%Y-%m-%d %H:%M:%S")
    stream = logging.StreamHandler(sys.stdout)
    stream.setFormatter(fmt)
    file_handler = logging.FileHandler(log_file, encoding="utf-8")
    file_handler.setFormatter(fmt)
    root.addHandler(stream)
    root.addHandler(file_handler)
    return log_file


def open_store(cfg: Config) -> Store:
    store = Store(cfg.path("store.path"))
    store.init_schema()
    return store


def _window(cfg: Config, args: argparse.Namespace) -> Tuple[str, str]:
    """自愈比对的日期窗口：``--start`` 优先，否则取最近 N 个自然日。"""
    start = getattr(args, "start", None)
    if start:
        return str(start), tz_today()
    return reconcile_window(cfg, getattr(args, "days", None))


def _limit(args: argparse.Namespace, cfg: Config) -> int:
    """单次运行最多处理多少只股票（0=不限）。试点时用 ``--limit``。"""
    value = getattr(args, "limit", None)
    if value is None:
        value = cfg.get("sync.max_symbols_per_run", 0)
    return int(value or 0)


def _history_start(cfg: Config) -> str:
    """回补起点：``sync.history_start`` 优先，否则按 ``sync.history_years`` 往前推。"""
    explicit = str(cfg.get("sync.history_start") or "").strip()
    if explicit and explicit not in ("0", "00000000"):
        return explicit
    years = int(cfg.get("sync.history_years", 3) or 0)
    if years <= 0:
        return "0"
    return shift(tz_today(), -int(round(365.25 * years)))


def _log_errors(stats: SyncStats, title: str = "请求失败") -> None:
    if stats.errors:
        log.warning("%s %s 次，样例：%s", title, len(stats.errors), stats.errors[0])


def _close(client) -> None:
    """收尾时关掉会话：即使客户端是假的/已经坏了，也不该让整个任务失败。"""
    try:
        client.close()
    except Exception as exc:  # pragma: no cover - 兜底
        log.debug("关闭客户端失败：%s", exc)


def _progress(title: str):
    """简单进度播报：每 5% 打一行，避免日志被淹掉。"""
    state = {"calls": 0}

    def report(done: int, total: int, tag: str = "") -> None:
        state["calls"] += 1
        if total and (done == total or state["calls"] % 20 == 0):
            log.info("  %s %s/%s%s", title, done, total, f"（{tag}）" if tag else "")

    return report


def indicator_kinds(cfg: Config, args: argparse.Namespace) -> List[str]:
    """要处理的指标种类：命令行 ``--kinds`` 优先，其次 ``indicators.kinds``。"""
    raw = getattr(args, "kinds", None)
    if raw:
        values = [part for part in str(raw).replace(" ", "").split(",") if part]
    else:
        values = [str(kind) for kind in (cfg.get("indicators.kinds") or [])]
    picked: List[str] = []
    for value in values:
        try:
            kind = normalize_indicator_kind(value)
        except ValueError as exc:
            log.warning("%s", exc)
            continue
        if kind not in picked:
            picked.append(kind)
    return picked


def _indicators_enabled(cfg: Config, args: argparse.Namespace) -> bool:
    if getattr(args, "skip_indicators", False):
        return False
    return bool(cfg.get("indicators.enabled", True)) and bool(cfg.get("indicators.kinds"))


def _indicators_due(
    cfg: Config, args: argparse.Namespace, expected: Sequence[str], trade_date: Optional[str]
) -> bool:
    """今天该不该刷指标：有当日行情，或者按交易日历今天本来就是交易日。

    后者是为了兜住"快照接口偶发失败/还没更新，但指标已经出来了（15:35 更新）"的情况；
    休市日则一次请求都不发。
    """
    if not _indicators_enabled(cfg, args):
        return False
    return bool(trade_date) or tz_today() in set(expected)


def _minus_unpublished_today(cfg: Config, expected: Sequence[str], what: str) -> List[str]:
    """去掉"今天但还没到发布/落库时间"的那一天，避免白耗接口配额。"""
    today = tz_today()
    days = list(expected)
    if today not in set(days):
        return days
    if what == "indicators":
        publish = str(cfg.get("indicators.publish_time", "15:35") or "15:35")
        if now_hm() >= publish:
            return days
        log.info(
            "现在是 %s，还没到今天指标的发布时间（%s）：本次跳过 %s 的指标，"
            "当天稍晚再跑一次或明天补上",
            now_hm(),
            publish,
            today,
        )
    else:
        log.info("今天 %s 的行情还没落库，本次不按「今天」补缺口（下次运行再补）", today)
    return [day for day in days if day != today]


def _signals_enabled(cfg: Config, args: argparse.Namespace) -> bool:
    return bool(cfg.get("signals.enabled", True)) and not getattr(args, "skip_signals", False)


# --------------------------------------------------------------------------- 同步类命令
def cmd_init(cfg: Config, args: argparse.Namespace) -> int:
    store = open_store(cfg)
    info = store.stats()
    log.info("行情库已就绪：%s", info["path"])
    log.info(
        "当前：%s 只股票 / 日线 %s 行（%s ~ %s）/ 技术指标 %s 行",
        info["symbols"],
        info["bars"],
        info["first_date"],
        info["last_date"],
        info.get("indicator_rows", 0),
    )
    store.close()
    return 0


def cmd_universe(cfg: Config, args: argparse.Namespace) -> int:
    """只刷新股票列表（顺带补可用的流通股本）。"""
    store = open_store(cfg)
    client = MairuiClient.from_config(cfg)
    stats = SyncStats()
    secids = sync_universe(store, client, cfg, stats)
    sync_float_shares(store, client, cfg, stats, secids, limit=_limit(args, cfg))
    by_board: Dict[str, int] = {}
    for board, group in store.symbols_df().groupby("board"):
        by_board[str(board)] = len(group)
    for board, count in sorted(by_board.items()):
        log.info("  %-8s %s", board, count)
    log.info("股票列表更新完成：%s", stats.note())
    store.record_run("universe", symbols=len(secids), note=stats.note())
    store.close()
    _close(client)
    return 0


def cmd_backfill(cfg: Config, args: argparse.Namespace) -> int:
    """回补日线：没抓过的股票拉全历史，抓过的按交易日历补缺口。"""
    store = open_store(cfg)
    client = MairuiClient.from_config(cfg)
    started = time.time()
    stats = SyncStats()
    secids = sync_universe(store, client, cfg, stats)
    sync_float_shares(store, client, cfg, stats, secids, limit=_limit(args, cfg))
    start, end = _window(cfg, args)
    if not getattr(args, "start", None):
        start = _history_start(cfg)
    expected = resolve_trade_days(client, start, end, cfg, store=store)
    sync_bars(
        store,
        client,
        cfg,
        stats,
        secids,
        expected,
        max_symbols=_limit(args, cfg),
        progress=_progress("日线"),
    )
    _log_errors(stats)
    log.info("回补完成：%s，耗时 %.1f 秒", stats.note(), time.time() - started)
    store.record_run("backfill", symbols=len(secids), note=stats.note())
    store.close()
    _close(client)
    return 0


def cmd_sync(cfg: Config, args: argparse.Namespace) -> int:
    """只做数据自愈（列表 + 流通股本 + 日线 + 当日行情 + 指标），不出报告。"""
    store = open_store(cfg)
    client = MairuiClient.from_config(cfg)
    started = time.time()
    stats = SyncStats()
    secids = sync_universe(store, client, cfg, stats)
    sync_float_shares(store, client, cfg, stats, secids, limit=_limit(args, cfg))
    start, end = _window(cfg, args)
    expected = resolve_trade_days(client, start, end, cfg, store=store)
    trade_date = sync_spot(store, client, cfg, stats, secids, force=getattr(args, "force", False))
    bars_expected = (
        _minus_unpublished_today(cfg, expected, "bars") if not trade_date else list(expected)
    )
    sync_bars(
        store,
        client,
        cfg,
        stats,
        secids,
        bars_expected,
        max_symbols=_limit(args, cfg),
        progress=_progress("日线"),
    )
    if _indicators_due(cfg, args, expected, trade_date):
        sync_indicators(
            store,
            client,
            cfg,
            stats,
            secids,
            _minus_unpublished_today(cfg, expected, "indicators"),
            indicator_kinds(cfg, args),
            max_symbols=_limit(args, cfg),
            progress=_progress("指标"),
        )
    _log_errors(stats)
    log.info("数据同步完成：%s，耗时 %.1f 秒", stats.note(), time.time() - started)
    store.record_run(
        "sync",
        trade_date=stats.trade_date or trade_date,
        symbols=len(secids),
        note=stats.note(),
    )
    store.close()
    _close(client)
    return 0


def cmd_update(cfg: Config, args: argparse.Namespace) -> int:
    """只更新当日行情 + 补近期日线缺口（不抓指标、不扫描）。"""
    store = open_store(cfg)
    client = MairuiClient.from_config(cfg)
    stats = SyncStats()
    secids = store.secids(cfg.get("universe.boards"))
    if not secids:
        log.info("symbols 表为空，先拉一次股票列表")
        secids = sync_universe(store, client, cfg, stats)
    start, end = _window(cfg, args)
    expected = resolve_trade_days(client, start, end, cfg, store=store)
    sync_bars(
        store,
        client,
        cfg,
        stats,
        secids,
        expected,
        max_symbols=_limit(args, cfg),
        progress=_progress("日线"),
    )
    trade_date = sync_spot(store, client, cfg, stats, secids, force=getattr(args, "force", False))
    _log_errors(stats)
    log.info("增量更新完成：%s", stats.note())
    store.record_run("update", trade_date=trade_date, symbols=len(secids), note=stats.note())
    store.close()
    _close(client)
    return 0


def cmd_indicators(cfg: Config, args: argparse.Namespace) -> int:
    """按交易日历补齐日频技术指标（MACD / KDJ / BOLL / MA）。"""
    store = open_store(cfg)
    source = getattr(args, "source", None)
    if source:  # 命令行临时覆盖配置
        cfg["indicators"]["source"] = source
    client = MairuiClient.from_config(cfg)
    stats = SyncStats()
    kinds = indicator_kinds(cfg, args)
    if not kinds:
        log.error("没有配置任何技术指标：检查 indicators.kinds / --kinds")
        store.close()
        return 1
    secids = store.secids(cfg.get("universe.boards"))
    if not secids:
        log.info("symbols 表为空，先拉一次股票列表")
        secids = sync_universe(store, client, cfg, stats)
    start, end = _window(cfg, args)
    if not getattr(args, "start", None):
        start = _history_start(cfg)
    expected = resolve_trade_days(client, start, end, cfg, store=store)
    started = time.time()
    sync_indicators(
        store,
        client,
        cfg,
        stats,
        secids,
        expected,
        kinds,
        max_symbols=_limit(args, cfg),
        progress=_progress("指标"),
    )
    _log_errors(stats)
    log.info("技术指标完成：%s，耗时 %.1f 秒", stats.note(), time.time() - started)
    store.record_run("indicators", symbols=len(secids), note=f"{stats.note()} kinds={kinds}")
    store.close()
    _close(client)
    return 0


# --------------------------------------------------------------------------- 报告类命令
@measured("scan")
def cmd_scan(cfg: Config, args: argparse.Namespace) -> int:
    store = open_store(cfg)
    trade_date = getattr(args, "trade_date", None) or store.latest_date()
    if not trade_date:
        log.error("本地没有任何行情数据，先执行 backfill 或 run")
        store.close()
        return 1
    calendar_days = int(cfg.get("scan.lookback_calendar_days", 140) or 140)
    bars = store.load_recent_bars(calendar_days=calendar_days, columns=SCAN_COLUMNS, end=trade_date)
    symbols = store.symbols_df()
    if trade_date not in set(bars["date"].astype(str)):
        log.error(
            "本地没有 %s 的行情（多半是那天休市，或数据还没更新）。"
            "可先跑 `python3 -m emscan run`，或用 --trade-date 指定有数据的交易日。",
            trade_date,
        )
        store.close()
        return 1
    log.info(
        "本地行情 %s 行（%s 起），开始扫描 %s",
        len(bars),
        bars["date"].min() if len(bars) else "-",
        trade_date,
    )

    result = scan(bars, symbols, cfg, trade_date=trade_date)
    print_console(result, cfg)
    files = write_files(result, cfg)
    for path in files:
        log.info("报告已写出：%s", path)
    cached = _cache_volume_result(store, result)
    if cached:
        log.info("每日信号缓存已更新：%s 行（放量指标 + 命中标记）", cached)
    outcome = send_notify(result, cfg)
    if outcome.get("enabled"):
        log.info("推送结果：%s", outcome)
    store.record_run(
        "scan",
        trade_date=result.trade_date,
        scanned=result.stats.get("scanned"),
        hits=len(result.hits),
        params=result.stats.get("thresholds"),
    )
    store.close()
    return 0


def _cache_volume_result(store: Store, result) -> int:
    """把放量扫描的"全市场指标 + 命中标记"写进每日信号缓存。"""
    frame = getattr(result, "all_metrics", None)
    if frame is None or frame.empty:
        return 0
    return store.upsert_daily_signals(frame.to_dict("records"), replace_columns=frame.columns)


def _cache_signal_result(store: Store, result) -> int:
    """把指标信号的"全市场数值 + 全套信号标记"写进每日信号缓存。"""
    frame = getattr(result, "all_metrics", None)
    if frame is None or frame.empty:
        return 0
    return store.upsert_daily_signals(frame.to_dict("records"), replace_columns=frame.columns)


@measured("box")
def cmd_box(cfg: Config, args: argparse.Namespace) -> int:
    """筛"放量收盘突破历史箱体上沿"的票，并写进每日信号缓存。"""
    store = open_store(cfg)
    trade_date = getattr(args, "trade_date", None) or store.latest_date()
    if not trade_date:
        log.error("本地没有任何行情数据，先执行 backfill 或 run")
        store.close()
        return 1
    window = int(cfg.get("box.window", 40) or 40)
    log.info(
        "箱体筛选：回看 %s 个交易日（≈%s 个月），交易日 %s",
        window,
        round(window / 20, 1),
        trade_date,
    )
    # 全市场都写缓存（命中的标记 1），方便网页/命令行随时查
    store.prune_inactive_signals(trade_date)
    features = box_features(store, cfg, trade_date)
    hits = features[features["s_box_range"] == 1].copy() if not features.empty else features
    if features is not None and not features.empty:
        features["date"] = trade_date
        written = store.upsert_daily_signals(
            features.to_dict("records"), replace_columns=features.columns
        )
        log.info("每日信号缓存已更新：%s 行（箱体特征 + 命中标记）", written)

    if hits.empty:
        print(f"箱体放量突破筛选 | 交易日 {trade_date}\n（没有符合条件的票）")
        write_files(
            _BoxResult(trade_date, pd.DataFrame(columns=BOX_REPORT_COLUMNS)),
            cfg,
            prefix="box",
            sheet_name="箱体放量突破",
        )
        store.record_run(
            "box",
            trade_date=trade_date,
            scanned=len(features),
            hits=0,
            params={"rule_version": "volume_breakout_v1"},
        )
        store.close()
        return 0
    hits["amount_yi"] = hits["amount"] / 1e8
    hits = hits.sort_values(["box_breakout_pct", "vol_ratio_5"], ascending=[False, False])
    hits["trade_date"] = trade_date
    top_n = int(cfg.get("box.top_n", 100) or 100)
    hits = hits.head(top_n)
    title = f"放量突破箱体上沿| 交易日 {trade_date}"
    summary = (
        f"{title}\n命中 {len(hits)} 只 · 按突破幅度降序，量比次序\n"
        f"口径：收盘突破此前{window}个市场交易日最高价，命中原放量扫描；历史箱体高度 {cfg.get('box.min_width')}~{cfg.get('box.max_width')}、"
        f"净涨跌 ≤{cfg.get('box.max_net_chg')}、日均换手 "
        f"{cfg.get('box.min_avg_turnover')}~{cfg.get('box.max_avg_turnover')}%、"
        f"日均振幅 {cfg.get('box.min_avg_amplitude')}~{cfg.get('box.max_avg_amplitude')}%"
    )
    print_frame(
        type("_R", (), {"hits": hits})(),
        columns=BOX_REPORT_COLUMNS,
        labels=HITS_LABELS,
        float_formats=HITS_FORMATS,
        summary=summary,
    )
    files = write_files(_BoxResult(trade_date, hits), cfg, prefix="box", sheet_name="箱体放量突破")
    for path in files:
        log.info("报告已写出：%s", path)
    store.record_run(
        "box",
        trade_date=trade_date,
        scanned=None,
        hits=len(hits),
        params={"rule_version": "volume_breakout_v1"},
    )
    store.close()
    return 0


class _BoxResult:
    """让 write_files 复用（只需要 trade_date / hits / stats 三个属性）。"""

    def __init__(self, trade_date, hits, stats=None):
        self.trade_date = trade_date
        self.hits = hits
        self.stats = stats or {}


BOX_REPORT_COLUMNS = (
    "code",
    "name",
    "board",
    "close",
    "pct_chg",
    "amount_yi",
    "box_breakout_pct",
    "vol_ratio_5",
    "vol_ratio_20",
    "box_pos",
    "box_width",
    "box_high",
    "box_low",
    "box_avg_turnover",
    "box_avg_amplitude",
    "turnover",
    "box_net_chg",
    "box_days",
)


def cmd_industry(cfg: Config, args: argparse.Namespace) -> int:
    """同步"行业 / 概念归属"（麦蕊《指数、行业、概念》系列接口）。

    源数据每周六更新，所以默认按 ``industry.refresh_days``（7 天）刷新一次；
    复盘要用它算"今日放量集中在哪些行业"，网页/命令行也能拿它做筛选。
    """
    from .industry import configured_kinds, sync_tags

    store = open_store(cfg)
    client = MairuiClient.from_config(cfg)
    kinds = configured_kinds(cfg, getattr(args, "kinds", None))
    log.info(
        "同步板块归属：%s（%s）",
        "、".join(kinds),
        "强制刷新" if getattr(args, "force", False) else "按刷新周期判断",
    )
    try:
        written = sync_tags(
            store,
            client,
            cfg,
            kinds=kinds,
            force=bool(getattr(args, "force", False)),
            progress=_progress("板块"),
        )
    finally:
        store.close()
        _close(client)
    if not written:
        log.info("本次没有需要同步的板块归属（见上面的原因）")
    return 0


def cmd_tiers(cfg: Config, args: argparse.Namespace) -> int:
    """复盘梯队（第一/第二梯队）跟踪回测：解析名单 + 算 1/5/10/20 交易日表现。

    ``--sync`` 先从历史复盘正文里把梯队名单解析进库（老格式也能兜底解析），
    然后按 ``backtest.entry``（默认 T+1 开盘买入）算收益、超额、期间最大涨跌。
    """
    from .backtest import entry_mode, report, sync_tier_picks

    store = open_store(cfg)
    if getattr(args, "sync", False):
        stats = sync_tier_picks(store, cfg, force=bool(getattr(args, "force", False)))
        log.info(
            "梯队名单同步：%s 个交易日 · 第一梯队 %s 只 / 第二梯队 %s 只"
            "（跳过 %s 天：已解析或无复盘）",
            stats["dates"],
            stats["tier1"],
            stats["tier2"],
            stats["skipped"],
        )
    days = getattr(args, "days", None) or int(cfg.get("backtest.days", 90) or 90)
    result = report(store, cfg, days=days)
    store.close()

    if getattr(args, "json", False):
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    if not result["rows"]:
        print(
            "还没有梯队名单。复盘生成后会自动解析；老复盘可以补："
            "`python3 -m emscan tiers --sync`"
        )
        return 0
    print(_tiers_text(result, entry_mode(cfg)))
    out = getattr(args, "out", None)
    if out:
        path = Path(out)
        path.parent.mkdir(parents=True, exist_ok=True)
        from .execution import csv_values

        rows = [
            {
                **{k: v for k, v in row.items() if k != "execution"},
                "observation_label": result["observation_label"],
                **csv_values(row, result["horizons"]),
            }
            for row in result["rows"]
        ]
        pd.DataFrame(rows).to_csv(path, index=False, encoding="utf-8-sig")
        print(f"\n已写出：{path}")
    return 0


def _tiers_text(result: Dict[str, Any], entry: str) -> str:
    """把回测结果排成命令行表格（梯队汇总 + 按日期 + 个股明细）。"""
    horizons = [str(h) for h in result.get("horizons") or []]
    lines: List[str] = []
    entry_cn = "T+1 开盘买入" if entry == "next_open" else "T 日收盘买入"
    lines.append(
        f"复盘梯队跟踪回测（{entry_cn} · 持有 1/{'/'.join(horizons[1:])} 交易日 · 对比全市场等权）"
    )
    lines.append("")
    from .execution import STATUS

    engine = result["execution"]
    opts = engine["parameters"]
    lines.append(
        f"可执行 T+1 模拟：每笔 {opts['capital']:,.0f} 元，佣金 {opts['commission_bps']}bp"
        f"（最低 {opts['min_commission']} 元），过户 {opts['transfer_bps']}bp，"
        f"卖出税 {opts['sell_tax_bps']}bp，单边滑点 {opts['slippage_bps']}bp"
    )
    lines.append("从实际买入的下一交易日起数持有期，收盘卖出；收益仅统计买卖完成的记录。")
    for tier, windows in engine["by_tier"].items():
        for h, stats in windows.items():
            states = "、".join(f"{STATUS[k]} {v}" for k, v in stats["states"].items())
            avg = stats["avg_net_return"]
            shown = f"{avg:.2%}" if avg is not None else "—"
            lines.append(f"梯队 {tier} · {h}日 · 净收益均值 {shown} · {states}")
    lines.append("")
    lines.append("价格观察：按梯队汇总（累计所有名单日）")
    header = f"{'梯队':<10}{'样本':>5}{'完成':>5}"
    for h in horizons:
        header += f"{'均' + h + '日':>10}{'胜率':>8}{'超额':>9}"
    lines.append(header)
    for key, item in (result.get("by_tier") or {}).items():
        row = f"{item['label']:<10}{item['picks']:>5}{item['finished']:>5}"
        for h in horizons:
            stats = item.get(h) or {}
            if not stats.get("n"):
                row += f"{'-':>10}{'-':>8}{'-':>9}"
                continue
            row += f"{stats['avg'] * 100:>9.2f}%{stats['win_rate'] * 100:>7.0f}%"
            excess = stats.get("avg_excess")
            row += f"{(excess * 100 if excess is not None else float('nan')):>8.2f}%"
        lines.append(row)
    lines.append("")
    lines.append("价格观察：按名单日（最近在前）")
    header = f"{'日期':<12}{'梯队':<10}{'只数':>5}"
    for h in horizons:
        header += f"{h + '日':>9}"
    lines.append(header + f"{'状态':>8}")
    for item in result.get("by_date") or []:
        row = f"{item['date']:<12}{item['tier_label']:<10}{item['picks']:>5}"
        for h in horizons:
            value = (item.get("avg") or {}).get(h)
            row += f"{(value * 100 if value is not None else float('nan')):>8.2f}%"
        lines.append(row + f"{item['status']:>8}")
    lines.append("")
    lines.append("价格观察：个股明细（高低价相对入场价为路径极值）")
    header = f"{'日期':<12}{'梯队':<8}{'代码':<9}{'名称':<10}{'入场':>8}"
    for h in horizons:
        header += f"{h + '日':>9}"
    lines.append(header + f"{'高价幅度':>9}{'低价幅度':>10}{'状态':>7}")
    for row in result["rows"]:
        line = (
            f"{row['date']:<12}{row['tier_label']:<8}{str(row['code']):<9}"
            f"{str(row['name'])[:8]:<10}"
            f"{(row['entry'] if row['entry'] is not None else float('nan')):>8.2f}"
        )
        for h in horizons:
            value = row["rets"].get(int(h))
            line += f"{(value * 100 if value is not None else float('nan')):>8.2f}%"
        line += f"{(row['max_gain'] * 100 if row['max_gain'] is not None else float('nan')):>8.1f}%"
        drawdown = row["max_drawdown"] * 100 if row["max_drawdown"] is not None else float("nan")
        line += f"{drawdown:>9.1f}%"
        lines.append(line + f"{row['status']:>7}")
    if result.get("unmatched"):
        lines.append("")
        lines.append("对不上本地股票的条目（AI 写错代码/名称，或已退市）：")
        for item in result["unmatched"][:10]:
            lines.append(
                f"- {item.get('date')} 第{item.get('tier')}梯队 {item.get('code')} {item.get('name')}"
            )
    return "\n".join(lines)


@measured("reversal")
def cmd_doji(cfg: Config, args: argparse.Namespace) -> int:
    """筛"低位缩量十字星"（超跌企稳观察信号），并写进每日信号缓存。"""
    store = open_store(cfg)
    trade_date = getattr(args, "trade_date", None) or store.latest_date()
    if not trade_date:
        log.error("本地没有任何行情数据，先执行 backfill 或 run")
        store.close()
        return 1
    log.info("底部反转评分：交易日 %s", trade_date)
    from .doji import DOJI_BAR_COLUMNS

    window = int(cfg.get("reversal.drawdown_window", 120) or 120)
    store.prune_inactive_signals(trade_date)
    bars = store.load_recent_bars(
        max(window, 60) * 2 + 30, DOJI_BAR_COLUMNS, end=trade_date, require_active=True
    )
    symbols = store.symbols_df()
    st_ids = (
        [str(x) for x in symbols.loc[symbols["is_st"] == 1, "secid"].tolist()]
        if symbols is not None and not symbols.empty and "is_st" in symbols.columns
        else []
    )
    features = compute_reversal_features(bars, st_secids=st_ids, cfg=cfg)
    if features is not None and not features.empty:
        features["date"] = trade_date
        latest = bars[bars["date"].astype(str) == str(trade_date)]
        keep = [x for x in ("close", "pct_chg", "amount", "turnover") if x in latest.columns]
        if keep:
            features = features.merge(
                latest[["secid"] + keep].drop_duplicates(subset=["secid"]), on="secid", how="left"
            )
        written = store.upsert_daily_signals(
            features.to_dict("records"), replace_columns=features.columns
        )
        log.info("每日信号缓存已更新：%s 行（反转评分 + 证据）", written)
        hits = features[features["s_reversal"] == 1].copy()
    else:
        hits = features
    if hits is None or hits.empty:
        print(f"低位缩量十字星 | 交易日 {trade_date}\n（没有符合条件的票）")
        write_files(
            _BoxResult(trade_date, pd.DataFrame(columns=REVERSAL_REPORT_COLUMNS)),
            cfg,
            prefix="doji",
            sheet_name="底部反转",
        )
        store.record_run("doji", trade_date=trade_date, hits=0)
        store.close()
        return 0
    if "name" not in hits.columns:
        symbols = store.symbols_df()
        if symbols is not None and not symbols.empty:
            meta = symbols.drop_duplicates(subset=["secid"]).set_index("secid")
            for column in ("code", "name", "board"):
                hits[column] = meta[column].reindex(hits["secid"]).to_numpy()
    hits["amount_yi"] = hits.get("amount", pd.Series(index=hits.index, dtype=float)) / 1e8
    hits = hits.sort_values(["rev_score", "doji_vol_ratio"], ascending=[False, True]).head(
        int(cfg.get("doji.top_n", 100) or 100)
    )
    hits["trade_date"] = trade_date
    rule_text = f"回撤窗口 {window} 根，60 日位置与长窗口回撤各自要求足额样本"
    summary = (
        f"底部反转信号（评分制）| 交易日 {trade_date}\n"
        f"命中 {len(hits)} 只 · 按反转评分降序\n"
        f"口径：{rule_text}"
    )
    print_frame(
        type("_R", (), {"hits": hits})(),
        columns=REVERSAL_REPORT_COLUMNS,
        labels=HITS_LABELS,
        float_formats=HITS_FORMATS,
        summary=summary,
    )
    files = write_files(
        _BoxResult(trade_date, hits), cfg, prefix="doji", sheet_name="低位缩量十字星"
    )
    for path in files:
        log.info("报告已写出：%s", path)
    store.record_run("doji", trade_date=trade_date, hits=len(hits))
    store.close()
    return 0


REVERSAL_REPORT_COLUMNS = (
    "code",
    "name",
    "board",
    "close",
    "pct_chg",
    "amount_yi",
    "rev_score",
    "reversal_bars",
    "rev_signals",
    "doji_vol_ratio",
    "doji_drawdown",
    "doji_stop_pos",
)


DOJI_REPORT_COLUMNS = (
    "code",
    "name",
    "board",
    "close",
    "pct_chg",
    "amount_yi",
    "doji_pos",
    "doji_body",
    "doji_vol_ratio",
    "doji_drawdown",
    "turnover",
)


@measured("summary")
def cmd_summary(cfg: Config, args: argparse.Namespace) -> int:
    """生成当日复盘总结（有 DeepSeek 密钥就用 AI，否则出规则版）。"""
    store = open_store(cfg)
    trade_date = getattr(args, "trade_date", None) or store.latest_signal_date()
    if not trade_date:
        log.error("本地还没有每日信号缓存，先跑 run")
        store.close()
        return 1
    api_key = str(getattr(args, "api_key", None) or cfg.get("summary.api_key") or "")
    if not api_key and not getattr(args, "force_rule", False) and not summary_is_due(cfg):
        log.warning(
            "现在还没到 %s（%s 之后数据才齐全），加 --force 可强制生成",
            summary_after(cfg),
            "17:15 那轮",
        )
    record = generate_summary(
        store,
        cfg,
        trade_date,
        api_key=api_key,
        force=bool(getattr(args, "force", False)),
        force_rule=bool(getattr(args, "force_rule", False)),
    )
    if record.get("pending"):
        log.warning("总结本次未生成：%s", record.get("reason"))
        store.record_run("summary", trade_date=trade_date, note=f"pending: {record.get('reason')}")
        store.close()
        return 0
    log.info(
        "总结已%s：交易日 %s · 引擎 %s · %s 字",
        "复用（数据未变）" if record.get("reused") else "生成",
        trade_date,
        record.get("engine"),
        len(str(record.get("content") or "")),
    )
    for path in __import__("emscan.summary", fromlist=["write_summary_files"]).write_summary_files(
        record, cfg
    ):
        log.info("总结已写出：%s", path)
    print(str(record.get("content") or ""))
    store.record_run("summary", trade_date=trade_date, note=f"engine={record.get('engine')}")
    store.close()
    return 0


@measured("signals")
def cmd_signals(cfg: Config, args: argparse.Namespace) -> int:
    """筛"MACD/KDJ 金叉、布林下轨"等指标信号，出终端表格 + CSV/XLSX。"""
    store = open_store(cfg)
    trade_date = getattr(args, "trade_date", None) or store.latest_indicator_date()
    if not trade_date:
        log.error("本地还没有技术指标数据，先跑 `python3 -m emscan indicators` 或 `run`")
        store.close()
        return 1
    calendar_days = int(cfg.get("signals.lookback_calendar_days", 30) or 30)
    bars, indicators = _signal_inputs(store, trade_date, calendar_days)
    symbols = store.symbols_df()
    log.info(
        "本地指标 %s 行（%s 起），开始筛选 %s",
        len(indicators),
        indicators["date"].min() if len(indicators) else "-",
        trade_date,
    )
    result = detect_signals(
        bars,
        indicators,
        symbols,
        cfg,
        trade_date=trade_date,
        rules=_split_rules(getattr(args, "rules", None)),
    )
    summary = build_signal_summary(result, cfg)
    print_frame(
        result,
        columns=SIGNAL_COLUMNS,
        labels=SIGNAL_LABELS,
        float_formats=SIGNAL_FORMATS,
        summary=summary,
    )
    files = write_files(result, cfg, prefix="signals", sheet_name="指标信号")
    for path in files:
        log.info("报告已写出：%s", path)
    cached = _cache_signal_result(store, result)
    if cached:
        log.info("每日信号缓存已更新：%s 行（指标数值 + 信号标记）", cached)
    store.record_run(
        "signals",
        trade_date=result.trade_date,
        scanned=result.stats.get("universe"),
        hits=len(result.hits),
        params={"rules": result.stats.get("rules"), "match": result.stats.get("match")},
    )
    store.close()
    return 0


def _signal_inputs(store, trade_date, calendar_days):
    # detect uses only the latest two indicator dates in the configured window,
    # and bars on the selected date. Preserve its missing-day fallback exactly.
    start = shift(trade_date, -calendar_days)
    dates = [row[0] for row in store.conn.execute(
        "SELECT DISTINCT date FROM indicators WHERE date BETWEEN ? AND ? "
        "ORDER BY date DESC LIMIT 2", (start, trade_date))]
    selected = dates[0] if dates else trade_date
    indicators = store.load_indicators(start=dates[-1] if dates else start, end=selected)
    bars = store.load_bars(start=selected, end=selected, columns=SIGNAL_BAR_COLUMNS)
    if dates and bars.empty and store.conn.execute(
        "SELECT 1 FROM bars WHERE date BETWEEN ? AND ? LIMIT 1", (start, trade_date)
    ).fetchone():
        raise ValueError(f"{selected} 在本地行情里没有数据，无法筛选（先跑 update/backfill）")
    return bars, indicators


def _split_rules(raw: Optional[str]) -> Optional[List[str]]:
    if not raw:
        return None
    return [part for part in str(raw).replace(" ", "").split(",") if part]


def _resolve_flags(raw: Optional[str]) -> List[str]:
    """把 ``macd_golden,kdj_golden`` 或 ``s_macd_golden`` 解析成缓存里的标记列名。"""
    flags: List[str] = []
    for name in _split_rules(raw) or []:
        key = str(name).strip()
        column = PRIMARY_SIGNAL_ALIASES.get(key) or (
            key if key in PRIMARY_SIGNAL_ALIASES.values() else f"s_{key}"
        )
        if column not in PRIMARY_SIGNAL_ALIASES.values() and not column.startswith("s_"):
            raise ValueError(f"未知信号：{name!r}")
        if column not in flags:
            flags.append(column)
    return flags


def cmd_hits(cfg: Config, args: argparse.Namespace) -> int:
    """查每日信号缓存（daily_signals）——不联网、不重算，秒回。

    * 默认：看最近一个交易日的"四类主信号"名单（放量 / MACD 金叉 / KDJ 金叉 / BOLL 下轨突破）；
    * ``--secid 600519 --days 30``：看单只股票最近 30 个自然日的每日信号；
    * ``--only macd_golden,kdj_golden``：只看同时命中这些信号的股票；
    * ``--date 2026-10-13``：指定某一天。
    """
    store = open_store(cfg)
    days = int(getattr(args, "days", 30) or 30)
    date = getattr(args, "date", None)
    secid_arg = getattr(args, "secid", None)
    secids: Optional[List[str]] = None
    if secid_arg:
        code = str(secid_arg).strip()
        if "." in code:  # 已经是 1.600519 这种内部写法
            secids = [code]
        else:
            row = store.conn.execute("SELECT secid FROM symbols WHERE code = ?", (code,)).fetchone()
            if row is None:
                log.error("股票代码 %s 不在本地股票列表里", code)
                store.close()
                return 1
            secids = [row["secid"]]

    if date:
        start = end = str(date)
    elif secids:
        end = store.latest_signal_date() or tz_today()
        start = shift(end, -days)
    else:
        latest = store.latest_signal_date()
        if not latest:
            log.error("还没有每日信号缓存：先跑 `python3 -m emscan run`（或 scan + signals）")
            store.close()
            return 1
        start = end = latest

    only = _resolve_flags(getattr(args, "only", None))
    any_of: Optional[List[str]] = None
    if not secids and not only:
        # 默认视角：四个主信号里"任一命中"
        any_of = list(PRIMARY_SIGNAL_ALIASES.values())

    frame = store.load_daily_signals(
        start=start,
        end=end,
        secids=secids,
        only=only or None,
        any_of=any_of,
        min_count=int(getattr(args, "min_signals", 0) or 0),
        join_symbols=True,
        limit=int(getattr(args, "limit", 500) or 500),
    )
    if only and "s_box_range" in only and not frame.empty:
        frame = frame[frame["box_rule_version"] == "volume_breakout_v1"]
    # 行业列（同步过板块归属才有）：跑命令时能直接看出"这批票集中在哪些行业"
    industry_label, industry = industry_map(store, cfg)
    store.close()
    if frame.empty:
        print(f"（{start} ~ {end} 没有命中任何信号）")
        return 0

    columns = HITS_COLUMNS
    labels = HITS_LABELS
    if industry_label:
        frame["industry"] = frame["secid"].astype(str).map(industry).fillna("")
        columns = tuple(list(columns[:3]) + ["industry"] + list(columns[3:]))
        labels = dict(labels)
        labels["industry"] = industry_label
    frame["amount_yi"] = pd.to_numeric(frame.get("amount"), errors="coerce") / 1e8
    if "signals" in frame.columns:
        frame["signals"] = frame["signals"].fillna("")
    selected = [] if secids else (only or any_of or [])
    rule_text = "、".join(FLAG_LABELS.get(flag, flag) for flag in selected)
    summary = f"每日信号缓存 | {start} ~ {end}"
    if secid_arg:
        summary += f" | {secid_arg}"
    summary += f"\n共 {len(frame)} 行"
    if rule_text:
        prefix = "任一命中" if any_of else "同时命中"
        summary += f"；筛选条件：{prefix} {rule_text}"
    table = render_table(frame, columns=columns, float_formats=HITS_FORMATS, labels=labels)
    print(f"{summary}\n\n{table}")

    out = getattr(args, "out", None)
    if out:
        path = Path(out)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(frame.to_csv(index=False), encoding="utf-8-sig")
        print(f"已写出：{path}")
    return 0


# --------------------------------------------------------------------------- 每日入口
def cmd_run(cfg: Config, args: argparse.Namespace) -> int:
    from .request_cache import daily_lock

    with daily_lock(cfg.path("store.path")) as acquired:
        if not acquired:
            log.info("同一行情库已有盘后 run 在执行，本次不重复发请求")
            return 0
        return _run_locked(cfg, args)


def _run_locked(cfg: Config, args: argparse.Namespace) -> int:
    from .readiness import code_version

    day = tz_today()
    with open_store(cfg) as store:
        generation = store.record_run("run_started", trade_date=day,
                                      params={"code_version": code_version()})
    rc = 1
    try:
        rc = _daily_pipeline(cfg, args)
        return rc
    finally:
        with open_store(cfg) as store:
            store.record_run("run_finished", trade_date=day,
                             params={"generation": generation, "exit_code": rc,
                                     "code_version": code_version()})
            if (store.path.parent / "limit-board-source" / (day + ".json")).is_file():
                try:
                    from .limit_board import materialize as materialize_limit_board

                    materialize_limit_board(store, day)
                except Exception:
                    log.exception("连板追踪归档失败")
            if store.latest_date() == day:
                try:
                    from .market_mainline import materialize

                    materialize(store, day)
                except Exception:
                    log.exception("市场主线归档失败")
                if rc == 0:
                    try:
                        from .opportunity_archive import materialize as materialize_opportunities

                        materialize_opportunities(store, day)
                    except Exception:
                        log.exception("个人机会准备归档失败")


@measured("daily_pipeline")
def _daily_pipeline(cfg: Config, args: argparse.Namespace) -> int:
    """服务器上的唯一入口：自愈同步 + 放量扫描 + 指标信号 + 报告/推送。"""
    store = open_store(cfg)
    client = MairuiClient.from_config(cfg)
    started = time.time()
    stats = SyncStats()
    try:
        start, end = _window(cfg, args)
        known_closed = set()
        expected = resolve_trade_days(
            client, start, end, cfg, store=store, known_closed=known_closed
        )
        if end in known_closed and not getattr(args, "force", False):
            log.info("%s 已由完整年度交易日历确认为休市，跳过日更", end)
            return 0
        secids = sync_universe(store, client, cfg, stats)
        sync_float_shares(store, client, cfg, stats, secids, limit=_limit(args, cfg))
        # 先落当日行情：它是最权威的"今天"（收盘后的快照），也能把今天从缺口里消掉，
        # 避免随后为了补"今天"给全市场各发一次 K 线请求。
        trade_date = sync_spot(
            store, client, cfg, stats, secids, force=getattr(args, "force", False)
        )
        bars_expected = (
            _minus_unpublished_today(cfg, expected, "bars") if not trade_date else list(expected)
        )
        sync_bars(
            store,
            client,
            cfg,
            stats,
            secids,
            bars_expected,
            use_cache=not getattr(args, "force", False),
            max_symbols=_limit(args, cfg),
            full_beg=_history_start(cfg),
            progress=_progress("日线"),
        )
        if trade_date and not _limit(args, cfg):
            from .benchmarks import sync_benchmarks
            from .history import fill_history

            try:
                sync_benchmarks(
                    store,
                    client,
                    shift(trade_date, -45),
                    trade_date,
                    incremental=not getattr(args, "force", False),
                )
            except Exception as exc:
                log.warning("基准指数同步暂缓（%s），继续个股盘后任务", type(exc).__name__)

            history_limit = int(cfg.get("sync.history_refresh_limit", 24))
            if history_limit > 0:
                try:
                    failed = fill_history(store, client, cfg, limit=history_limit, cooldown_days=7)
                    if failed:
                        log.warning("长窗口日线回补失败 %s 只，下次继续", failed)
                except Exception as exc:
                    log.warning("长窗口日线回补暂缓：%s", exc)
            else:
                log.info("长窗口日线回补已暂停，本次继续收盘任务")
        if _indicators_due(cfg, args, expected, trade_date):
            sync_indicators(
                store,
                client,
                cfg,
                stats,
                secids,
                _minus_unpublished_today(cfg, expected, "indicators"),
                indicator_kinds(cfg, args),
                max_symbols=_limit(args, cfg),
                progress=_progress("指标"),
            )
        # 行业/概念归属：源数据每周六更新，所以这里只在到期时拉一次（约 160 个请求）
        if bool(cfg.get("industry.enabled", True)):
            try:
                from .industry import sync_tags

                sync_tags(
                    store,
                    client,
                    cfg,
                    progress=_progress("板块"),
                )
            except Exception as exc:  # 板块只是锦上添花，失败不该拖垮当天的主流程
                log.warning("板块归属同步失败（不影响行情与信号）：%s", exc)
        _log_errors(stats)
        log.info("同步阶段完成：%s，耗时 %.1f 秒", stats.note(), time.time() - started)
        store.record_run(
            "run",
            trade_date=trade_date or stats.trade_date,
            symbols=len(secids),
            note=stats.note(),
        )
    finally:
        store.close()
        _close(client)

    if not stats.trade_date:
        log.info("今天没有可扫描的行情（%s），跳过扫描与信号", stats.skipped or "无当日数据")
        return 0
    return _post_sync(cfg, args, stats, 0)


def _post_sync(cfg: Config, args: argparse.Namespace, stats, rc: int = 0) -> int:
    """同步之后的步骤：扫描 → 箱体 → 十字星 → 指标信号 → 最后出总结。

    顺序很重要：总结读的是 ``daily_signals`` 缓存，而 MACD/KDJ/布林信号由
    ``cmd_signals`` 写入。总结如果先跑，就会生成"MACD/KDJ/布林 0 只"的假复盘，
    而且会被 ``daily_summary`` 缓存下来（网页随后有数据，总结却一直是 0）。
    """
    args.trade_date = stats.trade_date
    rc = cmd_scan(cfg, args)
    if bool(cfg.get("box.enabled", True)):
        try:
            rc = max(rc, cmd_box(cfg, args))
        except Exception as exc:  # 箱体筛选失败不影响放量/信号报告
            log.error("箱体筛选失败：%s", exc)
            log.debug("详细堆栈", exc_info=True)
    if bool(cfg.get("doji.enabled", True)):
        try:
            rc = max(rc, cmd_doji(cfg, args))
        except Exception as exc:
            log.error("十字星筛选失败：%s", exc)
            log.debug("详细堆栈", exc_info=True)
    # 指标信号必须先于总结：它负责把当天的 MACD/KDJ/布林标记写进缓存
    if _signals_enabled(cfg, args):
        try:
            rc = max(rc, cmd_signals(cfg, args))
        except Exception as exc:  # 信号失败不影响放量报告
            log.error("指标信号筛选失败：%s", exc)
            log.debug("详细堆栈", exc_info=True)
    if bool(cfg.get("summary.enabled", True)) and summary_is_due(cfg):
        try:
            args2 = argparse.Namespace(**vars(args))
            args2.api_key = None
            args2.force = bool(getattr(args, "force", False))
            args2.force_rule = False
            rc = max(rc, cmd_summary(cfg, args2))
        except Exception as exc:
            log.error("生成当日总结失败：%s", exc)
            log.debug("详细堆栈", exc_info=True)
    return rc


# --------------------------------------------------------------------------- 自检类命令
def cmd_demo(cfg: Config, args: argparse.Namespace) -> int:
    """合成行情自检：不联网也能跑通"落库 → 扫描 → 报告"整条链路。"""
    store_path = getattr(args, "store", None) or "data/demo.sqlite"
    path = Path(store_path)
    if not path.is_absolute():
        path = cfg.root / path
    store = Store(path).init_schema()
    info = synthesize(
        store,
        n_symbols=int(getattr(args, "symbols", 300)),
        days=int(getattr(args, "days", 220)),
        seed=int(getattr(args, "seed", 11)),
        end_date=getattr(args, "end_date", None),
    )
    log.info(
        "合成行情：%s 只股票 / %s 行 / 最后一个交易日 %s",
        info["symbols"],
        info["bars"],
        info["trade_date"],
    )
    result = scan(store.load_recent_bars(), store.symbols_df(), cfg, trade_date=info["trade_date"])
    print_console(result, cfg)
    files = write_files(result, cfg)
    for p in files:
        log.info("报告已写出：%s", p)

    hits = set(result.hits["secid"])
    targets = set(info["targets"])
    missed = sorted(targets - hits)
    extra = sorted(hits - targets)
    boundary = {
        "ST股": info["st_spike"],
        "新股(历史不足)": info["short_history_spike"],
        "当日停牌": info["suspended_spike"],
        "成交额过小": info["tiny_amount_spike"],
    }
    leaks = [f"{label}({secid})" for label, secid in boundary.items() if secid in hits]

    print()
    print("——— 合成数据自检 ———")
    print(f"注入真实放量 {len(targets)} 只，命中 {len(targets & hits)} 只，漏报 {len(missed)} 只")
    if missed:
        print(f"  漏报：{missed}")
    print(f"额外命中（正常波动触发）{len(extra)} 只")
    print(f"边界样本：{'全部按预期剔除' if not leaks else '未剔除 -> ' + ', '.join(leaks)}")
    store.close()
    return 0 if not missed and not leaks else 1


def cmd_check(cfg: Config, args: argparse.Namespace) -> int:
    print(
        f"配置文件：{cfg.source if cfg.source else '（使用内置默认值，可用 MAIRUI_LICENCE 环境变量）'}"
    )
    zone = describe()
    print(f"工作目录：{cfg.root}")
    print(
        f"时间：系统 {zone['system_time']} {zone['system_tz']}"
        f"（TZ={zone['system_tz_name']}，偏移 {zone['system_offset_hours']:+.1f} 小时）"
        f" · 本应用按东八区 {zone['app_time']}（{zone['app_zone']}"
        f"，偏移 {zone['app_offset_hours']:+.1f} 小时）"
    )
    print(
        f"      （同一时刻 UTC {zone['utc_now']}；"
        f"交易日/数据日期一律按东八区判断，与系统时区无关；要改时区用 EMSCAN_TZ）"
    )
    if abs(float(zone["system_offset_hours"]) - 8.0) > 0.01:
        print(
            f"      ⚠ 你的系统时区不是东八区（差 {8.0 - float(zone['system_offset_hours']):+.1f} 小时）："
            f"本应用不受影响，但你手工看 cron 日志/日期时注意换算"
        )
    licence = str(cfg.get("mairui.licence") or "")
    masked = f"{licence[:6]}…{licence[-4:]}" if len(licence) > 12 else ("已配置" if licence else "")
    print(
        f"数据源：麦蕊智数 {cfg.get('mairui.base_url')}"
        f"（证书：{masked or '未配置 → 设置 mairui.licence 或 MAIRUI_LICENCE'}）"
    )
    store = open_store(cfg)
    info = store.stats()
    print(f"行情库：{info['path']}（{info.get('size_mb')} MB）")
    print(
        f"  股票 {info['symbols']} 只 / 有行情 {info['symbols_with_bars']} 只 / "
        f"日线 {info['bars']} 行 / 交易日 {info['first_date']} ~ {info['last_date']}"
    )
    print(
        f"  技术指标 {info.get('indicator_rows', 0)} 行 / 覆盖 "
        f"{info.get('indicator_symbols', 0)} 只 / "
        f"{info.get('indicator_first_date')} ~ {info.get('indicator_last_date')}"
        f"（配置：{', '.join(cfg.get('indicators.kinds') or []) or '未开启'}）"
    )
    print(
        f"  每日信号缓存 {info.get('signal_rows', 0)} 行 / "
        f"{info.get('signal_days', 0)} 个交易日 / 最近 {info.get('signal_last_date')}"
        f"（查：python3 -m emscan hits）"
    )
    print(f"  参与扫描板块：{', '.join(cfg.get('universe.boards'))}")
    print(f"  自愈窗口：最近 {cfg.get('reconcile_calendar_days')} 个自然日")
    print(
        f"  快照取数：{cfg.get('mairui.spot_mode', 'auto')}"
        f"（多股一批 {cfg.get('mairui.multi_batch', 20)} 只；all=全市场接口，需 Pro/包年档）"
        f" · 限频 {cfg.get('mairui.rate_limit_per_min')} 次/分钟"
        f" · 并发 {MairuiClient.from_config(cfg).workers}（0=自动）"
    )
    print(
        f"  指标来源：{cfg.get('indicators.source', 'local')}"
        f"（local=本地按日线算，零接口请求；api=拉接口）"
        f" · 种类 {', '.join(cfg.get('indicators.kinds') or [])}"
    )
    _print_request_budget(cfg, info)
    print(f"  信号规则：{', '.join(normalize_rules(cfg.get('signals.rules')))}")
    print(f"  行业/概念归属：{describe_tags(store)}")
    tier_dates = store.tier_dates()
    if tier_dates:
        picks = store.load_tier_picks()
        print(
            f"  梯队回测：{len(tier_dates)} 个名单日 / {len(picks)} 条记录"
            f"（最近 {tier_dates[0]}，查：python3 -m emscan tiers）"
        )
    else:
        print(
            "  梯队回测：还没有名单（复盘生成后自动解析；老复盘补跑 python3 -m emscan tiers --sync）"
        )
    key = str(cfg.get("summary.api_key") or "")
    env_name = str(cfg.get("summary.api_key_env", "DEEPSEEK_API_KEY"))
    where = "环境变量/环境文件" if os.environ.get(env_name) else ("config.yaml" if key else "")
    print(
        f"  当日总结：模型 {cfg.get('summary.model')} · {summary_mode_text(cfg)} · "
        f"{summary_after(cfg)} 之后生成 · "
        f"密钥 {'已配置（' + where + '，长度 %d）' % len(key) if key else '未配置（会出规则版总结）'}"
    )
    store.close()

    if getattr(args, "probe", False):
        print("\n——— 联网探测（验证证书、接口与字段映射）———")
        client = MairuiClient.from_config(cfg)
        try:
            universe = client.fetch_universe()
            print(f"① 股票列表 OK：{len(universe)} 只，样例 {universe[:2]}")
            sample_secid = universe[0]["secid"] if universe else "1.600519"
            sample_secids = [row["secid"] for row in universe[:5]] or [sample_secid]
            print(f"② 当日快照（取数方式 {cfg.get('mairui.spot_mode', 'auto')}）：", end=" ")
            spot = client.fetch_spot(sample_secids)
            if spot:
                print(f"OK，{len(spot)} 条，行情日期 {spot_trade_date(spot)}")
            else:
                print("拿不到（检查证书档位/网络）")
            if spot:
                sample = spot[0]
                print(
                    "  样例：{secid} 收盘={close} 涨跌幅={pct_chg} 成交量={volume}(手) "
                    "成交额={amount} 换手率={turnover} 流通股本={float_shares}".format(**sample)
                )
                sample_secid = sample["secid"]
                rows = client.fetch_kline(
                    sample_secid, limit=5, float_shares=sample.get("float_shares")
                )
                print(f"③ 历史日线 OK：{sample_secid} 拿到 {len(rows)} 行（取最新 5 根）")
                for row in rows[-3:]:
                    print(
                        "  {date} 收={close} 量={volume}(手) 额={amount} "
                        "涨幅={pct_chg}% 换手={turnover}%".format(**row)
                    )
            for kind in indicator_kinds(cfg, args) or ["macd", "kdj", "boll"]:
                rows = client.fetch_indicator(sample_secid, kind, limit=3)
                print(f"④ 指标 {kind} OK：{sample_secid} 拿到 {len(rows)} 行；样例 {rows[-1:]}")
            year = tz_today()[:4]
            days = client.fetch_trade_calendar(year)
            print(f"⑤ 交易日历 OK：{year} 年 {len(days)} 个交易日，最后 3 个 {days[-3:]}")
        except Exception as exc:
            print(f"探测失败：{type(exc).__name__}: {exc}")
            return 1
        finally:
            _close(client)
    return 0


def _print_request_budget(cfg: Config, info: Dict[str, Any]) -> None:
    """按当前配置估一下"首次/每天要发多少请求、大概多久"，方便选证书档位。"""
    symbols = int(info.get("symbols") or 0) or 5400
    rate = float(cfg.get("mairui.rate_limit_per_min", 300) or 300)
    spot_mode = str(cfg.get("mairui.spot_mode", "auto")).lower()
    batch = max(1, int(cfg.get("mairui.multi_batch", 20) or 20))
    spot = 1 if spot_mode == "all" else max(1, (symbols + batch - 1) // batch)
    kinds = cfg.get("indicators.kinds") or []
    source = str(cfg.get("indicators.source", "local")).lower()
    indicators = symbols * len(kinds) if source == "api" else 0
    per_day = 1 + spot + indicators
    first = per_day + symbols  # 首次还要把历史日线拉一遍

    def minutes(count: int) -> str:
        value = count / max(1.0, rate)
        return f"{value:.0f} 分钟" if value < 90 else f"{value / 60:.1f} 小时"

    print(
        f"  请求预算：首次 ≈ {first} 次（约 {minutes(first)}）"
        f" · 每天 ≈ {per_day} 次（约 {minutes(per_day)}）"
        f" —— 按 {rate:g} 次/分钟算；改 mairui.rate_limit_per_min / indicators.source 都能提速"
    )


# --------------------------------------------------------------------------- 网页端
def cmd_web(cfg: Config, args: argparse.Namespace) -> int:
    """起网页端：四个查询按钮（放量 / MACD金叉 / KDJ金叉 / 布林下轨）+ 可排序表格。"""
    from .views import build_view_help  # 按钮口径只有一份（网页/复盘共用）
    from .web import serve  # 延迟导入：只有跑 web 命令才需要它

    host = getattr(args, "host", None) or cfg.get("web.host", "127.0.0.1")
    port = int(getattr(args, "port", None) or cfg.get("web.port", 8080))
    password = str(
        getattr(args, "password", None)
        or getattr(args, "token", None)  # --token 是旧名字，保留兼容
        or cfg.get("web.password", "")
        or ""
    )
    title = str(cfg.get("web.title", "A股日频信号"))
    limit = int(getattr(args, "limit", None) or cfg.get("web.limit", 300) or 300)
    session_days = int(cfg.get("web.session_days", 7) or 7)
    remember_sort = bool(cfg.get("web.remember_sort", True))
    update_times = str(cfg.get("web.update_times", "15:32,17:15") or "15:32,17:15")
    page_size = int(cfg.get("web.page_size", 20) or 20)
    vol_up_min_pct = float(cfg.get("scan.vol_up_min_pct", 3.0) or 3.0)

    store = open_store(cfg)
    if not store.latest_signal_date():
        log.warning("本地还没有每日信号缓存：网页能打开但会是空的，先跑 `python3 -m emscan run`")
    store.close()

    def factory() -> Store:
        # 每个请求开一个连接：SQLite WAL 支持并发读，cron 正在写也不影响看页面
        return open_store(cfg)

    from .auction import AuctionBookService
    from .trade_ticks import TradeTicksService

    book_client = MairuiClient.from_config(cfg) if password and cfg.get("mairui.licence") else None
    auction_service = (
        AuctionBookService(fetch=book_client.fetch_order_book) if book_client else None
    )
    ticks_service = TradeTicksService(fetch=book_client.fetch_trade_ticks) if book_client else None
    try:
        serve(
            factory,
            host=host,
            port=port,
            title=title,
            limit=limit,
            password=password,
            session_days=session_days,
            remember_sort=remember_sort,
            update_times=update_times,
            page_size=page_size,
            vol_up_min_pct=vol_up_min_pct,
            view_help=build_view_help(cfg),
            summary_after_cfg=summary_after(cfg),
            auction_service=auction_service,
            ticks_service=ticks_service,
            frontend_dist=cfg.root / "frontend" / "dist",
            backtest_cfg=cfg,  # 梯队回测页要用 backtest.*（入场价/持有期/默认天数）
        )
    except OSError as exc:
        log.error("端口 %s 起不来（%s）：换一个 --port，或先关掉占用的进程", port, exc)
        return 1
    finally:
        if book_client:
            book_client.close()
    return 0


# --------------------------------------------------------------------------- 入口
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="emscan", description="A股日频放量扫描 + 指标信号（数据源：麦蕊智数）"
    )
    parser.add_argument(
        "--config",
        help="配置文件路径，默认 ./config.yaml（也可以只用 MAIRUI_LICENCE 环境变量）",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="输出 DEBUG 日志")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("init", help="初始化行情库")

    p_universe = sub.add_parser("universe", help="只刷新股票列表")
    p_universe.add_argument("--limit", type=int, help="最多处理 N 只（试点）")

    p_backfill = sub.add_parser("backfill", help="回补日线（新股全历史 + 缺口续传）")
    p_backfill.add_argument("--limit", type=int, help="最多处理 N 只（试点）")
    p_backfill.add_argument("--start", help="起始日期 YYYY-MM-DD（默认全部历史）")

    p_sync = sub.add_parser("sync", help="只补数据：列表+日线+当日行情+指标（不出报告）")
    p_sync.add_argument("--limit", type=int, help="最多处理 N 只（试点）")
    p_sync.add_argument("--start", help="自愈窗口起始日期 YYYY-MM-DD")
    p_sync.add_argument("--days", type=int, help="自愈窗口自然日数（默认取配置）")
    p_sync.add_argument("--force", action="store_true", help="即使快照日期不是今天也落库")
    p_sync.add_argument(
        "--skip-indicators", dest="skip_indicators", action="store_true", help="本次不抓技术指标"
    )

    p_update = sub.add_parser("update", help="只更新当日行情 + 补近期日线缺口")
    p_update.add_argument("--force", action="store_true", help="即使快照日期不是今天也落库")
    p_update.add_argument("--limit", type=int, help="最多处理 N 只（试点）")
    p_update.add_argument("--start", help="自愈窗口起始日期 YYYY-MM-DD")
    p_update.add_argument("--days", type=int, help="自愈窗口自然日数")

    p_ind = sub.add_parser("indicators", help="补齐日频 MACD/KDJ/BOLL/MA 指标")
    p_ind.add_argument("--limit", type=int, help="最多处理 N 只（试点）")
    p_ind.add_argument("--start", help="起始日期 YYYY-MM-DD（默认全部历史）")
    p_ind.add_argument("--kinds", help="指标类型：macd,kdj,boll,ma")
    p_ind.add_argument(
        "--source",
        choices=["local", "api"],
        help="指标来源：local=本地按日线算（默认，零请求）；api=拉麦蕊接口",
    )

    p_box = sub.add_parser("box", help="筛放量突破历史箱体上沿的票")
    p_box.add_argument("--trade-date", dest="trade_date", help="交易日 YYYY-MM-DD（默认最新）")

    p_doji = sub.add_parser("doji", help="筛低位缩量十字星（超跌企稳观察）")
    p_doji.add_argument("--trade-date", dest="trade_date", help="交易日 YYYY-MM-DD（默认最新）")

    p_tag = sub.add_parser("industry", help="同步行业/概念归属（复盘里的行业维度靠它）")
    p_tag.add_argument("--force", action="store_true", help="没到刷新周期也重新拉")
    p_tag.add_argument(
        "--kinds",
        help="要同步的类别：sw(申万一级),sw2(申万二级),hangye(证监会行业),gn(概念板块),"
        "chgn(热门概念),diyu(地域)",
    )

    p_tier = sub.add_parser("tiers", help="复盘梯队（第一/第二梯队）跟踪回测")
    p_tier.add_argument(
        "--sync", action="store_true", help="先从历史复盘正文里解析梯队名单，再出报表"
    )
    p_tier.add_argument("--force", action="store_true", help="解析时覆盖已有名单（手工加的不动）")
    p_tier.add_argument("--days", type=int, help="只看最近 N 个名单日（默认 backtest.days）")
    p_tier.add_argument("--json", action="store_true", help="输出 JSON（给脚本/看板用）")
    p_tier.add_argument("--out", help="把明细另存为 CSV（utf-8-sig）")

    p_sum = sub.add_parser("summary", help="生成当日复盘总结（DeepSeek 或规则版）")
    p_sum.add_argument("--trade-date", dest="trade_date", help="交易日 YYYY-MM-DD（默认最新）")
    p_sum.add_argument(
        "--api-key", dest="api_key", help="DeepSeek 密钥（也可用 DEEPSEEK_API_KEY 环境变量）"
    )
    p_sum.add_argument("--force", action="store_true", help="已存在也重新生成")
    p_sum.add_argument(
        "--force-rule", dest="force_rule", action="store_true", help="没到时间也生成（规则版）"
    )

    p_scan = sub.add_parser("scan", help="用本地数据扫描放量（可回看历史某天）")
    p_scan.add_argument("--trade-date", dest="trade_date", help="要扫描的交易日 YYYY-MM-DD")

    p_sig = sub.add_parser("signals", help="筛指标信号（金叉 / 布林下轨 / 死叉 …）")
    p_sig.add_argument("--trade-date", dest="trade_date", help="交易日 YYYY-MM-DD")
    p_sig.add_argument("--rules", help="规则名逗号分隔，如 macd_golden,kdj_golden,boll_lower")

    p_hits = sub.add_parser(
        "hits", help="查每日信号缓存：四个主信号(放量/MACD金叉/KDJ金叉/BOLL下轨突破)"
    )
    p_hits.add_argument("--date", help="指定交易日 YYYY-MM-DD（默认最近一天）")
    p_hits.add_argument("--secid", help="只看某只股票：600519 或 1.600519")
    p_hits.add_argument("--days", type=int, default=30, help="配合 --secid：回看多少个自然日")
    p_hits.add_argument(
        "--only",
        help="必须同时命中的信号，逗号分隔：vol_spike,macd_golden,kdj_golden,boll_break_lower",
    )
    p_hits.add_argument(
        "--min-signals", dest="min_signals", type=int, default=0, help="至少命中几个信号"
    )
    p_hits.add_argument("--limit", type=int, default=500, help="最多返回多少行")
    p_hits.add_argument("--out", help="把结果另存为 CSV（utf-8-sig）")

    p_run = sub.add_parser("run", help="每天跑这一条：自愈同步 + 放量扫描 + 指标信号 + 报告/推送")
    p_run.add_argument("--force", action="store_true", help="即使快照日期不是今天也处理")
    p_run.add_argument("--limit", type=int, help="最多处理 N 只（首跑试点）")
    p_run.add_argument("--start", help="自愈窗口起始日期 YYYY-MM-DD")
    p_run.add_argument("--days", type=int, help="自愈窗口自然日数")
    p_run.add_argument(
        "--skip-indicators", dest="skip_indicators", action="store_true", help="本次不抓技术指标"
    )
    p_run.add_argument(
        "--skip-signals", dest="skip_signals", action="store_true", help="本次不做指标信号筛选"
    )

    p_demo = sub.add_parser("demo", help="合成行情自检，不联网跑通全链路")
    p_demo.add_argument("--symbols", type=int, default=300, help="合成股票数量")
    p_demo.add_argument("--days", type=int, default=220, help="合成交易日数")
    p_demo.add_argument("--seed", type=int, default=11)
    p_demo.add_argument("--store", help="演示用行情库路径（默认 data/demo.sqlite）")
    p_demo.add_argument("--end-date", dest="end_date", help="最后一个交易日 YYYY-MM-DD")

    p_check = sub.add_parser("check", help="自检：配置/行情库/指标；--probe 联网验证接口")
    p_check.add_argument("--probe", action="store_true", help="调用真实接口验证证书与字段映射")
    p_check.add_argument("--kinds", help="探测哪些指标：macd,kdj,boll,ma")

    p_web = sub.add_parser("web", help="启动网页端：四个主信号查询 + 可排序表格（代码跳雪球）")
    p_web.add_argument("--host", help="监听地址，默认 127.0.0.1（只本机）；对外用 0.0.0.0")
    p_web.add_argument("--port", type=int, help="端口，默认 8080")
    p_web.add_argument(
        "--password",
        help="访问口令：浏览器首次访问跳登录页，登录后 Cookie 记住若干天（也可用 EMSCAN_WEB_PASSWORD）",
    )
    p_web.add_argument("--token", dest="token", help="（已废弃，等同 --password）")
    p_web.add_argument("--limit", type=int, help="单页最多显示多少行，默认 300")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    ensure_env_tz()
    parser = build_parser()
    args = parser.parse_args(argv)
    for flag in ("skip_indicators", "skip_signals"):
        if not hasattr(args, flag):
            setattr(args, flag, False)
    cfg = Config.load(args.config)
    cfg.ensure_dirs()
    setup_logging(cfg, verbose=args.verbose)
    log.debug("东八区今天 = %s", tz_today())

    handlers = {
        "init": cmd_init,
        "universe": cmd_universe,
        "backfill": cmd_backfill,
        "sync": cmd_sync,
        "update": cmd_update,
        "indicators": cmd_indicators,
        "scan": cmd_scan,
        "box": cmd_box,
        "doji": cmd_doji,
        "industry": cmd_industry,
        "tiers": cmd_tiers,
        "summary": cmd_summary,
        "signals": cmd_signals,
        "hits": cmd_hits,
        "run": cmd_run,
        "demo": cmd_demo,
        "check": cmd_check,
        "web": cmd_web,
    }
    handler = handlers[args.command]
    try:
        return int(handler(cfg, args))
    except KeyboardInterrupt:
        log.warning("被中断")
        return 130
    except MairuiError as exc:
        log.error("接口/证书问题：%s", exc)
        log.error(
            "排错顺序：① mairui.licence 是否已配置且未过期（可在 "
            "https://www.mairui.club/hsdata 的 Playground 试调）；② 机器能否访问 "
            "api.mairuiapi.com（需要代理就用 https_proxy / no_proxy）；"
            "③ 按自己的证书档位调 mairui.rate_limit_per_min，并适当调小 workers、调大 timeout。"
        )
        log.debug("详细堆栈", exc_info=True)
        return 1
    except Exception as exc:
        log.exception("执行 %s 失败：%s", args.command, exc)
        return 1
