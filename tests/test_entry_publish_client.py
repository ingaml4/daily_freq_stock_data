import hashlib
import json
import runpy
import subprocess
import tarfile
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest


@pytest.mark.parametrize('reuse_retained', (False, True))
def test_publisher_binds_all_inputs_and_only_uploads_when_needed(tmp_path, monkeypatch, reuse_retained):
    module = runpy.run_path(str(Path(__file__).resolve().parents[1] / 'scripts/abc-publish.py'))
    day, trade_date, ticker = '2026-11-13', '2026-11-16', 'SZ000001'
    cutoff = datetime.fromisoformat('2026-11-16T17:15:00+08:00')
    folder = tmp_path / trade_date
    folder.mkdir()
    archive = json.dumps({'date': day}).encode()
    archive_sha = hashlib.sha256(archive).hexdigest()
    config = json.dumps({'trade_date': trade_date, 'source_date': day, 'source_sha256': archive_sha,
                         'candidates': [{'ticker': ticker}]}).encode()
    (folder / 'source-opportunities.json').write_bytes(archive)
    (folder / 'candidate-config.json').write_bytes(config)
    (folder / 'state.json').write_text(json.dumps({'trade_date': trade_date, 'state': 'complete'}))
    event = {'schema_version': 1, 'type': 'quote', 'trade_date': trade_date, 'symbol': ticker,
             'source': 'fixture', 'received_at': trade_date+'T09:30:01+08:00'}
    (folder / 'evidence.jsonl').write_text(json.dumps(event) + '\n')
    normalized = (json.dumps({**event, 'raw_ref': 'evidence.jsonl#L1'}) + '\n').encode()
    event_sha = hashlib.sha256(normalized).hexdigest()

    def remote(command, *, stdin, **kwargs):
        args = command[-1].split()
        assert 'MemoryMax=640M' in args and 'RuntimeMaxSec=165s' in args
        assert args[args.index('--config-sha256') + 1] == hashlib.sha256(config).hexdigest()
        assert args[args.index('--events-sha256') + 1] == event_sha
        assert args[args.index('--archive-sha256') + 1] == archive_sha
        assert ('--reuse-retained' in args) == reuse_retained
        if reuse_retained:
            assert stdin == subprocess.DEVNULL
        else:
            with tarfile.open(fileobj=stdin, mode='r:gz') as bundle:
                assert bundle.extractfile('events.jsonl').read() == normalized
                assert bundle.extractfile('source-opportunities.json').read() == archive
                assert bundle.extractfile('candidate-config.json').read() == config
        return SimpleNamespace(returncode=0, stdout=json.dumps({
            'signal_date': day, 'entry_date': trade_date, 'as_of': cutoff.isoformat(),
            'local_events_sha256': event_sha, 'candidate_count': 1,
        }))

    monkeypatch.setattr(subprocess, 'run', remote)
    receipt = module['publish'](folder, cutoff, reuse_retained=reuse_retained)
    assert receipt['normalized_rows'] == 1
    assert receipt['transferred_rows'] == (0 if reuse_retained else 1)
    assert json.loads((folder / 'published.json').read_bytes()) == receipt
