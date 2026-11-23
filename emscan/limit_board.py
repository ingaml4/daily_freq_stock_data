"""Dated limit-up ladders. HTTP readers consume files, never rescan market history."""

import hashlib
import json
import os
import tempfile
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from math import isfinite
from pathlib import Path

from .execution import _board, _session
from .market_mainline import _groups, _market
from .tzutil import now

VERSION = '1.0'
SHANGHAI = timezone(timedelta(hours=8))
# Exact labels observed in the upstream concept catalog, not keyword matching.
NON_THEME_LABELS = frozenset({'陆股通活跃', '基金重仓', 'MSCI中国', '融资融券', '大盘', '中盘',
                              '小盘', 'QFII持股', '社保重仓', '超大盘', '沪股通', '深股通',
                              '昨日涨停', '证金汇金', '预盈预增', '低价'})


def _day(day):
    if date.fromisoformat(day).isoformat() != day:
        raise ValueError('date must be YYYY-MM-DD')
    return day


def _root(store, root=None):
    return Path(root) if root is not None else Path(store.path).parent / 'limit-board'


def _base(day):
    return dict(schema_version=VERSION, date=day, dates=[], status='waiting',
                generated_at=None, publication_ready=False, coverage={},
                counts=dict(sealed=0, touched_not_sealed=0, unknown_streak=0, unattributed=0),
                ladders=[], unknown_streak=[], touched_not_sealed=[], unknown=[], themes=[],
                previous=None, mappings={}, gaps=[], latest_available_date=None,
                notes=['多题材股票分别计入各题材，同股同题材只计一次，合计可大于股票数。',
                       '封板为收盘状态；触板未封另列，不表示盘中曾封板后的全部开板次数。',
                       '封单额为收盘后采集快照的东财 fund 字段（元），不是全天成交额，也不推定为精确 15:00 的封单额。缺失值不按零计算。',
                       '默认个人样本排除 SH688/SH689；北交所和其他未验证市场不纳入。'],
                publication=dict(state='waiting', generated_at=None))


def published_report(store, day=None, *, root=None):
    """Read only the requested archive. Missing dates never substitute older results."""
    folder = _root(store, root)
    dates = sorted((p.stem for p in folder.glob('????-??-??.json')), reverse=True)
    day = _day(day) if day else (dates[0] if dates else now().date().isoformat())
    result = _base(day)
    path = folder / f'{day}.json'
    if path.exists():
        saved = json.loads(path.read_text(encoding='utf8'))
        if saved.get('schema_version') == VERSION and saved.get('date') == day:
            result = saved
            result['publication'] = dict(state='archived', generated_at=saved['generated_at'])
        else:
            result['gaps'].append('invalid_archive_identity')
    else:
        result['gaps'].append('awaiting_published_archive')
    result['dates'] = dates
    result['latest_available_date'] = next((d for d in dates if d < day), None)
    return result


def _calendar(store, day):
    days = set()
    for year in (int(day[:4]) - 1, int(day[:4])):
        try:
            raw = json.loads(store.get_meta(f'mairui_calendar:{year}') or '{}')
            for d in raw.get('days', []):
                if isinstance(d, str) and _day(d).startswith(str(year)) and d <= day:
                    days.add(d)
        except (ValueError, TypeError, AttributeError):
            continue
    return sorted(days, reverse=True)[:70]


