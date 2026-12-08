"""Generate/check the small offline projection used by existing form validators.

No identity mapping or numerical implementation is authored in this projection.
Server discovery remains authoritative for availability and resource validation.
"""
import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'src-python'), str(ROOT)]
from spectrumagent.operator_catalog import CLASSIFICATION_EDITOR, IMAGE_UI


def projection():
    return json.dumps(dict(generated_from='spectrumagent.operator_catalog', catalog_version=1,
                           recipe=list(IMAGE_UI), classification=list(CLASSIFICATION_EDITOR)),
                      ensure_ascii=False, indent=2) + '\n'


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--check', action='store_true')
    args = parser.parse_args()
    path = ROOT / 'src/components/preprocess/operator-surfaces.json'
    expected = projection()
    if args.check:
        if not path.is_file() or path.read_text('utf-8') != expected:
            raise SystemExit('Operator surface projection is stale; run scripts/update_operator_surfaces.py')
        print('Operator surface projection matches shared catalog.')
    else:
        path.write_text(expected, encoding='utf-8')
        print('Operator surface projection regenerated.')
