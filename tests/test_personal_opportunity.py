import pytest
from collections import defaultdict

from emscan import personal_opportunity as module
from emscan.personal_opportunity import build_personal_opportunity_payload
from emscan.store import Store
from helpers import bar, trading_dates


@pytest.fixture
def data(tmp_path):
    dates = trading_dates(65, end='2026-11-11')
    sid = '1.600001'
    with Store(tmp_path / 'stock.sqlite').init_schema() as st:
        st.upsert_symbols([{'secid': sid, 'code': '600001', 'name': '测试', 'market': 1}])
        st.upsert_bars([bar(sid, d, 3000 if i == 64 else 1000,
                            close=11 if i == 64 else 10,
                            pct_chg=10 if i == 64 else 0,
                            turnover=None if i == 64 else 2)
                        for i, d in enumerate(dates)])
        yield st, dates, sid


def test_breakout_has_prior_only_levels_and_unknown_coverage(data):
    st, dates, sid = data
    p = build_personal_opportunity_payload(st.conn, dates[-1])
    assert len(p['candidates']) == 1
    c = p['candidates'][0]
    assert [m['id'] for m in c['modes']] == ['C']
    assert c['modes'][0]['trigger'] == pytest.approx(10.1)
    assert c['history']['end'] == dates[-2]
    assert c['bar']['turnover'] is None and p['coverage']['turnover_unknown'] == 1
    assert c['macd']['state'] == 'provisional_intraday_or_unverified'
    assert c['mainline_status'] == '未确认，待核'


def test_future_bars_do_not_change_historical_candidate(data):
    st, dates, sid = data
    before = build_personal_opportunity_payload(st.conn, dates[-1])
    st.upsert_bars([bar(sid, '2026-11-12', 9999, close=99)])
    after = build_personal_opportunity_payload(st.conn, dates[-1])
    assert before == after


def test_missing_day_does_not_substitute_previous_day(data):
    st, dates, _ = data
    p = build_personal_opportunity_payload(st.conn, '2026-11-12')
    assert p['status'] == 'waiting' and p['candidates'] == []
    assert not p['coverage']['requested_day_present']


def test_date_validation(data):
    st, _, _ = data
    with pytest.raises(ValueError):
        build_personal_opportunity_payload(st.conn, '2026-1-1')

def test_mainline_modes_distinguish_anchor_and_recovery(data, monkeypatch):
    st, dates, sid = data
    from emscan import personal_opportunity as module

    def fake_report(store, day, use_archive=False):
        mapping = {'source': 'fixture', 'observed_at': dates[0] + ' 15:30:00'}
        return {'date': day, 'publication_ready': True,
                'market': {'ready': True, 'after_close_snapshot': True, 'observed_at': day + ' 15:30:00'},
                'gaps': [], 'mappings': {'sw': mapping},
                'mainlines': [{'key': 'sw:test', 'kind': 'sw', 'name': '测试板块',
                               'evidence': {'sample_secids': [sid]},
                               'anchors': [{'secid': sid, 'role': 'leader'}]}]}
    monkeypatch.setattr(module.market_mainline, 'report', fake_report)
    p = build_personal_opportunity_payload(st.conn, dates[-1])
    assert 'A' in [x['id'] for x in p['candidates'][0]['modes']]
    assert p['candidates'][0]['macd']['state'] == 'confirmed_daily'
    with st.conn:
        st.conn.execute('UPDATE bars SET high=11.2 WHERE secid=? AND date=?', (sid, dates[-15]))
    st.upsert_bars([bar(sid, dates[-1], 1000, close=10.5, pct_chg=5)])
    p = build_personal_opportunity_payload(st.conn, dates[-1])
    assert [x['id'] for x in p['candidates'][0]['modes']] == ['B']
    assert p['candidates'][0]['modes'][0]['trigger'] == pytest.approx  (10.1)