def _source(store, day):
    path = Path(store.path).parent / 'limit-board-source' / f'{day}.json'
    if not path.exists():
        return {}, {}, ['source_pool_unavailable']
    try:
        wrapper = json.loads(path.read_text(encoding='utf8'))
        captured = datetime.fromisoformat(wrapper['captured_at'])
        if captured.utcoffset() is None:
            raise ValueError('source timestamp lacks timezone')
        captured = captured.astimezone(SHANGHAI)
        if wrapper['date'] != day or captured.date().isoformat() != day or captured.hour < 15:
            raise ValueError('source is not same-day close')
    except (ValueError, KeyError, TypeError):
        return {}, {}, ['source_archive_identity_invalid']
    pools, gaps = {}, list(wrapper.get('gaps', []))
    for kind in ('sealed', 'broken'):
        try:
            record = wrapper['pools'][kind]
            received = datetime.fromisoformat(record.get('received_at') or wrapper['captured_at'])
            if received.utcoffset() is None:
                raise ValueError('pool timestamp lacks timezone')
            received = received.astimezone(SHANGHAI)
            if received.date().isoformat() != day or received.hour < 15:
                raise ValueError('pool is not same-day close')
            payload = record['payload']
            digest = hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True,
                                               separators=(',', ':')).encode('utf8')).hexdigest()
            data = payload['data']
            rows = data['pool']
            codes = [str(r['c']) for r in rows]
            if (digest != record['sha256'] or str(data['qdate']) != day.replace('-', '') or
                    type(data['tc']) is not int or data['tc'] != len(rows) or
                    len(set(codes)) != len(codes) or
                    any(len(code) != 6 or not code.isdigit() for code in codes)):
                raise ValueError('source pool integrity mismatch')
            pools[kind] = rows
        except (KeyError, TypeError, ValueError):
            gaps.append(f'{kind}_source_pool_unverified')
    if ('sealed' in pools and 'broken' in pools and
            {r['c'] for r in pools['sealed']} & {r['c'] for r in pools['broken']}):
        del pools['broken']
        gaps.append('conflicting_sealed_broken_pools')
    observed = wrapper.get('pools', {}).get('sealed', {}).get('received_at') or wrapper['captured_at']
    return pools, dict(source=wrapper.get('source'), observed_at=observed,
                      raw_ref=str(path), pools={k: {f: v.get(f) for f in
                          ('endpoint', 'url', 'sha256', 'raw_sha256', 'raw_path', 'received_at')}
                          for k, v in wrapper.get('pools', {}).items()}), gaps


def _themes(conn, day):
    groups, mappings = _groups(conn, day)
    membership, attributes, merged = defaultdict(dict), defaultdict(dict), {}
    excluded = defaultdict(set)
    for group in groups.values():
        if group['kind'] not in ('gn', 'chgn'):
            continue
        # The same named concept in regular/hot catalogs is one attribution.
        name = group['name'].strip()
        key = 'concept:' + name
        source = dict(kind=group['kind'], code=group['key'].split(':', 1)[1],
                      source=mappings[group['kind']]['source'],
                      observed_at=mappings[group['kind']]['observed_at'])
        theme = merged.setdefault(key, dict(key=key, name=name, sources=[]))
        if source not in theme['sources']:
            theme['sources'].append(source)
        destination = attributes if name in NON_THEME_LABELS else membership
        if name in NON_THEME_LABELS:
            excluded[group['kind']].add(name)
        for sid in group['members']:
            destination[sid][key] = theme
    mappings = {k: dict(v, excluded_attribute_labels=sorted(excluded[k]),
                       excluded_attribute_count=len(excluded[k]))
                for k, v in mappings.items() if k in ('gn', 'chgn')}
    return membership, mappings, attributes


def _stock(sid, name, membership, close=None, attributes=None):
    code = sid.split('.')[-1]
    symbol = ('SH' if sid.startswith('1.') else 'SZ') + code
    return dict(secid=sid, symbol=symbol, code=code, name=name or code,
                xueqiu_url='https://xueqiu.com/S/' + symbol, close=close,
                limit_price=None, streak=None, streak_lower_bound=0, reason=None,
                source_streak=None, verified_streak=None, streak_method='unknown',
                seal_amount_yuan=None, seal_amount_observed_at=None,
                non_theme_attributes=sorted((attributes or {}).get(sid, {}).values(), key=lambda t: t['key']),
                themes=sorted(membership.get(sid, {}).values(), key=lambda t: t['key']))


def _rows(conn, dates, secids=None):
    if not dates or secids == []:
        return {}
    query = 'SELECT * FROM bars WHERE date IN (' + ','.join('?' for _ in dates) + ')'
    args = list(dates)
    if secids is not None:
        query += ' AND secid IN (' + ','.join('?' for _ in secids) + ')'
        args += list(secids)
    rows = defaultdict(dict)
    for row in conn.execute(query, args):
        rows[row['secid']][row['date']] = dict(row)
    return rows


