import hashlib
import gzip
import io
import json
import runpy
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

from emscan import entry_backup_export as backup
from emscan import entry_minute_import as importer
from emscan.entry_evidence_io import PartitionedEvents, atomic_json, file_sha256
from emscan.entry_minute_study import read_events
from test_entry_backup_export import poll
from test_entry_minute_study import D, D1, SYMBOL, confirmation_events, opening_events, quote_events, replay


def encoded(rows):
    return b''.join((json.dumps(r, ensure_ascii=False, allow_nan=False) + '\n').encode() for r in rows)


def test_partition_preserves_ties_duplicates_bom_and_full_input_hash(tmp_path):
    rows = opening_events() + confirmation_events() + quote_events()
    rows += [rows[-1], {**rows[0], 'symbol': 'SH600001'},
             dict(schema_version=1, type='sector', symbol=None, key='unrelated')]
    path = tmp_path / 'events.jsonl'
    raw = b'\xef\xbb\xbf' + encoded(rows) + b'\n'
    path.write_bytes(raw)
    spool = PartitionedEvents(path, [SYMBOL, 'SH600001'], tmp_path)
    retained = list(spool.for_symbol(SYMBOL))
    assert retained == [r for r in rows if r['symbol'] in (SYMBOL, None)]
    assert spool.sha256 == hashlib.sha256(raw).hexdigest()
    assert replay(rows) == replay(spool.for_symbol(SYMBOL))
    path.write_bytes(raw + b'{bad}\n')
    with pytest.raises(ValueError, match='invalid evidence JSON'):
        PartitionedEvents(path, [SYMBOL], tmp_path)


def test_json_writer_matches_legacy_bytes_and_failure_keeps_previous(tmp_path):
    path = tmp_path / 'orders.json'
    payload = [{'name': '测试', 'float': 0.12345, 'coverage': [None, True, '\n']}]
    expected = (json.dumps(payload, ensure_ascii=False, allow_nan=False, indent=2) + '\n').encode()
    assert atomic_json(path, payload) == hashlib.sha256(expected).hexdigest()
    assert path.read_bytes() == expected
    with pytest.raises(ValueError):
        atomic_json(path, [{'bad': float('nan')}])
    assert path.read_bytes() == expected
    assert not list(tmp_path.glob('.entry-*'))


def test_backup_external_sort_is_stable_and_exports_identical_bytes(tmp_path, monkeypatch):
    source = tmp_path / 'raw'
    source.mkdir()
    rows = [poll('09:30:05'), poll('09:30:01'), poll('09:30:01'), poll('09:30:03')]
    rows[2]['quotes'][SYMBOL]['ask_shares'] = 77
    rows[0]['raw_response'] = 'unused large raw text' * 500
    original = []
    for index, group in enumerate((rows[:2], rows[2:])):
        path = source / f'polls-{index}.jsonl'
        path.write_bytes(encoded(group))
        original.extend({**r, 'raw_ref': f'server-backup:{path.name}:{i}'} for i, r in enumerate(group, 1))
    original_sha = {p.name: file_sha256(p) for p in source.iterdir()}
    inputs = {}
    sorted_rows = list(backup.sorted_polls(list(source.iterdir()), inputs, tmp_path, block_bytes=1))
    reference = sorted(original, key=lambda r: (r['received_at'], r['source']))
    assert [r['raw_ref'] for r in sorted_rows] == [r['raw_ref'] for r in reference]
    assert all('raw_response' not in r for r in sorted_rows)
    assert inputs == original_sha
    quotes, minutes = backup.convert(original, D1)
    q, m = tmp_path / 'q.jsonl', tmp_path / 'm.jsonl'
    result = backup.export(source, D1, q, m)
    assert q.read_bytes() == encoded(quotes) and m.read_bytes() == encoded(minutes)
    assert result['quote_sha256'] == file_sha256(q)
    assert result['input_sha256'] == original_sha
    (source / 'polls-bad.jsonl').write_text('{bad}\n')
    with pytest.raises(ValueError):
        backup.export(source, D1, q, m)
    assert q.read_bytes() == encoded(quotes)  # no partial replacement


