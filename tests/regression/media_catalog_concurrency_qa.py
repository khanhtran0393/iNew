"""Two real processes reconcile one real SQLite snapshot; no fabricated media."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time


def main():
    root = Path(__file__).resolve().parents[2]
    out = root / 'output/productivity-repair/root-independent-review'
    data = out / ('catalog-retest-' + time.strftime('%Y%m%d-%H%M%S'))
    data.mkdir(parents=True)
    with sqlite3.connect('file:' + (root / '.task-backups/productivity-repair-20261207/before-data.db').as_posix() + '?mode=ro', uri=True) as src:
        with sqlite3.connect(data / 'ak_news.db') as dest: src.backup(dest)
    env = {**os.environ, 'DATA_ROOT_PATH': str(data), 'DATABASE_URL': 'sqlite:///' + (data / 'ak_news.db').as_posix(), 'PYTHONIOENCODING': 'utf-8'}
    rounds = []
    for name in ('fresh_table_and_rows', 'existing_table_empty_rows'):
        if name == 'existing_table_empty_rows':
            # Only disposable cache inside this test's isolated snapshot.
            with sqlite3.connect(data / 'ak_news.db') as db: db.execute('delete from media_availability')
        start = time.time() + 4
        code = ("import time,json;from app.database import SessionLocal;from app.services.media_catalog import refresh_availability;"
                f"time.sleep(max(0,{start}-time.time()));db=SessionLocal();t=time.perf_counter();"
                "rows=refresh_availability(db);print(json.dumps({'rows':rows,'seconds':round(time.perf_counter()-t,3)}));db.close()")
        def launch(index):
            result = subprocess.run([sys.executable, '-c', code], env=env, cwd=root, capture_output=True, text=True, encoding='utf-8', timeout=45)
            return {'process': index, 'returncode': result.returncode, 'stdout': result.stdout, 'stderr': result.stderr[-2500:]}
        with ThreadPoolExecutor(max_workers=2) as pool: results = list(pool.map(launch, (1, 2)))
        row = {'case': name, 'passed': all(r['returncode'] == 0 for r in results), 'results': results}; rounds.append(row)
        print(json.dumps(row, ensure_ascii=False), flush=True)
    (out / 'catalog-fixed-concurrent.json').write_text(json.dumps(rounds, ensure_ascii=False, indent=2), encoding='utf-8')
    return 0 if all(row['passed'] for row in rounds) else 1


if __name__ == '__main__': raise SystemExit(main())
