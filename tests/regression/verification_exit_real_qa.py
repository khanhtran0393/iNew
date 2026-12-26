"""Run the original verification CLI against real SQLite snapshots, without providers."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile


ROOT = Path(__file__).resolve().parents[2]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--scenario', choices=('passed', 'blocked'), default='blocked')
    args = parser.parse_args()
    work = Path(tempfile.mkdtemp(prefix='verification-exit-', dir=ROOT / 'output'))
    data = work / 'data'
    data.mkdir()
    original = ROOT / 'data/ak_news.db'
    with sqlite3.connect(original.as_uri() + '?mode=ro', uri=True) as source:
        with sqlite3.connect(data / 'ak_news.db') as copied:
            source.backup(copied)
            if args.scenario == 'blocked':
                # A disabled saved local voice is a real prerequisite failure, not an API replacement.
                saved = copied.execute("SELECT value FROM app_settings WHERE key='default_video_voice'").fetchone()
                assert saved and saved[0].startswith('profile:'), 'Need the original saved local voice'
                changed = copied.execute('UPDATE voice_profiles SET is_active=0 WHERE id=?',
                                         (int(saved[0].split(':')[1]),)).rowcount
                assert changed == 1, 'Need an existing saved voice profile in the original data'
    for name in ('.secret_key', 'flow_config.json', 'flow_accounts.json'):
        if (ROOT / 'data' / name).is_file():
            shutil.copy2(ROOT / 'data' / name, data / name)
    snapshot_before = hashlib.sha256((data / 'ak_news.db').read_bytes()).hexdigest()
    env = dict(os.environ, DATA_ROOT_PATH=str(data), DATABASE_URL='sqlite:///' + (data / 'ak_news.db').as_posix(),
               PYTHONDONTWRITEBYTECODE='1', PYTHONUTF8='1', PYTHONIOENCODING='utf-8')
    command = [sys.executable, '-B', str(ROOT / 'run_verification.py')]
    process = subprocess.run(command, cwd=ROOT, env=env, capture_output=True, text=True,
                             encoding='utf-8', timeout=180,
                             creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    (work / 'cli.log').write_text(process.stdout + '\nSTDERR:\n' + process.stderr, encoding='utf-8')
    result = json.loads(process.stdout)
    expected = 2 if args.scenario == 'blocked' else 0
    evidence = {'scenario': args.scenario, 'actual_exit': process.returncode, 'expected_exit': expected,
                'status': result['status'], 'summary': result['summary'], 'work': str(work)}
    print(json.dumps(evidence, ensure_ascii=False), flush=True)
    (work / 'result.json').write_text(json.dumps(evidence, indent=2), encoding='utf-8')
    assert process.returncode == expected, 'CLI must distinguish blocked prerequisites from passing checks'
    assert result['status'] == ('blocked' if expected == 2 else 'passed_selected_checks')
    provenance = result['provenance']
    assert provenance['code_unchanged_during_check'] is True
    assert len(provenance['code_before']['sha256']) == 64
    assert provenance['code_before'] == provenance['code_after']
    assert len(provenance['input_snapshot_sha256']) == 64
    assert result['returncode'] == expected and result['worker_returncode'] == expected
    report = data / 'verification' / result['id'] / 'result.json'
    assert json.loads(report.read_text(encoding='utf-8')) == result, 'Saved evidence must match the CLI result'
    assert hashlib.sha256((data / 'ak_news.db').read_bytes()).hexdigest() == snapshot_before
    print('VERIFICATION_EXIT_AND_PROVENANCE_PASSED', flush=True)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
