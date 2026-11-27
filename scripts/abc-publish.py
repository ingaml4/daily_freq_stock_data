"""Publish verified, dated market evidence to the personal site's research view."""

import argparse
from contextlib import nullcontext
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import subprocess
import shlex
import tarfile
import tempfile


CN = timezone(timedelta(hours=8))
COMMON = ("schema_version", "type", "trade_date", "symbol", "source", "received_at")
FIELDS = {
    "opening": ("source_at", "open_price", "auction_verified", "auction_shares", "quantity_verified", "previous_close", "price_basis_status", "price_basis_verified"),
    "minute": ("label", "end", "close", "complete", "low"),
    "quote": ("source_at", "ask_price", "ask_shares", "quantity_verified", "price", "previous_close", "price_basis_status", "price_basis_verified"),
    "sector": ("key", "membership_version", "source_at", "expected", "fresh", "up", "median_pct"),
    "coverage": ("start", "end", "scope", "complete", "reason", "sampling_coverage_version",
                 "transport_ok", "symbol_parsed", "quote_usable", "current_fresh"),
}


def normalize_events(path, trade_date, candidates, target):
    count, digest = 0, hashlib.sha256()
    with path.open(encoding='utf-8-sig') as stream, target.open('wb') as output:
        for line_number, line in enumerate(stream, start=1):
            if not line.strip():
                continue
            event = json.loads(line)
            kind = event.get('type')
            if kind not in FIELDS:
                continue
            if event['schema_version'] != 1 or event['trade_date'] != trade_date:
                raise ValueError(f'Unexpected evidence date or schema at line {line_number}')
            if kind == 'coverage' and event['source'] == 'Snowball batch/quote.json':
                continue
            ticker = event['symbol']
            if ticker not in candidates and not (kind == 'sector' and ticker is None):
                continue
            reduced = {key: event[key] for key in COMMON}
            for key in FIELDS[kind]:
                if key in event and isinstance(event[key], (str, int, float, bool, type(None))):
                    reduced[key] = event[key]
            reduced['raw_ref'] = f'{path.name}#L{line_number}'
            raw = (json.dumps(reduced, ensure_ascii=False, allow_nan=False) + '\n').encode('utf8')
            output.write(raw)
            digest.update(raw)
            count += 1
    if not count:
        raise ValueError('No eligible evidence rows available to publish')
    return digest.hexdigest(), count


def publish(folder, cutoff, *, reuse_retained=False):
    config_bytes = (folder / "candidate-config.json").read_bytes()
    config = json.loads(config_bytes)
    if config.get("publishable", True) is not True or config.get("study_kind") == "capture_retest":
        raise ValueError("A capture-only retest cannot be published as a D+1 study")
    state = json.loads((folder / "state.json").read_bytes())
    trade_date = config["trade_date"]
    day = date.fromisoformat(config["source_date"]).isoformat()
    if (trade_date != folder.name or state["trade_date"] != trade_date or
            state["state"] not in ("complete", "failed", "interrupted") or
            cutoff.date() < date.fromisoformat(trade_date) or
            (cutoff.date().isoformat() == trade_date and cutoff.hour < 15)):
        raise ValueError("Only terminal capture evidence after market close can be published")
    archive = (folder / "source-opportunities.json").read_bytes()
    if hashlib.sha256(archive).hexdigest() != config["source_sha256"] or json.loads(archive)["date"] != day:
        raise ValueError("Frozen candidate archive no longer matches the manifest")
    with tempfile.TemporaryDirectory(prefix='entry-transfer-', dir=folder.parent) as directory:
        evidence = Path(directory) / 'events.jsonl'
        evidence_digest, count = normalize_events(folder / 'evidence.jsonl', trade_date,
                                                  {row['ticker'] for row in config['candidates']}, evidence)
        if reuse_retained:
            payload = nullcontext(subprocess.DEVNULL)
        else:
            transfer = Path(directory) / 'research.tar.gz'
            with tarfile.open(transfer, 'w:gz') as bundle:
                for path, name in ((folder / 'source-opportunities.json', 'source-opportunities.json'),
                                   (evidence, 'events.jsonl'),
                                   (folder / 'candidate-config.json', 'candidate-config.json')):
                    bundle.add(path, arcname=name, recursive=False)
            payload = transfer.open('rb')
        command = shlex.join([
            'sudo', '-n', 'systemd-run', '--quiet', '--wait', '--pipe', '--collect', '--uid=admin',
            '--working-directory=/home/admin/daily_freq_stock_data', f'--unit=emscan-entry-publish-{day}',
            '-p', 'CPUQuota=80%', '-p', 'CPUWeight=25', '-p', 'IOWeight=25',
            '-p', 'Nice=10', '-p', 'IOSchedulingClass=best-effort', '-p', 'IOSchedulingPriority=7',
            '-p', 'MemoryHigh=512M', '-p', 'MemoryMax=640M', '-p', 'RuntimeMaxSec=165s',
            '--setenv=OPENBLAS_NUM_THREADS=1', '--setenv=OMP_NUM_THREADS=1',
            '--setenv=MKL_NUM_THREADS=1', '--setenv=NUMEXPR_NUM_THREADS=1',
            '/bin/python3', '-m', 'emscan.entry_minute_import', '--day', day,
            '--as-of', cutoff.isoformat(), '--archive-sha256', config['source_sha256'],
            '--events-sha256', evidence_digest,
            '--config-sha256', hashlib.sha256(config_bytes).hexdigest(),
            *(['--reuse-retained'] if reuse_retained else []),
        ])
        with payload as source:
            result = subprocess.run(
                ['ssh', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=8', 'Personal-Website', command],
                stdin=source, text=True, encoding='utf-8', capture_output=True, timeout=180,
            )
    if result.returncode != 0:
        raise RuntimeError("Personal site research import did not complete: " + result.stderr[-1000:])
    report = json.loads(result.stdout)
    if (report["signal_date"] != day or report["entry_date"] != trade_date or
            datetime.fromisoformat(report["as_of"]) != cutoff or
            report["local_events_sha256"] != evidence_digest or
            report["candidate_count"] != len(config["candidates"])):
        raise ValueError("Personal site report date or evidence hash did not match")
    report["transferred_rows"] = 0 if reuse_retained else count
    report["normalized_rows"] = count
    report["capture_state"] = state["state"]
    with tempfile.NamedTemporaryFile(dir=folder, mode="w", encoding="utf-8", delete=False) as stream:
        json.dump(report, stream, ensure_ascii=False, indent=2)
        temporary = Path(stream.name)
    try:
        os.replace(temporary, folder / "published.json")
    finally:
        temporary.unlink(missing_ok=True)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", required=True, type=date.fromisoformat, help="Capture date D+1")
    parser.add_argument("--state-dir", default=Path(".xueqiu-watch"), type=Path)
    parser.add_argument("--reuse-retained", action="store_true", help="Replay the exactly matching input already on the site")
    args = parser.parse_args()
    print(json.dumps(publish(args.state_dir / "abc-minute-capture" / args.date.isoformat(),
                             datetime.now(CN) - timedelta(seconds=5),
                             reuse_retained=args.reuse_retained), ensure_ascii=False))


if __name__ == "__main__":
    main()
