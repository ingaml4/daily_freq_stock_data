"""低位缩量十字星测试。"""

import pandas as pd
import pytest
from helpers import bar, make_cfg, trading_dates

from emscan import doji
from emscan.doji import DOJI_BAR_COLUMNS, compute_doji_features, compute_reversal_features
from emscan.store import Store
from emscan.cli import main, open_store


def _market(last_body=0.0005, last_vol=40000.0, last_low_f=0.98, trend=-0.15, last_pct=0.0):
    dates = trading_dates(125, end="2026-10-13")
    rows = []
    for i, d in enumerate(dates[:-1]):
        c = 30.0 + trend * i
        it = bar("1.600001", d, 100000.0, close=c)
        it.update(open=c * 1.002, high=c * 1.01, low=c * 0.99, turnover=2.0, amount=5e7)
        rows.append(it)
    c = 30.0 + trend * (len(dates) - 1)
    last = bar("1.600001", dates[-1], last_vol, close=c)
    last.update(
        open=c * (1 + last_body),
        high=c * 1.02,
        low=c * last_low_f,
        turnover=1.0,
        amount=4e7,
        pct_chg=last_pct,
    )
    rows.append(last)
    return pd.DataFrame(rows), dates


def test_low_shrinking_doji_is_detected():
    frame, _ = _market()
    row = compute_doji_features(frame).iloc[0]
    assert row["s_low_doji"] == 1
    assert row["doji_pos"] < 0.3 and row["doji_vol_ratio"] < 0.6


@pytest.mark.parametrize(
    "kwargs,reason",
    [
        ({"last_pct": -6.0}, "当日大跌不算止跌"),
        ({"last_pct": 6.0}, "缩量微红算止跌、但大涨（启动）不算"),
        ({"last_vol": 200000.0}, "放量而不是缩量"),
    ],
)
def test_not_a_low_shrinking_doji(kwargs, reason):
    frame, _ = _market(**kwargs)
    assert compute_doji_features(frame).iloc[0]["s_low_doji"] == 0, reason


def test_high_position_is_not_low(tmp_path):
    frame, _ = _market(trend=0.15)  # 上升趋势 -> 位置高
    assert compute_doji_features(frame).iloc[0]["s_low_doji"] == 0


def test_doji_command_writes_cache(tmp_path):
    store_path = tmp_path / "market.sqlite"
    cfg = make_cfg(
        tmp_path,
        {
            "store": {
                "path": str(store_path),
                "reports_dir": str(tmp_path / "r"),
                "logs_dir": str(tmp_path / "l"),
            }
        },
    )
    store = open_store(cfg)
    frame, dates = _market()
    store.upsert_bars(frame.to_dict("records"))
    store.upsert_symbols(
        [{"secid": "1.600001", "code": "600001", "name": "十字星", "market": 1, "board": "sh_main"}]
    )
    store.close()
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        "store:\n  path: %s\n  reports_dir: %s\n  logs_dir: %s\n"
        % (store_path, tmp_path / "r", tmp_path / "l"),
        encoding="utf-8",
    )
    assert main(["--config", str(cfg_file), "doji"]) == 0
    store = open_store(cfg)
    cache = store.load_daily_signals(start=dates[-1], end=dates[-1], join_symbols=True)
    store.close()
    row = cache.iloc[0]
    assert len(cache) == 1 and row["s_reversal"] == 1
    assert (
        row["rev_score"] >= 40
        and "止跌" in str(row["rev_signals"])
        or "放量" in str(row["rev_signals"])
    )
    assert "reversal" in str(row["signals"])


def _original_reversal_features(store, cfg, day, st_secids):
    window = int(cfg.get("reversal.drawdown_window", 120) or 120)
    bars = store.load_recent_bars(
        max(window, 60) * 2 + 30, DOJI_BAR_COLUMNS, end=day, require_active=True,
    )
    result = compute_reversal_features(bars, st_secids=st_secids, cfg=cfg)
    if not result.empty:
        result["date"] = day
        latest = bars[bars["date"].astype(str) == day]
        result = result.merge(
            latest[["secid", "close", "pct_chg", "amount", "turnover"]]
            .drop_duplicates(subset=["secid"]),
            on="secid", how="left",
        )
    return result