def _classify(symbol, series, days, index):
    if index + 5 >= len(days):
        return 'unknown', None, 'insufficient_calendar_history'
    sid = symbol['secid']
    rules = _board(sid)
    if not rules:
        return 'unknown', None, 'unsupported_market'
    if symbol.get('is_st') or any(t in (symbol.get('name') or '').upper() for t in ('ST', '退')):
        return 'unknown', None, 'risk_warning_regime_unverified'
    if days[index] < '2026-07-06':
        return 'unknown', None, 'outside_verified_rule_period'
    # A valid bar at least five exchange sessions earlier proves established trading.
    first = min(series, default=None)
    listed = symbol.get('listed_date')
    if not first or (first > days[index + 5] and (not listed or listed > days[index + 5])):
        return 'unknown', None, 'first_five_sessions_not_excluded'
    current, previous = series.get(days[index]), series.get(days[index + 1])
    reason, bounds = _session(current, previous, rules[0])
    if reason:
        return 'unknown', None, reason
    upper = bounds[1]
    if abs(current['close'] - upper) <= 1e-6:
        return 'sealed', upper, None
    if abs(current['high'] - upper) <= 1e-6:
        return 'touched', upper, None
    return 'ordinary', upper, None


def _streak(symbol, series, days):
    count = 0
    for index in range(len(days)):
        kind, _, reason = _classify(symbol, series, days, index)
        if kind == 'sealed':
            count += 1
        elif kind == 'unknown':
            return None, count, reason
        else:
            return count, count, None
    return None, count, 'history_boundary'


def _strength(stocks):
    first = sum(s['streak'] == 1 for s in stocks)
    relay = sum(s['streak'] is not None and s['streak'] >= 2 for s in stocks)
    high = max((s['streak'] or 0 for s in stocks), default=0)
    if first >= 2 and relay >= 2:
        kind, label = 'relay_resonance', '首板与接力共振'
    elif first >= 2 and relay == 0 and first == len(stocks):
        kind, label = 'first_board_expansion', '仅首板扩散'
    elif high >= 3 and relay == 1 and first < 2:
        kind, label = 'isolated_high_board', '高标独强'
    elif first + relay == 0:
        kind, label = 'unknown', '连板资料不足'
    else:
        kind, label = 'limited', '梯队有限，继续观察'
    return dict(kind=kind, label=label, evidence=[f'封板 {len(stocks)} 只，首板 {first} 只，二板以上 {relay} 只',
                f'最高已知 {high} 板' if high else '最高板未知',
                '仅描述本归档样本的封板梯队，不代表题材全部成分走势或买入建议'])


def _anchor(stock):
    """Theme cards need a stock reference, not a duplicate of every membership."""
    return {key: stock[key] for key in ('secid', 'symbol', 'code', 'name', 'xueqiu_url',
            'streak', 'source_streak', 'verified_streak', 'streak_method',
            'seal_amount_yuan', 'seal_amount_observed_at')}


def _aggregate(result, sealed, touched, membership, previous):
    ladders, themes = defaultdict(list), {}
    for stock in sealed:
        if stock['streak'] is None:
            result['unknown_streak'].append(stock)
        else:
            ladders[stock['streak']].append(stock)
        for theme in stock['themes']:
            item = themes.setdefault(theme['key'], dict(**theme, stocks={}))
            item['stocks'][stock['secid']] = stock
    result['ladders'] = [dict(height=h, count=len(ladders[h]), stocks=ladders[h])
                         for h in range(1, max(ladders, default=0) + 1)]
    result['touched_not_sealed'] = touched
    result['counts'] = dict(sealed=len(sealed), touched_not_sealed=len(touched),
                            unknown_streak=len(result['unknown_streak']),
                            unattributed=sum(not s['themes'] for s in sealed))
    for item in themes.values():
        rows = list(item.pop('stocks').values())
        known = [s for s in rows if s['seal_amount_yuan'] is not None]
        known_amount = sum(s['seal_amount_yuan'] for s in known) if known else None
        item.update(count=len(rows), first_board=sum(s['streak'] == 1 for s in rows),
                    relay=sum(s['streak'] is not None and s['streak'] >= 2 for s in rows),
                    unknown_streak=sum(s['streak'] is None for s in rows),
                    highest_board=max((s['streak'] for s in rows if s['streak'] is not None), default=None),
                    anchors=[_anchor(s) for s in sorted(rows, key=lambda s: (-(s['streak'] or 0), s['code']))[:3]],
                    seal_amount_yuan=known_amount if len(known) == len(rows) else None,
                    seal_amount_known_yuan=known_amount, seal_amount_known_count=len(known),
                    seal_amount_missing_count=len(rows)-len(known),
                    highest_seal_anchor=_anchor(sorted(known, key=lambda s: (-s['seal_amount_yuan'], s['code']))[0]) if known else None,
                    strength=_strength(rows), previous=None)
        if previous and previous['status'] == 'verified':
            key = item['key']
            item['previous'] = dict(status='verified', date=previous['date'],
                promoted=sum(any(t['key'] == key for t in s['themes']) for s in previous['promoted']),
                dropped=sum(any(t['key'] == key for t in s['themes']) for s in previous['dropped']))
        result['themes'].append(item)
    result['themes'].sort(key=lambda t: (-t['count'], -(t['highest_board'] or 0), t['key']))


