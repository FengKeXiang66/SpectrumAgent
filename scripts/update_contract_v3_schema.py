"""Explicit generation only. Contract tests compare the committed artifact read-only."""
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src-python'))
from spectrumagent.contracts.schema_v3 import export_schema


if __name__ == '__main__':
    target = ROOT / 'docs/contracts/schema_v3.schema.json'
    target.write_text(json.dumps(export_schema(), ensure_ascii=False, sort_keys=True, indent=2) + '\n', encoding='utf-8')
    print('Generated docs/contracts/schema_v3.schema.json; review and run read-only tests.')
