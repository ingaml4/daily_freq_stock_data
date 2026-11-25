"""配置加载：默认值 + config.yaml 深合并，并提供点号取值与路径解析。"""

from __future__ import annotations

import copy
import logging
import os
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml

log = logging.getLogger("emscan")

DEFAULTS: Dict[str, Any] = {
    "store": {
        "path": "data/market.sqlite",
        "reports_dir": "data/reports",
        "logs_dir": "logs",
    },
    "mairui": {
        # 麦蕊智数证书（licence）：https://www.mairui.club 免费领取；
        # 也可用环境变量 MAIRUI_LICENCE / EMSCAN_LICENCE 覆盖，避免把证书写进仓库
        "licence": "",
        "base_url": "https://api.mairuiapi.com",
        # 并发线程数：0=按限频自动推算（推荐）；手动填也别超过"每分钟次数/60 × 单个请求耗时"太多
        "workers": 0,
        "timeout": 15.0,
        "retries": 3,
        "sleep": 0.05,
        # 证书限流（次/分钟）：按文档填 300（基础）/1000（包月）/3000（包年）/6000（钻石）
        "rate_limit_per_min": 300,
        # 快照取数方式：
        #   auto（默认）= 多股(≤20 只/次) → 逐只；不试全市场接口（那个要 Pro/包年档）
        #   all = hsrl/real/all 一次拿全市场（仅证书含"全市场"权限时可用）
        "spot_mode": "auto",
        # 多股快照一次最多 20 只（接口上限）
        "multi_batch": 20,
        # 日线参数：d=日线；除权方式 n=不复权 f=前复权 b=后复权 fr/br=等比
        "kline_level": "d",
        "kline_adjust": "f",
        # 回补时每批处理多少只股票：批越大越快，但内存占用越高（400 只 ≈ 30 万行 ≈ 150MB）
        "backfill_batch": 400,
        # 没有流通股本时，是否逐只抓《股票基础信息》补 fv（首次全市场会多花十几分钟）
        "fetch_instrument": False,
    },
    "universe": {
        "boards": ["sh_main", "sh_star", "sz_main", "sz_gem"],
        "exclude_st": True,
        "exclude_suspended_today": True,
        "min_bars": 25,
    },
    # 自愈同步：脚本自己判断"缺了什么"，窗口决定往前比对多少天
    "reconcile_calendar_days": 45,
    "sync": {
        # 首次回补只回补这个日期之后的日线（留空则用下面的 history_years）
        "history_start": "",
        # 回补几年历史（默认 3 年：MA60/BOLL/量能基准都够；0=从头全量，很慢）
        "history_years": 3,
        # 单次运行最多处理多少只股票（0=不限）。限流小或想快速收敛时可设 800
        "max_symbols_per_run": 0,
        "history_refresh_limit": 24,
    },
    "scan": {
        "windows": [5, 10, 20, 60],
        "baseline_window": 60,
        "min_amount": 50_000_000,
        "min_turnover": 0.5,
        "vol_ratio_5_min": 2.0,
        "vol_ratio_20_min": 1.5,
        "z_min": 3.0,
        # 网页"放量大涨"按钮的涨幅门槛（%）：只展示放量且当日涨幅达标的，放量下跌不显示
        "vol_up_min_pct": 3.0,
        "min_valid_in_window": 2,
        # 扫描时需要读回多少个自然日的行情：60 个交易日基准 ≈ 90 自然日，
        # 留出春节/国庆等长假冗余，140 足够，且能显著降低内存占用
        "lookback_calendar_days": 140,
        "top_n": 50,
    },
    "report": {
        "formats": ["console", "csv", "xlsx"],
        "title": "A股日频放量扫描",
    },
    "indicators": {
        "enabled": True,
        "kinds": ["macd", "kdj", "boll", "ma"],
        # 指标来源：local=本地按日线算（默认，零接口请求、毫秒级、可随时重算）
        #           api  =拉麦蕊指标接口（口径以券商为准，但每天 股票数×种类 次请求）
        "source": "local",
        # 本地计算时，一次处理多少只股票（控制内存；2G 内存保持 300~500）
        "local_chunk": 400,
        # 本地计算时，每天都重算最近几个交易日（判金叉/触轨只用得到今天和昨天）
        "local_days": 5,
        # 日更时只取最近 N 条（0=全部历史）
        "limit": 10,
        # 当日指标几点发布：麦蕊标注日线指标 15:35 更新。早于这个时间运行就跳过当天
        # （否则会为全市场白跑一遍请求），当天稍后/第二天再补。
        "publish_time": "15:35",
    },
    "signals": {
        "enabled": True,
        "title": "A股日频指标信号",
        "match": "any",
        # 默认只报"四个主信号"里的三个指标信号（放量由 scan 负责）：
        # MACD 金叉 / KDJ 金叉 / BOLL 下轨突破
        "rules": ["macd_golden", "kdj_golden", "boll_break_lower"],
        "min_amount": 0,
        "lookback_calendar_days": 30,
        "top_n": 200,
        # 当天指标还没发布时，是否允许退回用最近一个交易日出报告（默认允许，日志会写明）
        "require_trade_date": False,
    },
    # 行业 / 概念归属（麦蕊《指数、行业、概念》：复盘里的"行业维度"靠它）
    "industry": {
        "enabled": True,
        # sw=申万一级(31) sw2=申万二级(131) hangye=证监会行业 gn=概念板块 chgn=热门概念 diyu=地域
        "kinds": ["sw", "sw2"],
        # 源数据每周六更新：距上次同步满 N 天才刷新（0=每次 run 都刷）
        "refresh_days": 7,
        # 每个按钮"行业分布"里最多列几个行业（0=全部）
        "top_industries": 0,
    },
    # 复盘梯队名单（第一/第二梯队）与跟踪回测
    "tiers": {
        # 喂给 AI 的名单规模上限（提示词里会写明，解析时也按它兜底）
        "max_tier1": 8,
        "max_tier2": 15,
    },
    "backtest": {
        # next_open=T+1 开盘买入（默认，复盘收盘后才生成，实盘只能次日买）；close=T 日收盘买入
        "entry": "next_open",
        "horizons": [1, 5, 10, 20],  # 交易日
        "days": 90,  # 页面上默认看最近多少个名单日
    },
    # 历史箱体整理 + 当日放量收盘突破——判定口径见 emscan/box.py 顶部注释
    "box": {
        "enabled": True,
        "window": 40,  # 突破日前回看多少个市场交易日（40 ≈ 2 个月）
        "min_width": 0.06,  # 箱体相对高度下限（(箱顶-箱底)/箱底）
        "max_width": 0.35,  # 上限（太宽就不是箱体了）
        "max_net_chg": 0.12,  # 窗口内净涨跌幅绝对值上限（超过就是在趋势里）
        "max_ma_gap": 0.04,  # |MA5-MA20|/MA20 上限（均线缠绕）
        "min_avg_turnover": 1.0,  # 日均换手率下限（%）——太低没法进出
        "max_avg_turnover": 15.0,  # 上限（%）——太高是妖股博弈
        "max_turnover_cv": 1.0,  # 换手率变异系数上限（越小越"健康稳定"）
        "min_avg_amplitude": 2.0,  # 日均振幅下限（%）——太小做不出差价
        "max_avg_amplitude": 9.0,  # 上限（%）
        "max_extreme_days": 2,  # 窗口内接近板块涨跌幅上限的天数上限
        "min_amount": 30_000_000,  # 当日成交额下限（元）
        "min_valid_days": 35,  # 窗口内有效交易日下限（停牌剔除）
        "top_n": 100,
    },
    # 底部反转信号（评分制，口径见 emscan/doji.py:compute_reversal_features）
    "reversal": {
        "min_score": 40.0,  # 分数过线才算反转信号
        "drawdown_window": 120,  # 参考「前高」的窗口（交易日）
        "max_drawdown_from_high": -0.15,  # 距前高回撤 >=15% 视为处于底部区域
        "max_pos60": 0.35,  # 或 60 日区间位置 <= 0.35
        "min_drop20": 0.15,  # 或 20 日跌幅 >= 15%（短期超跌）
        "surge_vol_ratio": 1.8,  # 底部放量大涨：量 >= 1.8 倍
        "surge_pct_chg": 4.0,  # 且涨幅 >= 4%
        "shrink_ratio": 0.6,  # 缩量止跌：量 <= 0.6 倍
        "shrink_window": 5,
        "min_amount": 15_000_000,
    },
    # 低位缩量十字星（旧硬阈值口径，保留但网页按钮已换成"反转信号"）
    "doji": {
        "enabled": True,
        # 形态默认不强制：require_shape=false 时不看十字星形状（只看缩量止跌）
        "require_shape": False,
        "body_ratio": 0.015,  # 小实体：|收-开|/前收 <= 1.5%
        "lower_shadow_ratio": 0.01,  # 或有明显下影线（>=1%）
        "drawdown_window": 120,  # 回撤参考窗口（交易日）
        "use_range_position": False,  # 是否再叠加"区间位置"条件
        "position_window": 60,
        "max_position": 0.30,
        "min_pct_chg": -1.5,  # 止跌：当日涨跌幅 >= -1.5%
        "max_pct_chg": 3.0,  # 但大涨不算（>3% 视作启动）
        "close_off_low_ratio": 0.35,  # 收盘在当日振幅的位置 >= 0.35
        "max_drawdown_from_high": -0.20,  # 或：距窗口高点回撤 >= 20%
        "shrink_window": 5,  # 缩量对比的前 N 日均量
        "shrink_ratio": 0.6,  # 当日量 <= 均量 * 0.6
        "max_turnover": 5.0,  # 换手率上限（%）——地量通常换手低
        "min_amount": 20_000_000,  # 成交额下限（元）
        "min_bars": 45,  # 至少要有 45 根K线（窗口 60 天要有数据才能判低位）
        "top_n": 100,
    },
    # 收盘后复盘总结（网页"下载当日总结"）
    "summary": {
        "enabled": True,
        # 只在当天几点之后生成（避开 15:32 那次数据不全的运行）
        "only_after": "17:00",
        # DeepSeek 密钥入口：优先环境变量 DEEPSEEK_API_KEY，其次这里
        "api_key": "",
        "api_key_env": "DEEPSEEK_API_KEY",
        "base_url": "https://api.deepseek.com",
        "model": "deepseek-flash",  # 或 deepseek-v4-pro（更强）；旧名 deepseek-chat 已过时
        "temperature": 0.3,  # 思考模式下不生效（官方文档），只有关掉思考才用它控制发散度
        # 生成上限，官方允许 1~393216；**思考 token 也算在里面**。填 0 = 用官方默认
        "max_tokens": 32000,
        # 复盘是综合判断（跨按钮找主线、辨消息面共振），默认开思考
        "thinking": True,  # 想更省/更快就设 false（等价于 reasoning_effort: none）
        "reasoning_effort": "high",  # none / low / high / max（none=关思考；max 预算更大、更慢）
        "timeout": 240,  # 思考模式更慢；非流式一次回完，给足读超时
        # 每个按钮给 AI 看多少只：0 = 全部命中（不抽样，推荐）；填正数则只给前 N 只（省 token）
        "top_symbols": 0,
        # true = 连"全市场简表"（缓存里所有股票的涨跌幅/成交额/换手/量比/命中标记）也喂给 AI
        # （上下文 1M，塞得下；prompt 会大很多，一般不需要）
        "include_universe": False,
        # 指标信号没写进当日缓存时先不出总结（避免"网页有数据、总结却是 0 只"），
        # 手动生成可加 --force 绕过
        "require_indicators": True,
    },
    "web": {
        # 网页端：python3 -m emscan web
        "host": "127.0.0.1",  # 只本机可访问；要对外就改 0.0.0.0（记得配 token / 反代认证）
        "port": 8080,
        "title": "A股日频信号",
        "limit": 500,  # 服务端一次最多发多少行（前端再分页）
        # 访问口令：设置后浏览器首次访问会跳登录页（Cookie 记住若干天），
        # 脚本/接口也可用 HTTP Basic（curl -u ":$口令"）。留空=开放访问（只适合本机）。
        "password": "",
        "password_env": "EMSCAN_WEB_PASSWORD",
        "session_days": 7,
        # 排序是纯前端的（不进 URL）；这个开关控制"是否用浏览器本地存储记住上次排序列"
        "remember_sort": True,
        # 页面上"数据几点更新"的提示（跟 install_services.sh --daily-times 保持一致）
        "update_times": "15:32,17:15",
        # 表格默认每页多少行（网页上还能随时点 10/20/50/100 切换）
        "page_size": 20,
    },
    "notify": {
        "enabled": False,
        "webhook": {"type": "feishu", "url": ""},
        "email": {
            "enabled": False,
            "host": "",
            "port": 465,
            "ssl": True,
            "user": "",
            "password_env": "EMSCAN_SMTP_PASSWORD",
            "sender": "",
            "recipients": [],
        },
        "max_items": 20,
    },
}


