import hashlib
import json
from pathlib import Path

import pytest

from emscan.limit_board import materialize, published_report, report
from emscan.store import Store


DAYS = ['2026-11-11', '2026-11-12', '2026-11-13', '2026-11-16', '2026-11-17',
        '2026-11-18', '2026-11-19', '2026-11-20', '2026-11-23']
DAY = DAYS[-1]


@pytest.fixture
def market(tmp_path):
    with Store(tmp_path / 'market.sqlite').init_schema() as store:
        store.set_meta('mairui_calendar:2026', json.dumps({'days': DAYS}))
        store.upsert_symbols([dict(secid=sid, code=sid[2:], name=name, listed_date='2020-01-01', is_st=st)
            for sid, name, st in [('1.600001', '甲', 0), ('0.000001', '乙', 0),
                                  ('0.300001', '丙', 0), ('1.688001', '丁', 0), ('1.600002', '*ST戊', 1)]])
        yield store


def source(store, day, sealed, broken=()):
    pools = {}
    for key, rows in [('sealed', sealed), ('broken', list(broken))]:
        payload = {'data': {'qdate': int(day.replace('-', '')), 'tc': len(rows), 'pool': rows}}
        digest = hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True,
                                           separators=(',', ':')).encode()).hexdigest()
        pools[key] = dict(payload=payload, sha256=digest, endpoint=key, url='https://example.test/'+key)
    path = Path(store.path).parent / 'limit-board-source' / f'{day}.json'
    path.parent.mkdir(exist_ok=True)
    wrapper = dict(schema_version=1, date=day, captured_at=day+'T15:10:00+08:00',
                   source='eastmoney', pools=pools, gaps=[])
    path.write_text(json.dumps(wrapper), encoding='utf8')
    return path, wrapper


def tag(store, sid, kind, code, name):
    store.conn.execute('INSERT INTO symbol_tags VALUES (?,?,?,?,?)',
                       (sid, kind, code, name, '2026-11-11 17:00:00'))
    store.conn.commit()


def bar(store, sid, day, close, previous, high=None):
    store.upsert_bars([dict(secid=sid, date=day, open=min(close, previous), close=close,
                           high=high or max(close, previous), low=min(close, previous),
                           volume=1000, amount=1e6, pct_chg=round((close/previous-1)*100, 2),
                           chg=round(close-previous, 2), source='spot')])


def coverage(store, day):
    count = store.conn.execute('SELECT COUNT(*) FROM bars WHERE date=?', (day,)).fetchone()[0]
    run = store.record_run('spot_coverage', trade_date=day,
                          params=dict(universe=count, active=count, no_trade=0, source='fixture'))
    store.conn.execute('UPDATE runs SET finished_at=? WHERE run_id=?', (day+' 17:00:00', run))
    store.conn.commit()


def test_source_ladders_permission_themes_and_source_streak_not_verified(market):
    source(market, DAY, [dict(c='600001', n='甲', p=11000, lbc=3),
                        dict(c='000001', n='乙', p=5500, lbc=1),
                        dict(c='688001', n='丁', p=24000, lbc=2)],
           [dict(c='300001', n='丙', p=11000)])
    tag(market, '1.600001', 'gn', 'robot', '机器人')
    tag(market, '1.600001', 'chgn', 'hotrobot', '机器人')
    tag(market, '0.000001', 'gn', 'robot', '机器人')
    tag(market, '1.600001', 'gn', 'ai', 'AI')
    tag(market, '0.000001', 'sw', 'bank', '银行')
    out = materialize(market, DAY)
    assert [r['height'] for r in out['ladders']] == [1, 2, 3]
    assert out['ladders'][1]['count'] == 0
    assert out['counts'] == dict(sealed=2, touched_not_sealed=1, unknown_streak=0, unattributed=0)
    assert out['coverage']['permission_excluded'] == 1
    assert out['coverage']['observed'] == 3
    robot = out['themes'][0]
    assert robot['name'] == '机器人' and robot['count'] == 2
    assert len(robot['sources']) == 2
    assert robot['first_board'] == 1 and robot['relay'] == 1
    assert {t['name'] for t in out['themes']} == {'机器人', 'AI'}
    stock = out['ladders'][2]['stocks'][0]
    assert stock['streak_method'] == 'source_reported' and stock['verified_streak'] is None
    assert stock['xueqiu_url'] == 'https://xueqiu.com/S/SH600001'


