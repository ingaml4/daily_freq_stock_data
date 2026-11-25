import io
import json
import sys
from datetime import datetime

import pytest
import requests

from emscan.config import Config
from emscan.limit_board_source import collect, main, payload_sha, validate_pool
from emscan.request_cache import daily_lock
from emscan.store import Store
from emscan.web import serve

DAY = '2026-11-23'


def payload(codes=('000001',)):
    return {'data': {'qdate': 20261123, 'tc': len(codes),
                     'pool': [{'c': code, 'lbc': 1} for code in codes]}}


def test_frozen_same_day_pools_do_not_refetch_and_preserve_raw(tmp_path):
    calls = []
    raw = json.dumps(payload(), indent=3).encode()
    def fetch(request, **kwargs):
        calls.append(request.full_url)
        return io.BytesIO(raw)
    clock = lambda: datetime.fromisoformat(DAY + 'T15:10:00+08:00')
    first = collect(DAY, tmp_path, opener=fetch, clock=clock)
    assert len(calls) == 2 and not first['gaps']
    assert first['pools']['sealed']['sha256'] == payload_sha(payload())
    assert (tmp_path / (DAY + '-sealed.json')).read_bytes() == raw
    assert collect(DAY, tmp_path, opener=fetch, clock=clock) == first
    assert len(calls) == 2


def test_no_historical_or_intraday_collection(tmp_path):
    def fetch(*args, **kwargs):
        raise AssertionError('must not request historical or intraday pools')
    for stamp in ('2026-11-24T15:10:00+08:00', '2026-11-23T14:59:59+08:00'):
        with pytest.raises(ValueError, match='only_same_day'):
            collect(DAY, tmp_path, opener=fetch, clock=lambda: datetime.fromisoformat(stamp))


def test_missing_pool_retry_does_not_replace_good_evidence(tmp_path):
    calls = []
    def fetch(request, **kwargs):
        calls.append(request.full_url)
        if 'ZBPool' in request.full_url:
            raise OSError('fixture unavailable')
        return io.BytesIO(json.dumps(payload()).encode())
    clock = lambda: datetime.fromisoformat(DAY + 'T15:10:00+08:00')
    first = collect(DAY, tmp_path, opener=fetch, clock=clock)
    assert first['pools'].keys() == {'sealed'} and first['gaps']
    repaired = collect(DAY, tmp_path, opener=lambda *a, **k: io.BytesIO(json.dumps(payload()).encode()), clock=clock)
    assert repaired['pools']['sealed'] == first['pools']['sealed']
    assert not repaired['gaps'] and 'broken' in repaired['pools']


def test_reject_incomplete_duplicate_or_wrong_day_pools():
    bad = [payload(('000001', '000001')), {'data': {'qdate': 20261120, 'tc': 0, 'pool': []}},
           {'data': {'qdate': 20261123, 'tc': 2, 'pool': [{'c': '000001'}]}}]
    for row in bad:
        with pytest.raises(ValueError):
            validate_pool(row, DAY)


def test_close_collector_shares_daily_job_lock(tmp_path, monkeypatch, capsys):
    path = tmp_path / 'market.sqlite'
    monkeypatch.setattr(Config, 'load', lambda: Config({'store': {'path': str(path)}}, tmp_path))
    monkeypatch.setattr(sys, 'argv', ['limit_board_source', '--date', DAY, '--collect', '--refresh-themes'])
    with daily_lock(path) as acquired:
        assert acquired
        main()
    assert json.loads(capsys.readouterr().out)['status'] == 'busy'
    assert not path.exists()


def test_http_requires_auth_and_reads_only_archive(tmp_path):
    path = tmp_path / 'market.sqlite'
    with Store(path).init_schema():
        pass
    root = tmp_path / 'limit-board'
    root.mkdir()
    saved = {'schema_version': '1.0', 'date': DAY, 'status': 'degraded', 'ladders': [], 'themes': [],
             'generated_at': DAY + 'T15:10:00+08:00'}
    (root / (DAY + '.json')).write_text(json.dumps(saved), encoding='utf-8')
    dist = tmp_path / 'dist'
    dist.mkdir()
    shell = '<html><title>行情工作台</title></html>'.encode()
    (dist / 'index.html').write_bytes(shell)
    server = serve(lambda: Store(path), host='127.0.0.1', port=0, password='test',
                   frontend_dist=dist, blocking=False)
    base = f'http://127.0.0.1:{server.server_port}'
    url = base + '/api/limit-board'
    try:
        assert requests.get(url, timeout=5).status_code == 401
        for query in ('date=', 'date=2026-02-30', f'date={DAY}&date={DAY}', 'oops=1'):
            assert requests.get(url + '?' + query, auth=('', 'test'), timeout=5).status_code == 400
        result = requests.get(url, params={'date': DAY}, auth=('', 'test'), timeout=5).json()
        assert result['date'] == DAY and result['status'] == saved['status']
        assert result['ladders'] == []
        for page in ('/limit-board', '/limit-board/themes', '/limit-board/ladders'):
            page_url = f'{base}{page}?date={DAY}'
            unauthenticated = requests.get(page_url, allow_redirects=False, timeout=5)
            assert unauthenticated.status_code == 303
            assert unauthenticated.headers['Location'] == f'/login?next={page}?date={DAY}'
            response = requests.get(page_url, auth=('', 'test'), timeout=5)
            assert response.status_code == 200 and response.content == shell
    finally:
        server.shutdown()
        server.server_close()
