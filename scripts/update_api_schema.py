"""Regenerate the checked API snapshot using a fresh isolated workspace app."""
import json
import os
from pathlib import Path
import subprocess
import sys
from argparse import ArgumentParser, SUPPRESS
from tempfile import TemporaryDirectory

ROOT=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(ROOT),str(ROOT/'src-python')]


def render(output):
    from backend.paths import AppPaths
    from backend.identity import EngineIdentity
    from spectrumagent.app import create_app

    os.environ['SPECTRUMAGENT_PERMANENT_ROOT'] = str(output/'permanent')
    app = create_app(AppPaths(output/'data'), EngineIdentity())
    (output/'schema.json').write_bytes((json.dumps(app.openapi(), ensure_ascii=False, indent=2)+'\n').encode('utf-8'))

if __name__=='__main__':
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('--check', action='store_true')
    parser.add_argument('--isolated-workspace', type=Path, help=SUPPRESS)
    args = parser.parse_args()
    if args.isolated_workspace:
        render(args.isolated_workspace)
        raise SystemExit(0)
    temporary_root = ROOT/'.runtime'
    temporary_root.mkdir(exist_ok=True)
    with TemporaryDirectory(prefix='api-schema-', dir=temporary_root) as folder:
        # Close the isolated app process before removing Windows SQLite handles.
        subprocess.run([sys.executable, '-B', str(Path(__file__).resolve()), '--isolated-workspace', folder], check=True)
        expected = (Path(folder)/'schema.json').read_bytes()
    snapshot = ROOT/'src-python/spectrumagent/api/openapi.json'
    if args.check:
        if snapshot.read_bytes() != expected:
            raise SystemExit('OpenAPI snapshot differs; run scripts/update_api_schema.py.')
        print('OpenAPI snapshot matches the isolated application.')
    else:
        snapshot.write_bytes(expected)
        print('API snapshot regenerated from isolated application.')