def report(store, day, *, root=None):
    day = _day(day)
    result = _base(day)
    conn = store.conn
    conn.execute('SAVEPOINT limit_board_read')
    try:
        days = _calendar(store, day)
        calendar_ok = bool(days and days[0] == day)
        membership, mappings, attributes = _themes(conn, day)
        result['mappings'] = mappings
        filtered = sorted({label for mapping in mappings.values() for label in mapping['excluded_attribute_labels']})
        if filtered:
            result['notes'].append('以下市场/持仓属性不计入题材排行，原归属保留于 non_theme_attributes：' + '、'.join(filtered))
        pools, provenance, gaps = _source(store, day)
        symbols = {r['secid']: dict(r) for r in conn.execute('SELECT * FROM symbols')}
        sealed, touched = [], []
        raw_count = permission = unsupported = 0
        if 'sealed' in pools:
            for kind, target in (('sealed', sealed), ('broken', touched)):
                for row in pools.get(kind, []):
                    code = str(row['c'])
                    sid = ('1.' if code.startswith('6') else '0.') + code
                    if kind == 'sealed':
                        raw_count += 1
                    if code.startswith(('688', '689')):
                        permission += kind == 'sealed'
                        continue
                    if not _board(sid):
                        unsupported += kind == 'sealed'
                        continue
                    price = row.get('p')
                    stock = _stock(sid, row.get('n'), membership,
                                   price / 1000 if isinstance(price, (int, float)) else None, attributes)
                    if kind == 'sealed':
                        fund = row.get('fund')
                        if type(fund) in (int, float) and isfinite(fund) and fund >= 0:
                            stock.update(seal_amount_yuan=fund,
                                         seal_amount_observed_at=provenance.get('observed_at'))
                        count = row.get('lbc')
                        if type(count) is int and count >= 1:
                            stock.update(streak=count, source_streak=count, streak_lower_bound=count,
                                         streak_method='source_reported')
                        else:
                            stock['reason'] = 'source_streak_unavailable'
                        stock['limit_price'] = stock['close']
                    target.append(stock)
            result['publication_ready'] = True
            result['coverage'] = dict(market_scope='东财收盘涨停池口径；不代表全 A 股，ST 与北交所覆盖未核验',
                expected=raw_count, observed=raw_count, permission_excluded=permission,
                unsupported_excluded=unsupported, eligible=len(sealed), classified=len(sealed), unknown=0,
                complete=not unsupported, calendar_verified=calendar_ok,
                source='eastmoney.push2ex', observed_at=provenance.get('observed_at'),
                history_start=days[-1] if days else None, history_end=day,
                broken_pool_verified='broken' in pools, source_details=provenance)
            result['notes'].append('连板数采用同日东财 lbc 字段；verified_streak 单列本地按连续交易日复核结果，缺历史不视为已复核。')
            if 'broken' not in pools:
                gaps.append('touch_pool_unavailable')
        else:
            market = _market(store, day)
            result['market'] = market
            current = {r['secid']: dict(r) for r in conn.execute('SELECT * FROM bars WHERE date=?', (day,))}
            raw_count = len(current)
            if market['after_close_snapshot'] and calendar_ok:
                selected_days = list(dict.fromkeys(days[:2] + days[5:6]))
                series = _rows(conn, selected_days)
                for sid, bar in current.items():
                    if sid.startswith(('1.688', '1.689')):
                        permission += 1
                        continue
                    symbol = symbols.get(sid, dict(secid=sid))
                    stock = _stock(sid, symbol.get('name'), membership, bar['close'], attributes)
                    kind, limit, reason = _classify(symbol, series.get(sid, {}), days, 0)
                    stock.update(limit_price=limit, reason=reason)
                    if kind == 'sealed':
                        sealed.append(stock)
                    elif kind == 'touched':
                        touched.append(stock)
                    elif kind == 'unknown':
                        result['unknown'].append(stock)
                result['publication_ready'] = True
            else:
                gaps.append('after_close_or_calendar_unverified')
            result['coverage'] = dict(market_scope='本地未复权日线可核验的沪深普通 A 股；ST/新股/特殊制度及北交所未完整覆盖',
                expected=market['expected'], observed=raw_count, permission_excluded=permission,
                unsupported_excluded=0, eligible=raw_count-permission,
                classified=max(0, raw_count-permission-len(result['unknown'])) if result['publication_ready'] else 0,
                unknown=len(result['unknown']), complete=False, calendar_verified=calendar_ok,
                source='local_spot_rules', observed_at=market['observed_at'],
                history_start=days[-1] if days else None, history_end=day,
                broken_pool_verified=bool(result['publication_ready']))
            gaps.append('partial_rule_coverage')
            if not market['ready']:
                gaps.append(market['reason'] or 'market_coverage_incomplete')
        if sealed and calendar_ok:
            history = _rows(conn, days, [s['secid'] for s in sealed])
            for stock in sealed:
                symbol = symbols.get(stock['secid'], dict(secid=stock['secid']))
                streak, lower, reason = _streak(symbol, history.get(stock['secid'], {}), days)
                stock['verified_streak'] = streak if streak and streak > 0 else None
                if stock['source_streak'] is None:
                    stock.update(streak=stock['verified_streak'], streak_lower_bound=lower,
                                 streak_method='calendar_verified' if streak else 'unknown', reason=reason)
                elif streak is not None and streak != stock['source_streak']:
                    stock['reason'] = 'source_local_streak_disagreement'
                    gaps.append('source_local_streak_disagreement')
        if not calendar_ok:
            gaps.append('exchange_calendar_unavailable')
        if not any(membership.values()):
            gaps.append('concept_membership_unavailable')
        previous = dict(date=days[1] if calendar_ok and len(days) > 1 else None,
                        status='unavailable', promoted=[], dropped=[], reason='previous_complete_list_unavailable')
        if previous['date']:
            saved = published_report(store, previous['date'], root=root)
            if (saved.get('coverage', {}).get('complete') and result['coverage']['complete'] and
                    saved['coverage'].get('source') == result['coverage']['source']):
                old = {s['secid']: s for ladder in saved['ladders'] for s in ladder['stocks']}
                old.update({s['secid']: s for s in saved.get('unknown_streak', [])})
                current = {s['secid']: s for s in sealed}
                previous.update(status='verified', reason=None,
                                promoted=[current[s] for s in sorted(old.keys() & current.keys())],
                                dropped=[old[s] for s in sorted(old.keys() - current.keys())])
        result['previous'] = previous
        _aggregate(result, sealed, touched, membership, previous)
        if result['unknown_streak']:
            gaps.append('unknown_streak_count')
        result['gaps'] = sorted(set(gaps))
        result['status'] = ('waiting' if not result['publication_ready'] else
                            'degraded' if gaps or not result['coverage']['complete'] else 'ready')
        result['generated_at'] = now().isoformat(timespec='seconds')
        result['publication'] = dict(state='computed', generated_at=result['generated_at'])
        return result
    finally:
        conn.execute('RELEASE limit_board_read')


def materialize(store, day, *, root=None):
    result = report(store, day, root=root)
    folder = _root(store, root)
    folder.mkdir(parents=True, exist_ok=True)
    descriptor, name = tempfile.mkstemp(prefix='.limit-board-', suffix='.tmp', dir=folder)
    try:
        with os.fdopen(descriptor, 'w', encoding='utf8', newline='\n') as stream:
            json.dump(result, stream, ensure_ascii=False, allow_nan=False, indent=2)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, folder / f'{day}.json')
    finally:
        if os.path.exists(name):
            os.unlink(name)
    return result
