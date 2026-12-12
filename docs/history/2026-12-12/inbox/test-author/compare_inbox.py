#!/usr/bin/env python3
"""Reproduce the inbox comparison with two pinned CurrierForge scripts."""

import argparse
from contextlib import closing
from datetime import datetime
from hashlib import sha256
import json
import os
from pathlib import Path
import runpy
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from uuid import NAMESPACE_URL, uuid5


RECIPIENT = 'BENCH'
CLOCK = datetime.fromisoformat('2026-12-10T23:59:30+00:00')
CREATE_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0


def call(core, store, *args, seed='query'):
    result = subprocess.run(
        [sys.executable, '-B', str(Path(__file__).resolve()), '--invoke', str(core),
         seed, *args],
        env=dict(os.environ, BUS_DIR=str(store)), capture_output=True, timeout=30,
        creationflags=CREATE_NO_WINDOW,
    )
    if result.returncode:
        raise RuntimeError(f'{args[0]} exited {result.returncode}: {result.stderr!r}')
    return result.stdout


def post(core, store, name, body_file, recipient=RECIPIENT):
    return call(core, store, 'post', '--from', 'FIXTURE', '--to', recipient,
                '--type', 'TASK', '--thread', 'inbox-bench', '--body-file',
                str(body_file), seed=name).strip().decode('ascii')


def measures(parts, events, tokenizer):
    return {
        'events': events,
        'cli_invocations': len(parts),
        'stdout_bytes': sum(map(len, parts)),
        'o200k_base_tokens': (
            sum(len(tokenizer.encode(part.decode('utf-8'), disallowed_special=()))
                for part in parts) if tokenizer is not None else None
        ),
    }


def query_plans(core, store, last_message):
    module = runpy.run_path(str(core))
    with closing(sqlite3.connect(store / module['STORE_NAME'])) as db:
        sequence = db.execute('SELECT sequence FROM events WHERE message_id = ?',
                              (last_message,)).fetchone()[0]
        plans = {}
        for name, value in (('INBOX_PAGE', sequence), ('INBOX_ANCHOR', last_message),
                            ('FETCH_EVENT', last_message)):
            sql = module[name].strip()
            plans[name] = {
                'sql': sql,
                'parameter': value,
                'steps': [row[-1] for row in db.execute('EXPLAIN QUERY PLAN ' + sql,
                                                        (value,))],
            }
    return plans


def compare(base, candidate, root, tokenizer):
    base_store = root / 'base'
    candidate_store = root / 'candidate'
    payload = root / 'payload.txt'
    names = ('short-1', 'short-2', 'short-3', 'long', 'private')
    bodies = (
        'Verify the local checks.\n',
        'Keep the earlier archive for comparison.\n',
        'Koniec rundy. Proceed once the current receipt is saved.\n',
        ('Synthetic support note: verify the current receipt and keep the original.\n'
         'Use a new label only when the existing label has expired.\n') * 450,
        'This payload belongs to another inbox.\n',
    )
    ids = []
    for name, body in zip(names, bodies):
        payload.write_bytes(body.encode('utf-8'))
        ids.append(post(base, base_store, name, payload,
                        'HIDDEN' if name == 'private' else RECIPIENT))
    visible = ids[:-1]
    shutil.copytree(base_store, candidate_store)

    def read(core, store):
        return call(core, store, 'read', '--all-hours', '--to', RECIPIENT)

    def index(*options):
        return call(candidate, candidate_store, 'inbox', '--to', RECIPIENT, *options)

    def fetch(message):
        return call(candidate, candidate_store, 'fetch', message, '--to', RECIPIENT)

    legacy = read(base, base_store)
    assert legacy == read(candidate, candidate_store)
    metadata = index()
    initial = json.loads(metadata)
    assert [row['id'] for row in initial['events']] == visible
    position = initial['position']
    content = [fetch(message) for message in visible]
    assert b''.join(content) == legacy
    legacy_repeat = read(base, base_store)
    empty = index('--after', position)
    assert legacy == legacy_repeat and empty == b''

    payload.write_bytes(b'One newly arrived short task.\n')
    fresh_id = post(base, base_store, 'new', payload)
    assert fresh_id == post(candidate, candidate_store, 'new', payload)
    legacy_with_new = read(base, base_store)
    assert legacy_with_new == read(candidate, candidate_store)
    delta = index('--after', position)
    update = json.loads(delta)
    assert [row['id'] for row in update['events']] == [fresh_id]
    new_content = fetch(fresh_id)
    assert legacy + new_content == legacy_with_new
    assert index('--after', update['position']) == b''
    scenarios = {
        'initial_legacy_full': ([legacy], len(visible)),
        'initial_index_metadata': ([metadata], len(visible)),
        'initial_index_plus_one_selected_short_body': ([metadata, content[0]], len(visible)),
        'initial_index_plus_all_bodies': ([metadata, *content], len(visible)),
        'repeat_after_progress_legacy_full': ([legacy_repeat], len(visible)),
        'repeat_after_progress_index': ([empty], 0),
        'one_new_legacy_full': ([legacy_with_new], len(visible) + 1),
        'one_new_index_metadata': ([delta], 1),
        'one_new_index_plus_new_body': ([delta, new_content], 1),
    }
    return {
        'recipient': RECIPIENT,
        'initial_hidden_events': 1,
        'initial_body_bytes': [len(b.encode('utf-8')) for b in bodies[:-1]],
        'measurements': {key: measures(parts, events, tokenizer)
                         for key, (parts, events) in scenarios.items()},
        'query_plans': query_plans(candidate, candidate_store, visible[-1]),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('base', type=Path)
    parser.add_argument('candidate', type=Path)
    parser.add_argument('--base-sha256', required=True)
    parser.add_argument('--candidate-sha256', required=True)
    args = parser.parse_args()
    base, candidate = args.base.resolve(), args.candidate.resolve()
    for core, expected in ((base, args.base_sha256), (candidate, args.candidate_sha256)):
        if sha256(core.read_bytes()).hexdigest() != expected.lower():
            parser.error(f'SHA-256 mismatch: {core}')
    tokenizer, token_error = None, None
    try:
        import tiktoken

        tokenizer = tiktoken.get_encoding('o200k_base')
    except Exception as error:
        token_error = f'{type(error).__name__}: {error}'
    with tempfile.TemporaryDirectory(prefix='currierforge-inbox-bench-') as scratch:
        result = compare(base, candidate, Path(scratch), tokenizer)
    result.update(base_sha256=args.base_sha256, candidate_sha256=args.candidate_sha256,
                  token_count_error=token_error, sqlite_version=sqlite3.sqlite_version)
    print(json.dumps(result, indent=2))


if __name__ == '__main__':
    if sys.argv[1:2] == ['--invoke']:
        module = runpy.run_path(sys.argv[2])
        entry = module['main']
        stable_id = uuid5(NAMESPACE_URL, f'currierforge-inbox-bench:{sys.argv[3]}')
        entry.__globals__['uuid4'] = lambda: stable_id
        raise SystemExit(entry(sys.argv[4:], now=CLOCK))
    main()