def deep_merge(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    """把 override 合并进 base（递归覆盖，返回新对象）。"""
    out = copy.deepcopy(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = deep_merge(out[key], value)
        else:
            out[key] = copy.deepcopy(value)
    return out


# 手动运行 CLI 时也要能读到的"环境文件"（systemd 只会给自己的 service 读 EnvironmentFile）
ENV_FILE_CANDIDATES = (
    "EMSCAN_ENV_FILE",  # 显式指定
    ".env",  # 项目目录里的 .env
    "/etc/emscan/emscan.env",  # 安装脚本生成的那个
    "~/.config/emscan/emscan.env",
)


def load_env_files(paths=None) -> List[str]:
    """按顺序把环境文件里的 KEY=VALUE 注入进程环境（**不覆盖**已存在的变量）。

    这样 `python3 -m emscan summary` 和 systemd 里的 service 拿到同一套密钥/配置。
    """
    loaded: List[str] = []
    for item in paths or ENV_FILE_CANDIDATES:
        raw = os.environ.get(item, "") if item.startswith("EMSCAN_ENV_FILE") else item
        if not raw:
            continue
        path = Path(os.path.expanduser(raw))
        if not path.is_absolute():
            path = Path.cwd() / path
        if not path.is_file():
            continue
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError as exc:
            log.debug("读取环境文件 %s 失败：%s", path, exc)
            continue
        added = 0
        for line in lines:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            key = key.strip()
            if key.startswith("export "):
                key = key[len("export ") :].strip()
            value = value.strip().strip("'\"")
            if not key or key in os.environ:
                continue
            os.environ[key] = value
            added += 1
        loaded.append(str(path))
        if added:
            log.debug("从 %s 载入 %s 个环境变量", path, added)
    return loaded


class Config:
    """配置访问器。

    支持 ``cfg.get("scan.min_amount")`` 点号取值，以及 ``cfg.path("store.path")``
    返回基于配置文件目录解析后的绝对路径。
    """

    def __init__(self, data: Dict[str, Any], root: Path, source: Optional[Path] = None):
        self._data = data
        self.root = Path(root)
        self.source = source

    # ------------------------------------------------------------------ 加载
    @classmethod
    def load(cls, path: Optional[str] = None) -> "Config":
        load_env_files()
        candidate = Path(path).expanduser().resolve() if path else Path.cwd() / "config.yaml"
        user: Dict[str, Any] = {}
        source: Optional[Path] = None
        if candidate.exists():
            with open(candidate, "r", encoding="utf-8") as fh:
                user = yaml.safe_load(fh) or {}
            source = candidate
        data = deep_merge(DEFAULTS, user)
        root = candidate.parent if candidate.exists() else Path.cwd()
        # 允许用环境变量覆盖行情库位置，便于在别的机器/容器里跑
        env_store = os.environ.get("EMSCAN_STORE_PATH")
        if env_store:
            data["store"]["path"] = env_store
        for env_key, section, key in (
            ("EMSCAN_MAIRUI_WORKERS", "mairui", "workers"),
            ("EMSCAN_BACKFILL_BATCH", "mairui", "backfill_batch"),
            ("EMSCAN_HISTORY_REFRESH_LIMIT", "sync", "history_refresh_limit"),
        ):
            value = os.environ.get(env_key)
            if value not in (None, ""):
                data[section][key] = int(value)
        # 证书（licence）优先读环境变量：避免把证书写进仓库/镜像
        env_licence = os.environ.get("MAIRUI_LICENCE") or os.environ.get("EMSCAN_LICENCE")
        if env_licence:
            data["mairui"]["licence"] = env_licence
        # 网页端的监听/口令也支持环境变量（systemd EnvironmentFile 里放这些最方便）
        env_summary = os.environ.get("DEEPSEEK_API_KEY")
        if env_summary:
            data["summary"]["api_key"] = env_summary
        env_web = {
            "EMSCAN_WEB_HOST": "host",
            "EMSCAN_WEB_PORT": "port",
            "EMSCAN_WEB_PASSWORD": "password",
            "EMSCAN_WEB_TOKEN": "password",  # 旧名字，兼容已有部署
            "EMSCAN_UPDATE_TIMES": "update_times",
        }
        for env_key, cfg_key in env_web.items():
            value = os.environ.get(env_key)
            if value:
                data["web"][cfg_key] = int(value) if cfg_key == "port" else value
        return cls(data, root=root, source=source)

    # ------------------------------------------------------------------ 取值
    def get(self, dotted: str, default: Any = None) -> Any:
        node: Any = self._data
        for part in dotted.split("."):
            if not isinstance(node, dict) or part not in node:
                return default
            node = node[part]
        return node

    def __getitem__(self, key: str) -> Any:
        return self._data[key]

    def as_dict(self) -> Dict[str, Any]:
        return copy.deepcopy(self._data)

    # ------------------------------------------------------------------ 路径
    def path(self, dotted: str, default: Optional[str] = None) -> Path:
        raw = self.get(dotted, default)
        if raw is None:
            raise KeyError(f"配置项 {dotted} 不存在且没有默认值")
        p = Path(str(raw)).expanduser()
        return p if p.is_absolute() else (self.root / p)

    def ensure_dirs(self) -> None:
        for key in ("store.path", "store.reports_dir", "store.logs_dir"):
            target = self.path(key)
            (target if target.suffix == "" else target.parent).mkdir(parents=True, exist_ok=True)
