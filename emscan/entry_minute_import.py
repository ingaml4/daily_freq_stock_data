"""Stream a frozen research bundle into a date-locked, file-backed replay."""

import argparse
from contextlib import contextmanager
from datetime import date, datetime
import gzip
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile

from .entry_evidence_io import file_sha256
from .config import Config
from .request_cache import daily_lock

NAMES = ('source-opportunities.json', 'events.jsonl', 'candidate-config.json')


@contextmanager
def publication_lock(output):
    """Same Linux flock inode as the existing publisher, now before decompression."""
    output.mkdir(parents=True, exist_ok=True)
    with (output / '.publish.lock').open('a+b') as lock:
        if os.name == 'nt':
            import msvcrt
            if lock.seek(0, 2) == 0:
                lock.write(b'0')
                lock.flush()
            lock.seek(0)
            try:
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                raise RuntimeError('publication_busy') from exc
            try:
                yield
            finally:
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise RuntimeError('publication_busy') from exc
            try:
                yield
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)


def receive_bundle(stream, directory):
    seen = set()
    with gzip.GzipFile(fileobj=stream, mode='rb') as decompressed:
        with tarfile.open(fileobj=decompressed, mode='r|') as bundle:
            for member in bundle:
                if member.name not in NAMES or member.name in seen or not member.isfile():
                    raise ValueError('unexpected research bundle member')
                seen.add(member.name)
                with bundle.extractfile(member) as source, (directory / member.name).open('wb') as output:
                    shutil.copyfileobj(source, output, 1024 * 1024)
        # Tar ends before gzip's trailer. Consume to EOF to verify CRC and stream size.
        while decompressed.read(1024 * 1024):
            pass
    if seen != set(NAMES):
        raise ValueError('incomplete research bundle')


def selected(source, target, trade_date, symbols, kinds, sources):
    count = 0
    with source.open('rb') as stream, target.open('wb') as output:
        for raw in stream:
            row = json.loads(raw)
            if (row['schema_version'] != 1 or row['trade_date'] != trade_date or
                    row['source'] not in sources or row['type'] not in kinds):
                raise ValueError('unexpected server backup provenance')
            if row['symbol'] in symbols:
                output.write(raw.rstrip(b'\r\n') + b'\n')
                count += 1
    return count


def merge_backup(directory, config, server):
    """Only commit a merge after both backup files are verified; keep minutes separate."""
    if config.get('sampling_coverage_version') != 2:
        return {'status': 'not_applicable'}, None
    if not any(server.glob('polls-*.jsonl')):
        return {'status': 'no_server_poll_files'}, None
    try:
        with tempfile.TemporaryDirectory(prefix='entry-export-', dir=directory) as temp:
            quotes, minutes = (Path(temp) / name for name in ('quotes.jsonl', 'minutes.jsonl'))
            subprocess.run([sys.executable, '-m', 'emscan.entry_backup_export', '--input', str(server),
                            '--date', config['trade_date'], '--quote-out', str(quotes),
                            '--minute-out', str(minutes)], check=True, capture_output=True, timeout=45)
            info = json.loads(quotes.with_suffix('.manifest.json').read_bytes())
            if (info['trade_date'] != config['trade_date'] or info['sampling_coverage_version'] != 2 or
                    file_sha256(quotes) != info['quote_sha256'] or
                    file_sha256(minutes) != info['minute_sha256']):
                raise ValueError('server backup digest mismatch')
            symbols = {row['ticker'] for row in config['candidates']}
            selected_quotes, selected_minutes = (Path(temp) / name for name in ('selected-q', 'selected-m'))
            quote_count = selected(quotes, selected_quotes, config['trade_date'], symbols,
                                   ('quote', 'coverage'), ('tencent/server', 'sina/server'))
            minute_count = selected(minutes, selected_minutes, config['trade_date'], symbols,
                                    ('minute',), ('tencent-minute/server',))
            merged = directory / 'merged.jsonl'
            with merged.open('wb') as output:
                for path in (directory / 'events.jsonl', selected_quotes):
                    with path.open('rb') as source:
                        shutil.copyfileobj(source, output, 1024 * 1024)
            alternate = None
            if minute_count:
                alternate = directory / 'events-tencent-minute.jsonl'
                with merged.open('rb') as source, alternate.open('wb') as output:
                    for raw in source:
                        row = json.loads(raw)
                        if row['type'] != 'minute' and not (row['type'] == 'coverage' and row.get('scope') == 'minute'):
                            output.write(raw.rstrip(b'\r\n') + b'\n')
                    with selected_minutes.open('rb') as source_minutes:
                        shutil.copyfileobj(source_minutes, output, 1024 * 1024)
            merged.replace(directory / 'events.jsonl')
            return dict(info, status='verified', eligible_quote_events=quote_count,
                        eligible_separate_minute_events=minute_count), alternate
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        return {'status': 'export_failed', 'error': type(exc).__name__}, None


