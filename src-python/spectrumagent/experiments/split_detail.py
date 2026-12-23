"""Bounded, display-only split evidence. Never store spectra or raw group identifiers."""
from collections import Counter
import json
from pathlib import PureWindowsPath
import re

ROLES = (('train', '训练'), ('test', '测试'))


def display(value):
    value = ' '.join(str(value).split())
    return '已隐藏' if re.search(r'[\\/]|[A-Za-z]:', value) else value[:100]


def _items(rows, result, role):
    items = []
    remaining = 64000  # Keep both sides and display text inside the session event budget.
    for number, name, counts in rows:
        item = dict(number=number, name=display(name), counts={display(k): int(v) for k, v in counts.items()})
        remaining -= len(json.dumps(item, ensure_ascii=False).encode())
        if len(items) == 500 or remaining < 0:
            result['truncated'] = True
            break
        items.append(item)
    result[role + '_items'] = items


def table_split(strategy, classes, splits, *, seed=None, numbers=None, groups=None):
    names = {item['label']: display(item['name']) for item in classes}
    result = dict(strategy=strategy, truncated=False)
    if seed is not None:
        result['seed'] = seed
    for role, _ in ROLES:
        labels, keys = splits[role]
        result[role + '_total'] = len(labels)
        if not classes:
            result[role+'_range']=[float(min(labels)),float(max(labels))]

        counts = Counter(labels) if classes else {}
        result[role + '_class_counts'] = {name: counts.get(code, 0) for code, name in names.items()} if classes else {'观测':len(labels)}
        if keys is not None and groups:
            selected = set(keys)
            rows = ((g['number'], f"第 {g['number']} 组", g['counts']) for g in groups if g['id'] in selected)
        else:
            indexes = numbers[role] if numbers is not None else range(1, len(labels) + 1)
            rows = ((int(i), f'第 {i} 行', {names[y] if classes else '观测': 1}) for i, y in zip(indexes, labels))
        _items(rows, result, role)
    return result


def image_split(document, manifest=None):
    result = dict(strategy='工作台按图片编号划分', truncated=False)
    if not manifest and document.get('split_seed') is not None:
        result.update(strategy='工作台按实物及批次划分' if document.get('isolation_goal') == 'batch'
                      else '工作台按实物关联组划分', seed=document['split_seed'])
    if manifest:
        result['strategy'] = ('外部显式配对' if manifest.get('source_kind') == 'explicit_pairs' else
                              '按批次划分' if manifest.get('group_by') == 'batch' else
                              '按原图划分' if manifest.get('one_image_one_sample') else '按实物划分')
        if type(manifest.get('seed')) is int:
            result['seed'] = manifest['seed']
    for role, title in ROLES:
        if manifest:
            rows = [(i, PureWindowsPath(row['hdr']).stem, dict.fromkeys(row['labels'], 1))
                    for i, row in enumerate(manifest['rows'], 1) if row['split'] == title]
        else:
            refs = {m['roi_ref'] for m in document[role]['members']}
            rows = [(r['number'], r['name'], r['counts']) for r in document['workspace_selection'] if r['roi_ref'] in refs]
        counts = Counter(display(name) for _, _, labels in rows for name in labels)
        result[role + '_total'] = len(rows)
        result[role + '_class_counts'] = dict(counts)
        _items(rows, result, role)
    return result


def describe_split(detail, *, images, workspace):
    unit = '幅' if images else '行'
    summary = detail['strategy']
    if 'seed' in detail:
        summary += f" · 种子 {detail['seed']}"
    if images:
        summary += '（各类按含该类标注的图片数统计）'
    lines = []
    for role, title in ROLES:
        counts = '、'.join(f'{k} {v}' for k, v in detail[role + '_class_counts'].items())
        summary += f" · {title} {detail[role + '_total']} {unit}（{counts}）"
        available = 30000
        for item in detail[role + '_items']:
            name = (f"第 {item['number']} 张 · " if images else '') + item['name']
            counts = '、'.join(f'{k} {v}' + (' 像元' if workspace else ' 行' if not images else ' 幅')
                              for k, v in item['counts'].items())
            line = f'[{title}] {name} · {counts}'
            available -= len(line.encode())
            if available < 0:
                lines.append('…其余明细已折叠')
                break
            lines.append(line)
    if detail['truncated']:
        lines.append('仅展示部分明细，汇总按全部数据计算。')
    return summary, lines
