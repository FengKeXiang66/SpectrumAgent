"""Explicit generation only. Contract tests compare the committed artifact read-only."""
import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src-python'))
from spectrumagent.contracts.schema_v3 import export_schema


def main():
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument('--check', action='store_true', help='Compare the committed schema without writing it')
    args = parser.parse_args()
    target = ROOT / 'docs/contracts/schema_v3.schema.json'
    expected = json.dumps(export_schema(), ensure_ascii=False, sort_keys=True, indent=2) + '\n'
    if args.check:
        if not target.is_file() or target.read_text(encoding='utf-8') != expected:
            raise SystemExit('V3 schema is missing or stale. Run scripts/update_contract_v3_schema.py to regenerate it.')
        print('V3 schema matches the committed contract.')
        return
    target.write_text(expected, encoding='utf-8', newline='\n')
    print('Generated docs/contracts/schema_v3.schema.json; review and run read-only tests.')


if __name__ == '__main__':
    main()
