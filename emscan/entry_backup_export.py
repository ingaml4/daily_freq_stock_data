"""Export server polls into versioned sampling evidence, keeping minutes separate."""

import argparse
from datetime import datetime, time, timedelta
import hashlib
import heapq
import tempfile
import json
from pathlib import Path

from .entry_capture_backup import CN, atomic_json, interval


def converted_events(polls, day):
    date = datetime.strptime(day, "%Y-%m-%d").date()
    windows = [(datetime.combine(date, a, CN), datetime.combine(date, b, CN))
               for a, b in ((time(9, 30), time(11, 30)), (time(13), time(14, 57)))]
    previous = {}
    for raw in polls:
        if raw.get("capture_schema") != 2 or raw["trade_date"] != day:
            raise ValueError("wrong backup schema or trade date")
        received, requested = (datetime.fromisoformat(raw[k]) for k in ("received_at", "requested_at"))
        if any(x.utcoffset() is None or x.date() != date for x in (received, requested)) or requested > received:
            raise ValueError("invalid backup receipt timestamps")
        source = raw["source"] + "/server"
        base = dict(schema_version=1, trade_date=day, source=source,
                    received_at=received.isoformat(), raw_ref=raw["raw_ref"])
        if raw["type"] == "minute_poll":
            for row in raw["minutes"]:
                yield "minute", {**base, **row, "type": "minute"}
            continue
        for symbol in raw["requested_symbols"]:
            row = raw["quotes"].get(symbol)
            prior = previous.get((source, symbol))
            previous[source, symbol] = received
            window = next(((a, b) for a, b in windows if a <= received < b), None)
            if not window:
                continue
            start, end = window
            first = max(start, prior) if prior else start
            if first >= received:
                continue
            parsed = isinstance(row, dict)
            good = raw["quote_usability"].get(symbol) == "fresh_displayed_ask"
            fresh = False
            if parsed:
                source_at = datetime.fromisoformat(row["source_at"])
                fresh = (source_at.date() == date and start <= source_at <= received
                         and received - source_at <= timedelta(seconds=15))
            diagnostic = dict(sampling_coverage_version=2, symbol=symbol, scope="quote",
                              transport_ok=raw["transport_success"] is True, symbol_parsed=parsed,
                              quote_usable=good, current_fresh=fresh)
            late = prior is None and requested > start + timedelta(seconds=1)
            stalled = prior is not None and max(start, requested) - max(start, prior) > timedelta(seconds=max(15, interval(requested) + 5))
            if (late or stalled) and first < requested:
                yield "quote", {**base, **diagnostic, "type": "coverage", "start": first.isoformat(),
                               "end": min(requested, end).isoformat(), "complete": False,
                               "reason": "observer_start_or_poll_gap"}
                first = max(first, requested)
            if first < received:
                yield "quote", {**base, **diagnostic, "type": "coverage", "start": first.isoformat(),
                               "end": received.isoformat(), "complete": bool(raw["transport_success"] and parsed),
                               "reason": "scheduled_response_observed" if parsed else "missing_symbol_or_transport_failure"}
            if parsed:
                yield "quote", {**base, **row, "symbol": symbol, "type": "quote"}


def convert(polls, day):
    """Small in-memory compatibility API; production export consumes sorted blocks."""
    quotes, minutes = [], []
    for kind, row in converted_events(sorted(polls, key=lambda r: (r['received_at'], r['source'])), day):
        (minutes if kind == 'minute' else quotes).append(row)
    return quotes, minutes


def write_lines(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256()
    temporary = path.with_suffix('.tmp')
    try:
        with temporary.open('wb') as output:
            for row in rows:
                data = (json.dumps(row, ensure_ascii=False, allow_nan=False) + '\n').encode('utf8')
                output.write(data)
                digest.update(data)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)
    return digest.hexdigest()


def sorted_polls(paths, inputs, directory, block_bytes=4 * 1024 * 1024):
    """Bounded sort runs, stable for equal timestamps across files and lines."""
    runs, block, size, ordinal = [], [], 0, 0
    def flush():
        path = Path(directory) / f'sort-{len(runs)}.jsonl'
        block.sort(key=lambda item: item[0])
        write_lines(path, block)
        runs.append(path)
        block.clear()
    for path in sorted(paths):
        digest = hashlib.sha256()
        with path.open('rb') as stream:
            for number, raw in enumerate(stream, 1):
                digest.update(raw)
                row = json.loads(raw)
                row['raw_ref'] = f'server-backup:{path.name}:{number}'
                # Retained in immutable raw logs and their SHA, unused by conversion.
                row.pop('raw_response', None)
                key = [row['received_at'], row['source'], ordinal]
                ordinal += 1
                block.append([key, row])
                size += len(json.dumps(row, ensure_ascii=False).encode('utf8'))
                if size >= block_bytes:
                    flush()
                    size = 0
        inputs[path.name] = digest.hexdigest()
    if block:
        flush()
    def read(path):
        with path.open(encoding='utf8') as stream:
            for line in stream:
                yield json.loads(line)
    for _, row in heapq.merge(*(read(path) for path in runs), key=lambda item: item[0]):
        yield row


def export(input_dir, day, quote_out, minute_out):
    paths = sorted(input_dir.glob('polls-*.jsonl'))
    if not paths:
        raise ValueError('no captured backup poll files')
    quote_out.parent.mkdir(parents=True, exist_ok=True)
    minute_out.parent.mkdir(parents=True, exist_ok=True)
    inputs, counts = {}, {'quote': 0, 'minute': 0}
    digests = {kind: hashlib.sha256() for kind in counts}
    with tempfile.TemporaryDirectory(prefix='entry-export-', dir=quote_out.parent) as directory, \
            tempfile.TemporaryDirectory(prefix='entry-minutes-', dir=minute_out.parent) as minute_directory:
        files = {'quote': Path(directory) / 'quote.jsonl',
                 'minute': Path(minute_directory) / 'minute.jsonl'}
        with files['quote'].open('wb') as quotes, files['minute'].open('wb') as minutes:
            outputs = {'quote': quotes, 'minute': minutes}
            for kind, row in converted_events(sorted_polls(paths, inputs, directory), day):
                data = (json.dumps(row, ensure_ascii=False, allow_nan=False) + '\n').encode('utf8')
                outputs[kind].write(data)
                digests[kind].update(data)
                counts[kind] += 1
        # Each output is complete before becoming visible; manifest is published last.
        files['quote'].replace(quote_out)
        files['minute'].replace(minute_out)
    summary = {'trade_date': day, 'sampling_coverage_version': 2, 'input_sha256': inputs,
               'quote_events': counts['quote'], 'minute_events': counts['minute'],
               'quote_sha256': digests['quote'].hexdigest(), 'minute_sha256': digests['minute'].hexdigest(),
               'minute_policy': 'separate_Tencent_source_do_not_silently_mix_with_Snowball'}
    atomic_json(quote_out.with_suffix('.manifest.json'), summary)
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--date", required=True)
    parser.add_argument("--quote-out", type=Path, required=True)
    parser.add_argument("--minute-out", type=Path, required=True)
    args = parser.parse_args()
    summary = export(args.input, args.date, args.quote_out, args.minute_out)
    print(json.dumps(summary))



if __name__ == "__main__":
    main()