def bundle_bytes(payloads):
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode='w:gz') as bundle:
        for name, data in payloads:
            member = tarfile.TarInfo(name)
            member.size = len(data)
            bundle.addfile(member, io.BytesIO(data))
    return output.getvalue()


def test_receive_stream_and_reject_duplicate_or_truncated_bundle(tmp_path):
    payloads = [(name, b'x' * 15000) for name in importer.NAMES]
    class BoundedInput(io.BytesIO):
        def read(self, count=-1):
            assert 0 < count <= 1024 * 1024
            return super().read(count)
    importer.receive_bundle(BoundedInput(bundle_bytes(payloads)), tmp_path)
    assert all((tmp_path / name).read_bytes() == data for name, data in payloads)
    with pytest.raises(ValueError, match='unexpected'):
        importer.receive_bundle(io.BytesIO(bundle_bytes(payloads + payloads[:1])), tmp_path)
    with pytest.raises((tarfile.ReadError, EOFError)):
        importer.receive_bundle(io.BytesIO(bundle_bytes(payloads)[:25]), tmp_path)
    for missing in (1, 8):
        with pytest.raises(EOFError):
            importer.receive_bundle(io.BytesIO(bundle_bytes(payloads)[:-missing]), tmp_path)
    damaged = bytearray(bundle_bytes(payloads))
    damaged[-8] ^= 1
    with pytest.raises(gzip.BadGzipFile, match='CRC'):
        importer.receive_bundle(io.BytesIO(damaged), tmp_path)


