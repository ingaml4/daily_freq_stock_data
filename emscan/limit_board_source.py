"""Freeze same-day closing pools; historical endpoint dates are not trusted."""

import argparse
from datetime import date, timezone, timedelta
import hashlib
import json
import os
from pathlib import Path
import tempfile
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from .tzutil import now

ENDPOINTS = {"sealed": "getTopicZTPool", "broken": "getTopicZBPool"}


def payload_sha(payload):
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True,
                                    separators=(',', ':')).encode('utf-8')).hexdigest()


def validate_pool(payload, day):
    data = payload.get('data') or {}
    pool = data.get('pool')
    if str(data.get('qdate')) != day.replace('-', ''):
        raise ValueError('pool_date_mismatch')
    if not isinstance(pool, list) or type(data.get('tc')) is not int or data['tc'] != len(pool):
        raise ValueError('pool_coverage_incomplete')
    codes = [row.get('c') for row in pool]
    if any(not isinstance(code, str) or len(code) != 6 or not code.isdigit() for code in codes):
        raise ValueError('invalid_pool_code')
    if len(set(codes)) != len(codes):
        raise ValueError('duplicate_pool_code')
    return pool


def _write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix='.' + path.name, dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as output:
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temp, path)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


def collect(day, root, *, opener=urlopen, clock=now):
    stamp = clock().astimezone(timezone(timedelta(hours=8)))
    if date.fromisoformat(day).isoformat() != day or stamp.date().isoformat() != day or stamp.hour < 15:
        raise ValueError('only_same_day_after_close_collection_allowed')
    root = Path(root)
    path = root / (day + '.json')
    result = json.loads(path.read_text(encoding='utf-8')) if path.exists() else {
        'schema_version': 1, 'date': day, 'captured_at': stamp.isoformat(),
        'source': 'eastmoney', 'pools': {}, 'gaps': [],
    }
    result['gaps'] = []
    for kind, endpoint in ENDPOINTS.items():
        existing = result['pools'].get(kind)
        if existing:
            validate_pool(existing['payload'], day)
            if payload_sha(existing['payload']) != existing['sha256']:
                raise ValueError('frozen_pool_digest_mismatch')
            continue
        url = 'https://push2ex.eastmoney.com/' + endpoint + '?' + urlencode({
            'ut': '7eea3edcaed734bea9cbfc24409ed989', 'dpt': 'wz.ztzt',
            'pageindex': 0, 'pagesize': 1000, 'sort': 'fbt:asc', 'date': day.replace('-', ''),
        })
        try:
            with opener(Request(url, headers={'User-Agent': 'Mozilla/5.0',
                                              'Referer': 'https://quote.eastmoney.com/'}), timeout=12) as response:
                raw = response.read()
            payload = json.loads(raw)
            validate_pool(payload, day)
            received = clock().astimezone(timezone(timedelta(hours=8)))
            if received.date().isoformat() != day:
                raise ValueError('pool_received_on_wrong_day')
            raw_path = root / (day + '-' + kind + '.json')
            _write(raw_path, raw)
            result['pools'][kind] = {
                'endpoint': endpoint, 'url': url, 'payload': payload,
                'sha256': payload_sha(payload), 'raw_sha256': hashlib.sha256(raw).hexdigest(),
                'raw_path': raw_path.name, 'received_at': received.isoformat(),
            }
        except (OSError, ValueError) as exc:
            result['gaps'].append(kind + ':' + type(exc).__name__ + ':' + str(exc)[:160])
    _write(path, (json.dumps(result, ensure_ascii=False, indent=2) + '\n').encode('utf-8'))
    return result


def main():
    from .config import Config
    from .request_cache import daily_lock
    from .store import Store
    from .limit_board import materialize

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--date', default=now().date().isoformat())
    parser.add_argument('--collect', action='store_true')
    parser.add_argument('--refresh-themes', action='store_true')
    args = parser.parse_args()
    cfg = Config.load()
    path = cfg.path('store.path')
    with daily_lock(path) as acquired, Store(path) as store:
        if not acquired:
            print(json.dumps({'date': args.date, 'status': 'busy', 'reason': 'daily_batch_running'}))
            return
        if args.collect:
            calendar = json.loads(store.get_meta('mairui_calendar:' + args.date[:4]) or '{}')
            if not calendar.get('days'):
                raise SystemExit('calendar_unverified: no collection')
            if args.date not in calendar['days']:
                print(json.dumps({'date': args.date, 'status': 'closed'}))
                return
            collect(args.date, store.path.parent / 'limit-board-source')
        if args.refresh_themes:
            from .industry import sync_tags
            from .mairui import MairuiClient, MairuiError
            try:
                sync_tags(store, MairuiClient.from_config(cfg), cfg, kinds=['chgn'])
            except (OSError, ValueError, MairuiError) as exc:
                # A missing concept mapping must not discard the frozen closing list.
                print(json.dumps({'theme_refresh': 'failed', 'error': type(exc).__name__}))
        result = materialize(store, args.date)
        print(json.dumps({'date': result['date'], 'status': result['status'],
                          'archive': str(store.path.parent / 'limit-board' / (args.date + '.json'))}))


if __name__ == '__main__':
    main()