def retain_input(source, target):
    digest = file_sha256(source)
    if target.exists():
        if file_sha256(target) != digest:
            raise ValueError('immutable research input conflict: ' + target.name)
        return
    fd, name = tempfile.mkstemp(prefix='.input-', dir=target.parent)
    try:
        with os.fdopen(fd, 'wb') as output, source.open('rb') as stream:
            shutil.copyfileobj(stream, output, 1024 * 1024)
            output.flush()
            os.fsync(output.fileno())
        os.replace(name, target)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def import_bundle(stream, *, day, as_of, archive_digest, events_digest,
                  db, state_root, published_root, backup_root,
                  reuse_retained=False, config_digest=None):
    if date.fromisoformat(day).isoformat() != day or datetime.fromisoformat(as_of).utcoffset() is None:
        raise ValueError('invalid research date or as-of')
    if reuse_retained and not all(
        isinstance(value, str) and re.fullmatch(r'[a-f0-9]{64}', value)
        for value in (archive_digest, events_digest, config_digest)
    ):
        raise ValueError('retained reuse requires lowercase SHA256 digests for all three inputs')
    output = published_root / day
    with publication_lock(output):
        state_root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix='entry-receive-', dir=state_root) as temp:
            incoming = Path(temp)
            if reuse_retained:
                retained = state_root / day / events_digest
                for name in NAMES:
                    with (retained / name).open('rb') as source, (incoming / name).open('wb') as target:
                        shutil.copyfileobj(source, target, 1024 * 1024)
            else:
                receive_bundle(stream, incoming)
            local_digest = file_sha256(incoming / NAMES[1])
            if local_digest != events_digest:
                raise ValueError('received local events digest mismatch')
            archive = json.loads((incoming / NAMES[0]).read_bytes())
            if file_sha256(incoming / NAMES[0]) != archive_digest or archive['date'] != day:
                raise ValueError('unexpected frozen source day')
            config = json.loads((incoming / NAMES[2]).read_bytes())
            if config_digest is not None and file_sha256(incoming / NAMES[2]) != config_digest:
                raise ValueError('capture config digest mismatch')
            trade_date = config['trade_date']
            if config['source_date'] != day or config['source_sha256'] != archive_digest:
                raise ValueError('frozen config identity mismatch')
            if date.fromisoformat(trade_date).isoformat() != trade_date:
                raise ValueError('invalid capture date')
            if config.get('publishable', True) is not True or config.get('study_kind') == 'capture_retest':
                raise ValueError('capture-only retest cannot be published')
            backup, alternate = merge_backup(incoming, config, backup_root / trade_date)
            event_digest = file_sha256(incoming / NAMES[1])
            folder = state_root / day / event_digest
            folder.mkdir(parents=True, exist_ok=True)
            for name in (*NAMES, *((alternate.name,) if alternate else ())):
                retain_input(incoming / name, folder / name)

        def replay(name, destination):
            # A detached child can only write its unique staging directory. Only the
            # lock-holding parent validates and promotes a completed result.
            destination.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(prefix='.entry-replay-', dir=destination.parent) as temp:
                staged = Path(temp)
                subprocess.run([sys.executable, '-m', 'emscan.entry_minute_report', '--db', str(db),
                                '--archive', str(folder / NAMES[0]), '--archive-sha256', archive_digest,
                                '--events', str(folder / name), '--capture-config', str(folder / NAMES[2]),
                                '--as-of', as_of, '--out', str(staged)],
                               check=True, stdout=subprocess.DEVNULL)
                report = json.loads((staged / 'report.json').read_bytes())
                if (report['signal_date'] != day or report['entry_date'] != trade_date or
                        datetime.fromisoformat(report['as_of']) != datetime.fromisoformat(as_of) or
                        report['archive_sha256'] != archive_digest or
                        report['capture_config_sha256'] != file_sha256(folder / NAMES[2]) or
                        report['events_sha256'] != file_sha256(folder / name) or
                        report['orders_sha256'] != file_sha256(staged / 'orders.json')):
                    raise ValueError('staged replay identity mismatch')
                destination.mkdir(parents=True, exist_ok=True)
                # Report is the commit marker and carries the exact orders SHA.
                os.replace(staged / 'orders.json', destination / 'orders.json')
                os.replace(staged / 'report.json', destination / 'report.json')
                return report

        report = replay('events.jsonl', output)
        if alternate:
            try:
                alternate_out = folder / 'tencent-minute-replay'
                alternate_report = replay('events-tencent-minute.jsonl', alternate_out)
                backup['alternate_replay'] = dict(status='complete', orders_sha256=alternate_report['orders_sha256'],
                                                  events_sha256=alternate_report['events_sha256'])
            except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
                backup['alternate_replay'] = {'status': 'failed', 'error': type(exc).__name__}
        return dict(signal_date=day, entry_date=trade_date, as_of=report['as_of'],
                    candidate_count=report['candidate_count'], planned_exit_reached=report['planned_exit_reached'],
                    orders_sha256=report['orders_sha256'], events_sha256=event_digest,
                    local_events_sha256=local_digest, server_backup=backup)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--day', required=True)
    parser.add_argument('--as-of', required=True)
    parser.add_argument('--archive-sha256', required=True)
    parser.add_argument('--events-sha256', required=True)
    parser.add_argument('--reuse-retained', action='store_true')
    parser.add_argument('--config-sha256')
    parser.add_argument('--config', help='Application config used by the daily run')
    args = parser.parse_args()
    if args.reuse_retained and not args.config_sha256:
        parser.error('--reuse-retained requires --config-sha256')
    os.umask(0o077)
    db = Config.load(args.config).path('store.path').resolve()
    with daily_lock(db) as acquired:
        if not acquired:
            raise RuntimeError('daily_busy')
        print(json.dumps(import_bundle(None if args.reuse_retained else sys.stdin.buffer,
                                      day=args.day, as_of=args.as_of,
                                      archive_digest=args.archive_sha256,
                                      events_digest=args.events_sha256,
                                      config_digest=args.config_sha256,
                                      reuse_retained=args.reuse_retained,
                                      db=db,
                                      state_root=Path.home() / '.local/share/emscan/entry-minute-input',
                                      published_root=db.parent / 'strategy-review/entry-minute',
                                      backup_root=Path.home() / '.local/share/emscan/entry-capture'), ensure_ascii=True))


if __name__ == '__main__':
    main()