def test_lock_rejects_duplicate_before_read_and_releases_after_process_exit(tmp_path):
    output = tmp_path / D
    script = ('from pathlib import Path; from emscan.entry_minute_import import publication_lock; '
              'import sys;\nwith publication_lock(Path(sys.argv[1])):\n print("locked",flush=True)\n sys.stdin.read()')
    worker = subprocess.Popen([sys.executable, '-c', script, str(output)],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        assert worker.stdout.readline().strip() == 'locked'
        class NoRead:
            def read(self, *args):
                raise AssertionError('busy importer read input')
        with pytest.raises(RuntimeError, match='publication_busy'):
            importer.import_bundle(NoRead(), day=D, as_of=D1+'T15:01:00+08:00', archive_digest='unused',
                                   events_digest='unused',
                                   db=tmp_path/'unused', state_root=tmp_path/'state',
                                   published_root=tmp_path, backup_root=tmp_path/'backup')
        assert not (tmp_path / 'state').exists()
    finally:
        worker.kill()
        worker.communicate(timeout=5)
    with importer.publication_lock(output):
        pass


def test_import_retry_preserves_inputs_and_receipt_identity(tmp_path, monkeypatch):
    archive = json.dumps({'date': D}).encode()
    archive_sha = hashlib.sha256(archive).hexdigest()
    config = {'trade_date': D1, 'source_date': D, 'source_sha256': archive_sha}
    events = encoded(opening_events())
    data = bundle_bytes(list(zip(importer.NAMES, (archive, events, json.dumps(config).encode()))))
    fault = 'raise'
    child_destination = None
    def replay_process(command, **kwargs):
        nonlocal child_destination
        destination = Path(command[command.index('--out') + 1])
        child_destination = destination
        assert destination.parent == tmp_path/'published'
        assert destination.name.startswith('.entry-replay-')
        if fault == 'raise':
            atomic_json(destination / 'orders.json', ['partial child output'])
            raise subprocess.CalledProcessError(1, command)
        digest = atomic_json(destination / 'orders.json', [])
        report = dict(signal_date=D, entry_date=D1, as_of=D1+'T15:01:00+08:00',
                    candidate_count=1, planned_exit_reached=False, orders_sha256=digest,
                    events_sha256=hashlib.sha256(events).hexdigest(), archive_sha256=archive_sha,
                    capture_config_sha256=file_sha256(Path(command[command.index('--capture-config') + 1])))
        if fault:
            report[fault] = D1+'T15:02:00+08:00' if fault == 'as_of' else '0'*64
        atomic_json(destination / 'report.json', report)
    monkeypatch.setattr(importer.subprocess, 'run', replay_process)
    args = dict(day=D, as_of=D1+'T15:01:00+08:00', archive_digest=archive_sha,
                events_digest=hashlib.sha256(events).hexdigest(), db=tmp_path/'unused',
                state_root=tmp_path/'inputs', published_root=tmp_path/'published', backup_root=tmp_path/'backup')
    previous = tmp_path / 'published' / D / 'report.json'
    atomic_json(previous, {'old': 'complete'})
    previous_orders = previous.with_name('orders.json')
    atomic_json(previous_orders, ['old orders'])
    with pytest.raises(subprocess.CalledProcessError):
        importer.import_bundle(io.BytesIO(data), **args)
    assert json.loads(previous.read_bytes()) == {'old': 'complete'}
    assert json.loads(previous_orders.read_bytes()) == ['old orders']
    # A detached old child finishing later still has only its private staging path.
    atomic_json(child_destination / 'orders.json', ['late orphan output'])
    atomic_json(child_destination / 'report.json', {'late': 'orphan'})
    assert json.loads(previous.read_bytes()) == {'old': 'complete'}
    assert json.loads(previous_orders.read_bytes()) == ['old orders']
    input_path = tmp_path/'inputs'/D/hashlib.sha256(events).hexdigest()/'events.jsonl'
    assert input_path.read_bytes() == events
    for fault in ('signal_date', 'entry_date', 'as_of', 'archive_sha256',
                  'capture_config_sha256', 'events_sha256', 'orders_sha256'):
        with pytest.raises(ValueError, match='staged replay identity mismatch'):
            importer.import_bundle(io.BytesIO(data), **args)
        assert json.loads(previous.read_bytes()) == {'old': 'complete'}
        assert json.loads(previous_orders.read_bytes()) == ['old orders']
    fault = None
    first = importer.import_bundle(io.BytesIO(data), **args)
    assert first == importer.import_bundle(io.BytesIO(data), **args)
    assert first['local_events_sha256'] == hashlib.sha256(events).hexdigest()
    assert first['server_backup']['status'] == 'not_applicable'
    input_path.write_bytes(b'conflict')
    with pytest.raises(ValueError, match='immutable research input conflict'):
        importer.import_bundle(io.BytesIO(data), **args)
    assert input_path.read_bytes() == b'conflict'


def test_received_event_digest_checked_before_merge_retention_or_replay(tmp_path, monkeypatch):
    archive = json.dumps({'date': D}).encode()
    digest = hashlib.sha256(archive).hexdigest()
    config = dict(trade_date=D1, source_date=D, source_sha256=digest)
    payload = bundle_bytes(list(zip(importer.NAMES, (archive, encoded(opening_events()), json.dumps(config).encode()))))
    def forbidden(*args, **kwargs):
        raise AssertionError('digest mismatch reached merge or replay')
    monkeypatch.setattr(importer, 'merge_backup', forbidden)
    monkeypatch.setattr(importer.subprocess, 'run', forbidden)
    output = tmp_path/'published'/D
    atomic_json(output/'report.json', {'old': 'complete'})
    with pytest.raises(ValueError, match='received local events digest mismatch'):
        importer.import_bundle(io.BytesIO(payload), day=D, as_of=D1+'T15:01:00+08:00', archive_digest=digest,
                               events_digest='0'*64, db=tmp_path/'unused', state_root=tmp_path/'inputs',
                               published_root=tmp_path/'published', backup_root=tmp_path/'backup')
    assert not (tmp_path/'inputs'/D).exists()
    assert json.loads((output/'report.json').read_bytes()) == {'old': 'complete'}


def retained_inputs(tmp_path):
    archive = json.dumps({'date': D}).encode()
    archive_digest = hashlib.sha256(archive).hexdigest()
    events = encoded(opening_events())
    events_digest = hashlib.sha256(events).hexdigest()
    config = json.dumps(dict(trade_date=D1, source_date=D, source_sha256=archive_digest)).encode()
    payloads = dict(zip(importer.NAMES, (archive, events, config)))
    root = tmp_path / 'inputs'
    folder = root / D / events_digest
    folder.mkdir(parents=True)
    for name, body in payloads.items():
        (folder / name).write_bytes(body)
    args = dict(day=D, as_of=D1+'T15:01:00+08:00', archive_digest=archive_digest,
                events_digest=events_digest, config_digest=hashlib.sha256(config).hexdigest(),
                db=tmp_path/'market.sqlite', state_root=root,
                published_root=tmp_path/'published', backup_root=tmp_path/'backup')
    return folder, payloads, args


def test_reuse_retained_rechecks_merge_and_publishes_identical_result(tmp_path, monkeypatch):
    folder, payloads, args = retained_inputs(tmp_path)
    backup_event = encoded(quote_events()[:1])
    merges = []

    def merge(incoming, config, server):
        assert incoming.parent == args['state_root'] and incoming != folder
        assert all((incoming / name).read_bytes() == body for name, body in payloads.items())
        path = incoming / 'events.jsonl'
        path.write_bytes(path.read_bytes() + backup_event)
        merges.append(incoming)
        return {'status': 'verified', 'eligible_quote_events': 1}, None

    def replay_process(command, **kwargs):
        destination = Path(command[command.index('--out') + 1])
        event_path = Path(command[command.index('--events') + 1])
        assert event_path.read_bytes() == payloads['events.jsonl'] + backup_event
        orders_sha = atomic_json(destination / 'orders.json', [])
        atomic_json(destination / 'report.json', dict(
            signal_date=D, entry_date=D1, as_of=args['as_of'], candidate_count=1,
            planned_exit_reached=False, orders_sha256=orders_sha,
            events_sha256=file_sha256(event_path), archive_sha256=args['archive_digest'],
            capture_config_sha256=args['config_digest'],
        ))

    monkeypatch.setattr(importer, 'merge_backup', merge)
    monkeypatch.setattr(importer.subprocess, 'run', replay_process)
    normal = importer.import_bundle(io.BytesIO(bundle_bytes(payloads.items())), **args)
    publication = args['published_root'] / D
    previous = {name: (publication / name).read_bytes() for name in ('orders.json', 'report.json')}
    resumed = importer.import_bundle(None, reuse_retained=True, **args)
    assert resumed == normal
    assert all((publication / name).read_bytes() == body for name, body in previous.items())
    assert all((folder / name).read_bytes() == body for name, body in payloads.items())
    assert resumed['local_events_sha256'] == args['events_digest']
    assert resumed['events_sha256'] != resumed['local_events_sha256']
    assert len(merges) == 2


@pytest.mark.parametrize('member', importer.NAMES)
def test_reuse_retained_rejects_changed_input_before_merge(tmp_path, monkeypatch, member):
    folder, payloads, args = retained_inputs(tmp_path)
    changed = payloads[member] + b'\n'
    (folder / member).write_bytes(changed)
    publication = args['published_root'] / D
    atomic_json(publication / 'report.json', {'old': 'complete'})

    def forbidden(*args, **kwargs):
        raise AssertionError('invalid retained bytes reached merge or replay')

    monkeypatch.setattr(importer, 'merge_backup', forbidden)
    monkeypatch.setattr(importer.subprocess, 'run', forbidden)
    with pytest.raises(ValueError):
        importer.import_bundle(None, reuse_retained=True, **args)
    assert (folder / member).read_bytes() == changed
    assert json.loads((publication / 'report.json').read_bytes()) == {'old': 'complete'}


@pytest.mark.parametrize('field', ['events_digest', 'archive_digest', 'config_digest'])
def test_retained_digest_path_requires_sha256(tmp_path, field):
    folder, payloads, args = retained_inputs(tmp_path)
    args[field] = '../unsafe'
    with pytest.raises(ValueError, match='requires lowercase SHA256'):
        importer.import_bundle(None, reuse_retained=True, **args)
    assert not args['published_root'].exists()


def test_stream_config_digest_checked_before_merge(tmp_path, monkeypatch):
    folder, payloads, args = retained_inputs(tmp_path)
    args['config_digest'] = '0' * 64

    def forbidden(*args, **kwargs):
        raise AssertionError('wrong config digest reached merge')

    monkeypatch.setattr(importer, 'merge_backup', forbidden)
    with pytest.raises(ValueError, match='capture config digest mismatch'):
        importer.import_bundle(io.BytesIO(bundle_bytes(payloads.items())), **args)
    assert all((folder / name).read_bytes() == body for name, body in payloads.items())


@pytest.mark.parametrize('reuse', [False, True])
def test_import_main_uses_configured_daily_lock_before_input(tmp_path, monkeypatch, reuse):
    config = tmp_path / 'app' / 'config.yaml'
    config.parent.mkdir()
    config.write_text('store:\n  path: ../quotes/custom.sqlite\n', encoding='utf8')
    db = (config.parent / '../quotes/custom.sqlite').resolve()
    argv = ['entry_minute_import', '--config', str(config), '--day', D,
            '--as-of', D1+'T15:01:00+08:00', '--archive-sha256', 'a'*64,
            '--events-sha256', 'b'*64]
    if reuse:
        argv += ['--reuse-retained', '--config-sha256', 'c'*64]
    monkeypatch.setattr(sys, 'argv', argv)

    class NoInput:
        @property
        def buffer(self):
            raise AssertionError('busy main accessed stdin')

    monkeypatch.setattr(sys, 'stdin', NoInput())

    def forbidden(*args, **kwargs):
        raise AssertionError('busy main reached publication or retained files')

    monkeypatch.setattr(importer, 'import_bundle', forbidden)
    with importer.daily_lock(db) as acquired:
        assert acquired
        with pytest.raises(RuntimeError, match='daily_busy'):
            importer.main()
    assert not (db.parent / 'strategy-review').exists()


def test_import_main_holds_daily_lock_and_uses_database_output_parent(tmp_path, monkeypatch, capsys):
    config = tmp_path / 'config.yaml'
    config.write_text('store:\n  path: quotes/custom.sqlite\n', encoding='utf8')
    db = tmp_path / 'quotes/custom.sqlite'
    monkeypatch.setattr(sys, 'argv', [
        'entry_minute_import', '--config', str(config), '--day', D,
        '--as-of', D1+'T15:01:00+08:00', '--archive-sha256', 'a'*64,
        '--events-sha256', 'b'*64, '--config-sha256', 'c'*64, '--reuse-retained',
    ])

    def imported(stream, **kwargs):
        assert stream is None and kwargs['reuse_retained']
        assert kwargs['config_digest'] == 'c'*64
        assert kwargs['db'] == db
        assert kwargs['published_root'] == db.parent / 'strategy-review/entry-minute'
        with importer.daily_lock(db) as acquired:
            assert not acquired
        return {'status': 'complete'}

    monkeypatch.setattr(importer, 'import_bundle', imported)
    importer.main()
    assert json.loads(capsys.readouterr().out) == {'status': 'complete'}
    with importer.daily_lock(db) as acquired:
        assert acquired


def test_staged_normalizer_exact_bytes_and_source_untouched(tmp_path):
    module = runpy.run_path(str(Path(__file__).resolve().parents[1] / 'scripts/abc-publish.py'))
    row = opening_events()[0]
    source, target = tmp_path/'evidence.jsonl', tmp_path/'normalized.jsonl'
    source.write_bytes(encoded([{**row, 'raw_payload': 'excluded'}]))
    before = file_sha256(source)
    digest, count = module['normalize_events'](source, D1, {SYMBOL}, target)
    expected = {k: row[k] for k in module['COMMON']}
    expected.update({k: row[k] for k in module['FIELDS']['quote'] if k in row})
    expected['raw_ref'] = 'evidence.jsonl#L1'
    assert target.read_bytes() == encoded([expected])
    assert digest == file_sha256(target) and count == 1 and before == file_sha256(source)


def test_backup_merge_keeps_primary_and_alternate_order_and_fails_without_partial_append(tmp_path):
    server, incoming = tmp_path/'server', tmp_path/'incoming'
    server.mkdir()
    incoming.mkdir()
    local = encoded(opening_events() + confirmation_events())
    (incoming/'events.jsonl').write_bytes(local)
    minute = confirmation_events()[0]
    sample = {'capture_schema': 2, 'type': 'minute_poll', 'source': 'tencent-minute', 'trade_date': D1,
              'requested_at': minute['received_at'], 'received_at': minute['received_at'],
              'minutes': [{k: v for k, v in minute.items() if k not in ('source', 'type', 'schema_version', 'trade_date')}],
              'raw_response': 'immutable raw chart'}
    polls = [poll('09:30:02'), poll('09:30:04'), sample]
    path = server/'polls-one.jsonl'
    path.write_bytes(encoded(polls))
    original_digest = file_sha256(path)
    reference = [{**r, 'raw_ref': f'server-backup:{path.name}:{i}'} for i, r in enumerate(polls, 1)]
    quotes, minutes = backup.convert(reference, D1)
    config = {'sampling_coverage_version': 2, 'trade_date': D1, 'candidates': [{'ticker': SYMBOL}]}
    result, alternate = importer.merge_backup(incoming, config, server)
    assert result['status'] == 'verified'
    assert (incoming/'events.jsonl').read_bytes() == local + encoded(quotes)
    assert alternate.read_bytes() == encoded(opening_events()) + encoded(quotes) + encoded(minutes)
    assert result['eligible_separate_minute_events'] == 1
    assert original_digest == file_sha256(path)
    (incoming/'events.jsonl').write_bytes(local)
    (server/'polls-bad.jsonl').write_bytes(b'{broken}\n')
    result, alternate = importer.merge_backup(incoming, config, server)
    assert result['status'] == 'export_failed' and alternate is None
    assert (incoming/'events.jsonl').read_bytes() == local


def test_report_cli_partitioned_output_matches_in_memory_reference(tmp_path, monkeypatch):
    from datetime import date, datetime, timedelta
    from emscan import entry_minute_report as module
    from emscan.store import Store
    from test_entry_minute_study import CANDIDATE, prices
    archive = dict(schema_version='1.0', date=D, generated_at=D+'T16:30:00+08:00',
                   provenance={'mode': 'archived'}, candidates=[dict(
                       secid=CANDIDATE['secid'], symbol=SYMBOL, name=CANDIDATE['name'],
                       bar=CANDIDATE['signal_bar'], mainlines=[],
                       modes=[dict(id='C', trigger=10.1, risk=9.6)])])
    source = tmp_path/'source.json'
    source.write_text(json.dumps(archive), encoding='utf8')
    archive_sha = file_sha256(source)
    cfg = dict(source_date=D, trade_date=D1, source_sha256=archive_sha,
               candidates=[dict(ticker=SYMBOL, group='C', trigger=10.1, risk=9.6, boards=[])], boards={})
    config_path = tmp_path/'config.json'
    config_path.write_text(json.dumps(cfg), encoding='utf8')
    rows = opening_events() + confirmation_events() + quote_events()
    events_path = tmp_path/'events.jsonl'
    events_path.write_bytes(encoded(rows))
    db = tmp_path/'market.sqlite'
    with Store(db).init_schema() as st:
        calendar = [(date(2026, 1, 1)+timedelta(days=n)).isoformat() for n in range(365)
                    if (date(2026, 1, 1)+timedelta(days=n)).weekday() < 5]
        st.set_meta('mairui_calendar:2026', json.dumps({'days': calendar}))
        st.upsert_bars([dict(secid=CANDIDATE['secid'], date=day, **bar) for day, bar in prices().items()]
                       + [dict(secid=CANDIDATE['secid'], date='2026-10-01', close=10, volume=100)])
        day, candidates, info = module.read_candidates(source, archive_sha)
        entry_day, config_sha = module.attach_capture_config(config_path, day, archive_sha, candidates)
        cutoff = datetime.fromisoformat(D1+'T09:35:00+08:00')
        expected_report, expected_orders = module.replay_archive(st.conn, day, candidates, rows, cutoff,
                                                                configured_entry_day=entry_day)
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 11, 19, tzinfo=tz)
    monkeypatch.setattr(module, 'datetime', Clock)
    output = tmp_path/'out'
    monkeypatch.setattr(sys, 'argv', ['entry_minute_report', '--db', str(db), '--archive', str(source),
                                    '--archive-sha256', archive_sha, '--events', str(events_path),
                                    '--capture-config', str(config_path), '--as-of', cutoff.isoformat(), '--out', str(output)])
    module.main()
    expected_bytes = (json.dumps(expected_orders, ensure_ascii=False, allow_nan=False, indent=2)+'\n').encode()
    assert (output/'orders.json').read_bytes() == expected_bytes
    expected_report.update(archive_sha256=archive_sha, archive=info, capture_config_sha256=config_sha,
                           events_sha256=file_sha256(events_path), orders_sha256=hashlib.sha256(expected_bytes).hexdigest())
    assert json.loads((output/'report.json').read_bytes()) == expected_report