@pytest.mark.parametrize("window", [40, 120])
def test_reversal_batches_preserve_features_dtypes_and_indexed_reads(tmp_path, monkeypatch, window):
    cfg = make_cfg(tmp_path, {"reversal": {"drawdown_window": window}})
    original, dates = _market()
    secids = [f"1.{600000 + index:06}" for index in range(108)]
    rows = []
    lengths = [19, 20, 40, 60, 119, 120, 125]
    for index, sid in enumerate(secids):
        items = original.tail(lengths[index % len(lengths)]).to_dict("records")
        for item in items:
            item["secid"] = sid
            if index % 5 == 0:
                item["turnover"] = None
        if index == 1:
            items[-1]["volume"] = 0
        elif index == 2:
            items[-1]["close"] = 0
        elif index == 3:
            items.pop()
        elif index == 4:
            items[-1]["pct_chg"] = None
        elif index == 5:
            items[-1]["amount"] = None
        elif index == 6:
            items[-2]["volume"] = 0
            items[-3]["close"] = 0
        rows.extend(items)
    st_secids = [secids[100]]
    with Store(tmp_path / "reversal.sqlite").init_schema() as store:
        store.upsert_bars(rows)
        expected = _original_reversal_features(store, cfg, dates[-1], st_secids)
        batch_sizes = []
        original_compute = doji.compute_reversal_features

        def compute_batch(bars, **kwargs):
            batch_sizes.append(bars["secid"].nunique())
            assert bars["volume"].gt(0).all() and bars["close"].gt(0).all()
            return original_compute(bars, **kwargs)

        monkeypatch.setattr(doji, "compute_reversal_features", compute_batch)
        statements = []
        store.conn.set_trace_callback(statements.append)
        actual = doji.reversal_features_for_date(store, cfg, dates[-1], st_secids)
        store.conn.set_trace_callback(None)
        pd.testing.assert_frame_equal(actual, expected)
        assert batch_sizes == [96, 9]
        assert actual["secid"].tolist() == sorted(set(secids) - set(secids[1:4]))
        assert actual.loc[actual.secid == secids[100], "s_reversal"].item() == 0
        pd.testing.assert_frame_equal(
            actual[actual.s_reversal == 1].sort_values(["rev_score", "doji_vol_ratio"], ascending=[False, True]).head(100),
            expected[expected.s_reversal == 1].sort_values(["rev_score", "doji_vol_ratio"], ascending=[False, True]).head(100),
        )
        history_queries = [sql for sql in statements if "WHERE secid IN (" in sql]
        assert len(history_queries) == 2
        for sql in history_queries:
            plan = [row[3] for row in store.conn.execute("EXPLAIN QUERY PLAN " + sql)]
            assert any("SEARCH bars USING INDEX sqlite_autoindex_bars_1" in step for step in plan)
            assert not any("TEMP B-TREE" in step for step in plan)
        current_query = next(sql for sql in statements if sql.startswith("SELECT secid FROM bars WHERE date="))
        plan = [row[3] for row in store.conn.execute("EXPLAIN QUERY PLAN " + current_query)]
        assert any("idx_bars_date" in step for step in plan)


def test_reversal_batches_keep_one_read_snapshot(tmp_path, monkeypatch):
    cfg = make_cfg(tmp_path)
    original, dates = _market()
    secids = [f"1.{600000 + index:06}" for index in range(98)]
    with Store(tmp_path / "snapshot.sqlite").init_schema() as store:
        store.upsert_bars([
            dict(row, secid=sid)
            for sid in secids for row in original.to_dict("records")
        ])
        expected = _original_reversal_features(store, cfg, dates[-1], [])
        original_compute = doji.compute_reversal_features
        written = False

        def compute_batch(bars, **kwargs):
            nonlocal written
            if not written:
                with Store(store.path) as writer:
                    with writer.conn:
                        writer.conn.execute(
                            "UPDATE bars SET close=close+1 WHERE secid=? AND date=?",
                            (secids[-1], dates[-1]),
                        )
                written = True
            return original_compute(bars, **kwargs)

        monkeypatch.setattr(doji, "compute_reversal_features", compute_batch)
        actual = doji.reversal_features_for_date(store, cfg, dates[-1], [])
        pd.testing.assert_frame_equal(actual, expected)
        assert not store.conn.in_transaction
        assert store.conn.execute(
            "SELECT close FROM bars WHERE secid=? AND date=?", (secids[-1], dates[-1]),
        ).fetchone()[0] == pytest.approx(original.iloc[-1].close + 1)


def test_reversal_batches_keep_empty_schema(tmp_path):
    cfg = make_cfg(tmp_path)
    with Store(tmp_path / "empty.sqlite").init_schema() as store:
        store.upsert_bars([bar("1.600001", "2026-11-26", 0)])
        expected = _original_reversal_features(store, cfg, "2026-11-27", [])
        actual = doji.reversal_features_for_date(store, cfg, "2026-11-27", [])
        pd.testing.assert_frame_equal(actual, expected)
        assert not store.conn.in_transaction
