"""File-backed research evidence; original bytes and stable event order are retained."""

import hashlib
import json
import os
import tempfile
from contextlib import ExitStack
from pathlib import Path



def file_sha256(path):
    digest = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(block)
    return digest.hexdigest()


def atomic_json(path, payload):
    """Exactly json.dumps(indent=2) + newline, hashed while written, not serialized twice."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix='.entry-', suffix='.tmp', dir=path.parent)
    digest = hashlib.sha256()
    try:
        with os.fdopen(fd, 'wb') as stream:
            for text in json.JSONEncoder(ensure_ascii=False, allow_nan=False, indent=2).iterencode(payload):
                data = text.encode('utf8')
                stream.write(data)
                digest.update(data)
            stream.write(b'\n')
            digest.update(b'\n')
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)
    return digest.hexdigest()


class PartitionedEvents:
    """Validate/hash once and spool by symbol; broadcast sector observations keep their order."""

    def __init__(self, path, symbols, directory):
        from .entry_minute_study import iter_events

        self.paths = {symbol: Path(directory) / f'events-{index}.jsonl'
                      for index, symbol in enumerate(sorted(set(symbols)))}
        digest = hashlib.sha256()
        with ExitStack() as stack:
            outputs = {symbol: stack.enter_context(target.open('wb'))
                       for symbol, target in self.paths.items()}
            with Path(path).open('rb') as stream:
                def decoded():
                    for index, raw in enumerate(stream):
                        digest.update(raw)
                        yield raw.decode('utf-8-sig' if index == 0 else 'utf-8')
                for row in iter_events(decoded()):
                    symbol = row.get('symbol')
                    targets = (outputs.values() if symbol is None and row.get('type') == 'sector'
                               else [outputs[symbol]] if isinstance(symbol, str) and symbol in outputs else [])
                    if targets:
                        raw = (json.dumps(row, ensure_ascii=False) + '\n').encode('utf8')
                        for target in targets:
                            target.write(raw)
        self.sha256 = digest.hexdigest()

    def for_symbol(self, symbol):
        from .entry_minute_study import iter_events

        with self.paths[symbol].open(encoding='utf8') as stream:
            yield from iter_events(stream)