def test_batched_histories_preserve_full_payload_and_90_day_macd_seed(tmp_path, monkeypatch):
    dates = trading_dates(95, end='2026-11-25')
    secids = [f'1.{600000 + index:06}' for index in range(110)]
    secids += ['1.688001', '1.689001', '0.300001']
    with Store(tmp_path / 'batched.sqlite').init_schema() as st:
        st.upsert_symbols([
            {'secid': sid, 'code': sid[2:], 'name': sid, 'is_st': int(index == 4)}
            for index, sid in enumerate(secids) if index != 5
        ])
        st.upsert_bars([
            dict(bar(sid, day, 3000 if index == 94 else 1000,
                close=11 if index == 94 else 10 + index / 1000,
                pct_chg=None, turnover=None if number % 2 else 2),
                source='spot' if index == 94 else 'kline')
            for number, sid in enumerate(secids)
            for index, day in enumerate(dates)
            if not (number == 0 and index == 94)
        ])
        with st.conn:
            st.conn.execute('UPDATE bars SET volume=0 WHERE secid=? AND date=?', (secids[1], dates[-1]))
            st.conn.execute('UPDATE bars SET low=99 WHERE secid=? AND date=?', (secids[2], dates[-1]))
            st.conn.execute('DELETE FROM bars WHERE secid=? AND date<?', (secids[3], dates[-60]))
            st.conn.execute('UPDATE bars SET amount=0 WHERE secid=? AND date=?', (secids[6], dates[-25]))

        def mainline(store, day, use_archive=False):
            return {'date': day, 'publication_ready': False, 'market': None,
                    'gaps': [], 'mappings': {}, 'mainlines': []}

        def original_histories(conn, day, days):
            rows = defaultdict(list)
            if days and days[0] == day:
                for row in conn.execute(
                    'SELECT b.*,s.code,s.name,s.is_st,s.listed_date,s.updated_at AS symbol_updated_at '
                    'FROM bars b LEFT JOIN symbols s ON s.secid=b.secid '
                    'WHERE b.date>=? AND b.date<=? ORDER BY b.secid,b.date', (days[-1], day)):
                    if all(module._number(row[key], True) for key in ('close', 'high', 'low', 'volume', 'amount')) and row['low'] <= row['close'] <= row['high']:
                        rows[row['secid']].append(row)
            return rows.items()

        monkeypatch.setattr(module.market_mainline, 'report', mainline)
        batched = module._stock_histories
        for day in (dates[-1], dates[-3], '2026-11-26'):
            monkeypatch.setattr(module, '_stock_histories', original_histories)
            expected = build_personal_opportunity_payload(st.conn, day)
            monkeypatch.setattr(module, '_stock_histories', batched)
            actual = build_personal_opportunity_payload(st.conn, day)
            assert actual == expected
            if day == dates[-1]:
                assert actual['coverage']['valid_current_bars'] == len(secids) - 3
                candidate = next(item for item in actual['candidates'] if item['secid'] == secids[7])
                assert candidate['macd']['history_start'] == dates[-90]
                closes = [10 + index / 1000 for index in range(5, 94)] + [11]
                diffs, histogram, dea = module._macd(closes)
                assert candidate['macd']['dif'] == diffs[-1]
                assert candidate['macd']['dea'] == dea
                assert candidate['macd']['histogram'] == histogram[-1]

        statements = []
        st.conn.set_trace_callback(statements.append)
        build_personal_opportunity_payload(st.conn, dates[-1])
        st.conn.set_trace_callback(None)
        history_queries = [sql for sql in statements if sql.startswith('SELECT b.secid,b.date,b.close')]
        assert len(history_queries) == 2
        assert all('WHERE b.secid IN (' in sql and 'SELECT b.*' not in sql for sql in history_queries)
        for sql in history_queries:
            plan = [row[3] for row in st.conn.execute('EXPLAIN QUERY PLAN ' + sql)]
            assert any('SEARCH b USING INDEX sqlite_autoindex_bars_1' in detail for detail in plan)
            assert not any('TEMP B-TREE' in detail for detail in plan)