@pytest.mark.parametrize('bad', ['date', 'capture', 'sha', 'total', 'duplicate'])
def test_invalid_source_pool_is_not_trusted(market, bad):
    path, wrapper = source(market, DAY, [dict(c='600001', n='甲', p=11000, lbc=1)])
    record = wrapper['pools']['sealed']
    if bad == 'date':
        record['payload']['data']['qdate'] = 20261120
    elif bad == 'capture':
        wrapper['captured_at'] = DAY+'T14:59:59+08:00'
    elif bad == 'sha':
        record['sha256'] = 'wrong'
    elif bad == 'total':
        record['payload']['data']['tc'] = 2
    else:
        record['payload']['data']['pool'] *= 2
        record['payload']['data']['tc'] = 2
    if bad != 'sha':
        record['sha256'] = hashlib.sha256(json.dumps(record['payload'], ensure_ascii=False,
            sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    path.write_text(json.dumps(wrapper), encoding='utf8')
    out = report(market, DAY)
    assert not out['ladders'] and out['coverage']['source'] == 'local_spot_rules'


def test_calendar_weekend_streak_break_reset_and_missing_history(market):
    for day in DAYS[:-2]:
        bar(market, '1.600001', day, 10, 10)
    bar(market, '1.600001', DAYS[-2], 11, 10)
    bar(market, '1.600001', DAYS[-1], 12.1, 11)
    coverage(market, DAY)
    out = report(market, DAY)
    assert out['ladders'][1]['height'] == 2
    assert out['ladders'][1]['stocks'][0]['verified_streak'] == 2
    # Thursday is ordinary, Friday sealed and Monday sealed: weekend does not break.
    # Missing Friday cannot be skipped as if Monday continued Thursday.
    market.conn.execute('DELETE FROM bars WHERE date=?', (DAYS[-2],))
    market.conn.commit()
    out = report(market, DAY)
    assert not out['ladders'] and out['unknown']


def test_break_restarts_at_one_and_twenty_percent_touch_is_separate(market):
    for sid in ['1.600001', '0.300001', '1.600002']:
        for day in DAYS[:-1]:
            bar(market, sid, day, 10, 10)
    bar(market, '1.600001', DAY, 11, 10)
    bar(market, '0.300001', DAY, 11, 10, high=12)
    bar(market, '1.600002', DAY, 10.5, 10)
    coverage(market, DAY)
    out = report(market, DAY)
    assert out['ladders'][0]['height'] == 1
    assert out['touched_not_sealed'][0]['secid'] == '0.300001'
    assert out['touched_not_sealed'][0]['limit_price'] == 12
    assert out['unknown'][0]['reason'] == 'risk_warning_regime_unverified'
    assert not out['coverage']['complete']


def test_source_streak_can_be_locally_verified_and_unknown_source_stays_unknown(market):
    for day in DAYS[:-2]:
        bar(market, '1.600001', day, 10, 10)
    bar(market, '1.600001', DAYS[-2], 11, 10)
    bar(market, '1.600001', DAY, 12.1, 11)
    source(market, DAY, [dict(c='600001', n='甲', p=12100, lbc=2), dict(c='000001', n='乙', p=11000)])
    out = report(market, DAY)
    assert out['ladders'][1]['stocks'][0]['verified_streak'] == 2
    assert out['unknown_streak'][0]['streak'] is None


def test_previous_requires_complete_same_source_archive(market):
    source(market, DAYS[-2], [dict(c='600001', n='甲', p=11000, lbc=1),
                            dict(c='000001', n='乙', p=11000, lbc=1)])
    materialize(market, DAYS[-2])
    source(market, DAY, [dict(c='600001', n='甲', p=12100, lbc=2)])
    out = report(market, DAY)
    assert out['previous']['status'] == 'verified'
    assert [s['code'] for s in out['previous']['promoted']] == ['600001']
    assert [s['code'] for s in out['previous']['dropped']] == ['000001']


def test_published_reader_never_queries_database_or_substitutes_date(market):
    source(market, DAY, [dict(c='600001', n='甲', p=11000, lbc=1)])
    materialize(market, DAY)
    class FileOnly:
        path = market.path
        @property
        def conn(self):
            raise AssertionError('HTTP reader queried database')
    out = published_report(FileOnly(), DAY)
    assert out['publication']['state'] == 'archived' and out['counts']['sealed'] == 1
    missing = published_report(FileOnly(), '2026-11-24')
    assert missing['date'] == '2026-11-24' and not missing['ladders']
    assert missing['latest_available_date'] == DAY


def test_missing_calendar_never_invents_local_first_board(market):
    market.set_meta('mairui_calendar:2026', '{}')
    bar(market, '1.600001', DAY, 11, 10)
    coverage(market, DAY)
    out = report(market, DAY)
    assert not out['ladders'] and 'exchange_calendar_unavailable' in out['gaps']


def test_conflicting_touch_pool_is_not_shown_as_confirmed_break(market):
    same = dict(c='600001', n='甲', p=11000, lbc=1)
    source(market, DAY, [same], [same])
    out = report(market, DAY)
    assert out['counts']['sealed'] == 1 and not out['touched_not_sealed']
    assert not out['coverage']['broken_pool_verified']
    assert 'conflicting_sealed_broken_pools' in out['gaps']


def test_source_disagrees_with_verified_non_limit_day(market):
    for day in DAYS:
        bar(market, '1.600001', day, 10, 10)
    source(market, DAY, [dict(c='600001', n='甲', p=10000, lbc=1)])
    out = report(market, DAY)
    assert out['ladders'][0]['stocks'][0]['reason'] == 'source_local_streak_disagreement'
    assert out['status'] == 'degraded'


@pytest.mark.parametrize('fund,expected', [(0, 0), (1234567.5, 1234567.5), (None, None),
    (-1, None), ('1000', None), (True, None), (float('nan'), None), (float('inf'), None)])
def test_seal_amount_validates_source_fund_without_assuming_close_time(market, fund, expected):
    source(market, DAY, [dict(c='600001', n='甲', p=11000, lbc=1, fund=fund)])
    stock = report(market, DAY)['ladders'][0]['stocks'][0]
    assert stock['seal_amount_yuan'] == expected
    assert stock['seal_amount_observed_at'] == (DAY+'T15:10:00+08:00' if expected is not None else None)


def test_theme_seal_amount_sums_unique_known_members_and_preserves_missing(market):
    for sid in ['1.600001', '0.000001', '0.300001']:
        tag(market, sid, 'gn', 'robot', '机器人')
    tag(market, '1.600001', 'chgn', 'hotrobot', '机器人')
    source(market, DAY, [dict(c='600001', n='甲', p=11000, lbc=1, fund=500),
                        dict(c='000001', n='乙', p=11000, lbc=1, fund=1000),
                        dict(c='300001', n='丙', p=12000, lbc=1)])
    theme = report(market, DAY)['themes'][0]
    assert theme['seal_amount_yuan'] is None
    assert theme['seal_amount_known_yuan'] == 1500
    assert theme['seal_amount_known_count'] == 2 and theme['seal_amount_missing_count'] == 1
    assert theme['highest_seal_anchor']['code'] == '000001'
    assert theme['strength']['kind'] == 'first_board_expansion'


def test_theme_seal_amount_all_missing_and_all_known_are_distinct(market):
    tag(market, '1.600001', 'gn', 'robot', '机器人')
    source(market, DAY, [dict(c='600001', n='甲', p=11000, lbc=1)])
    theme = report(market, DAY)['themes'][0]
    assert theme['seal_amount_yuan'] is None and theme['seal_amount_known_yuan'] is None
    assert theme['highest_seal_anchor'] is None and theme['seal_amount_missing_count'] == 1
    source(market, DAY, [dict(c='600001', n='甲', p=11000, lbc=1, fund=0)])
    theme = report(market, DAY)['themes'][0]
    assert theme['seal_amount_yuan'] == 0 and theme['seal_amount_known_yuan'] == 0
    assert theme['seal_amount_known_count'] == 1 and theme['seal_amount_missing_count'] == 0


def test_market_attributes_excluded_exactly_but_business_concepts_preserved(market):
    from emscan.limit_board import NON_THEME_LABELS
    for index, name in enumerate(sorted(NON_THEME_LABELS)):
        tag(market, '1.600001', 'chgn', f'attribute{index}', name)
    for code, name in [('lease', '融资租赁'), ('robot', '机器人概念'), ('special', '专精特新')]:
        tag(market, '1.600001', 'chgn', code, name)
    source(market, DAY, [dict(c='600001', n='甲', p=11000, lbc=1, fund=100)])
    out = report(market, DAY)
    assert {t['name'] for t in out['themes']} == {'融资租赁', '机器人概念', '专精特新'}
    stock = out['ladders'][0]['stocks'][0]
    assert {t['name'] for t in stock['non_theme_attributes']} == NON_THEME_LABELS
    assert out['mappings']['chgn']['excluded_attribute_labels'] == sorted(NON_THEME_LABELS)
    assert out['mappings']['chgn']['excluded_attribute_count'] == len(NON_THEME_LABELS)
    assert market.conn.execute('SELECT COUNT(*) FROM symbol_tags').fetchone()[0] == len(NON_THEME_LABELS)+3


@pytest.mark.parametrize('attribute', ['基金重仓', '昨日涨停', '证金汇金', '预盈预增', '低价'])
def test_attributes_only_do_not_hide_unattributed_count(market, attribute):
    tag(market, '1.600001', 'chgn', 'attribute', attribute)
    source(market, DAY, [dict(c='600001', n='甲', p=11000, lbc=1)])
    out = report(market, DAY)
    assert out['themes'] == [] and out['counts']['unattributed'] == 1
    assert 'concept_membership_unavailable' in out['gaps']


def test_seal_amount_uses_pool_response_time_over_collection_start(market):
    path, wrapper = source(market, DAY, [dict(c='600001', n='甲', p=11000, lbc=1, fund=500)])
    stamp = DAY+'T15:10:02+08:00'
    wrapper['pools']['sealed']['received_at'] = stamp
    path.write_text(json.dumps(wrapper), encoding='utf8')
    out = report(market, DAY)
    assert out['ladders'][0]['stocks'][0]['seal_amount_observed_at'] == stamp
    assert out['coverage']['observed_at'] == stamp
    assert out['coverage']['source_details']['pools']['sealed']['received_at'] == stamp


def test_theme_anchor_references_do_not_repeat_stock_memberships(market):
    # Real catalog shape: each stock belongs to many concepts plus market attributes.
    for sid in ('1.600001', '0.000001'):
        for index in range(35):
            tag(market, sid, 'chgn', f'concept{index}', f'业务概念{index}')
        tag(market, sid, 'chgn', 'small', '小盘')
        tag(market, sid, 'chgn', 'fund', '基金重仓')
    source(market, DAY, [dict(c='600001', n='甲', p=11000, lbc=2, fund=500),
                        dict(c='000001', n='乙', p=11000, lbc=1, fund=1000)])
    out = materialize(market, DAY)
    stocks = {s['secid']: s for ladder in out['ladders'] for s in ladder['stocks']}
    assert all(len(s['themes']) == 35 and len(s['non_theme_attributes']) == 2 for s in stocks.values())
    expected = {'secid', 'symbol', 'code', 'name', 'xueqiu_url', 'streak', 'source_streak',
                'verified_streak', 'streak_method', 'seal_amount_yuan', 'seal_amount_observed_at'}
    for theme in out['themes']:
        for anchor in theme['anchors'] + [theme['highest_seal_anchor']]:
            assert set(anchor) == expected
            assert anchor == {key: stocks[anchor['secid']][key] for key in expected}
    # Exercise the published JSON, not only Python object references.
    saved = published_report(market, DAY)
    assert all('themes' not in a and 'non_theme_attributes' not in a for t in saved['themes']
               for a in t['anchors'] + [t['highest_seal_anchor']])
