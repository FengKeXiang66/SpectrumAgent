"""Pure workbench membership and isolation checks. No spectra or database access."""
from collections import defaultdict
from copy import deepcopy

from uuid import UUID, uuid5

ROLES = ('train', 'test')


def isolation_reason(report):
    """Describe the blocking condition without disclosing group members."""
    if report.get('protected'):
        return 'sealed'
    if report.get('shared_objects'):
        return 'shared_objects'
    if report.get('unknown'):
        return 'missing_object_ids'
    if report.get('band_tuned') or report.get('exposed'):
        return 'test_previously_used'
    return 'not_independent'


def members(document):
    return {m['roi_ref']: m for role in ROLES for m in (document.get(role) or {}).get('members', [])}


def identities(row, region_ids=None):
    """Include partial declarations in edges, but never count them as complete."""
    mapping = row.get('identity', {})
    regions = mapping.get('regions', {})
    ids = row.get('regions', [])
    keys = [item['region_id'] for item in ids if region_ids is None or item['index'] in region_ids]
    result = {}
    for field in ('object_id', 'batch'):
        values = [mapping.get(field) or regions.get(key, {}).get(field) for key in keys] or [mapping.get(field)]
        result[field] = {v for v in values if v}
        result[field + '_missing'] = not all(values)
    return result


def components(rows, goal):
    parent = {row['number']: row['number'] for row in rows}
    edges = defaultdict(list)

    def root(key):
        while parent[key] != key:
            parent[key] = parent[parent[key]]
            key = parent[key]
        return key

    for row in rows:
        number = row['number']
        values = identities(row)
        keys = [('source', row.get('source_hash') or row['cube_id'])]
        keys.extend(('object', v) for v in sorted(values['object_id']))
        if goal == 'batch':
            keys.extend(('batch', v) for v in sorted(values['batch']))
        for key in keys:
            linked = edges[key]
            if linked:
                a, b = root(number), root(linked[0])
                parent[max(a, b)] = min(a, b)
            linked.append(number)
    groups = defaultdict(list)
    for key in sorted(parent):
        groups[root(key)].append(key)
    return list(groups.values()), edges


def audit(document, *, exposed=()):
    rows = document['workspace_selection']
    goal = document.get('isolation_goal', 'object')
    groups, edges = components(rows, goal)
    if hasattr(exposed, 'groups'):
        # May include a bridge image outside this numbered selection.
        groups = sorted(sorted(group) for group in exposed.groups.values())
    by_ref = {r['roi_ref']: r for r in rows}
    classes = {c['name'] for c in document['classes']}
    sides, counts, missing, sets = {}, {}, {}, {}
    spatial = False
    for role in ROLES:
        objects, batches, labels = set(), set(), set()
        unknown, no_batch, numbers = [], [], set()
        for m in (document.get(role) or {}).get('members', []):
            row = by_ref[m['roi_ref']]
            n = row['number']
            numbers.add(n)
            labels.update(k for k, v in row['counts'].items() if v)
            ids = None
            if plan := m.get('region_split'):
                spatial |= bool(plan.get('spatial'))
                held = set(plan['test_ids'])
                ids = held if role == 'test' else {r['index'] for r in row.get('regions', [])} - held
            values = identities(row, ids)
            objects.update(values['object_id'])
            batches.update(values['batch'])
            if values['object_id_missing']:
                unknown.append(n)
            if values['batch_missing']:
                no_batch.append(n)
        sides[role] = numbers
        missing[role] = sorted(classes - labels)
        sets[role] = objects, batches
        counts[role] = dict(images=len(numbers), objects=len(objects), batches=len(batches),
                            groups=sum(bool(numbers.intersection(g)) for g in groups),
                            unknown=sorted(unknown), no_batch=sorted(no_batch), covered=sorted(labels))
    train, test = sides.values()
    shared = bool(train & test)
    crossed = [g for g in groups if train.intersection(g) and test.intersection(g)]
    overlap = [len(a & b) for a, b in zip(*sets.values())]
    reasons, advice, conflicts = [], [], []
    for (kind, _), numbers in edges.items():
        if train.intersection(numbers) and test.intersection(numbers) and len(numbers) > 1:
            conflicts.append(dict(kind=kind, numbers=sorted(numbers)))
    unknown = sorted(set(counts['train']['unknown'] + counts['test']['unknown']))
    no_batch = sorted(set(counts['train']['no_batch'] + counts['test']['no_batch']))
    adjacent = {str(r['number']): r['touching_edges'] for r in rows if shared and 'touching_edges' in r}
    if shared:
        reasons.append(('空间分界' if spatial else '随机区域留出') + '共用原图，邻近区域与邻域窗口可能相关，未验证缓冲距离，仅作开发验证。')
        if adjacent:
            reasons.append(f'两侧前景像元共享 {sum(adjacent.values())} 条边，零接触也不能证明空间独立。')
    if overlap[0]:
        reasons.append(f'两侧共有 {overlap[0]} 个已声明实物。')
    if any(c['kind'] == 'source' for c in conflicts):
        reasons.append('训练和测试存在重复数据来源。')
    if overlap[1]:
        reasons.append(f'两侧共有 {overlap[1]} 个采集批次。' + ('跨批次目标不允许交叉。' if goal == 'batch' else '不支持跨批次结论。'))
    if crossed and not shared:
        advice.append('按完整关联组重新划分或补充独立来源。')
    if len(groups) < 2:
        reasons.append('只有一个不可拆分组，无法整组留出。')
    if unknown:
        reasons.append(f'{len(unknown)} 张图片缺少完整实物编号。')
        advice.append('补录图片或各有效标注区域的实物编号。')
    if goal == 'batch' and no_batch:
        reasons.append('缺少完整采集批次编号，请先补齐。')
    no_test = not test and document.get('test_usage') == 'none'
    if not test:
        reasons.append('未设留出测试集（仅训练拟合定型，无留出泛化评价）。' if no_test else '尚未留出测试集。')
    if missing['train']:
        reasons.append('训练缺类，请把对应类别留在训练侧。')
    if test and missing['test']:
        reasons.append('测试缺类，缺失类别的召回率不可评价，指标仅反映已覆盖类别。')
    used = set(exposed)
    reused = sorted(n for group in groups if used.intersection(group) for n in group if n in test)
    tuned = sorted(test.intersection(getattr(exposed, 'tuned', ())))
    inconsistent = sorted(getattr(exposed, 'conflicts', ()))
    if inconsistent:
        reasons.append('跨清单来源或区域身份不一致，请核对图片 ' + '、'.join(map(str, inconsistent[:16])) + '。')
    if tuned:
        reasons.append('留出图片 ' + '、'.join(map(str, tuned[:16])) +
                       ' 或关联组已用于推理前景、预处理、SAM 或波段调参、开发验证或可能已读取，仅可开发验证。请另选未使用组。')
    sealed = getattr(exposed, 'sealed', set())
    if set(reused) - set(tuned) - sealed:
        reasons.append('留出组已用于体检、训练、寻优或测试评价，仅可作开发验证。请另留未使用的测试组。')
    blocked = bool(missing['train'] or (not shared and not no_test and (crossed or (goal == 'batch' and no_batch))))
    legacy = any(not r.get('annotation_version') or not r.get('source_hash') for r in rows)
    if legacy:
        reasons.append('旧清单缺少来源或标注版本，请从已保存标注重新建立方案后确认映射。')
    eligible = bool(test and not (blocked or shared or unknown or reused or legacy or inconsistent))
    protected = sorted((train & sealed) | (test & sealed if not eligible or document.get('development_only') else set()))
    if protected:
        blocked = True
        eligible = False
        reasons.append('图片 ' + '、'.join(map(str, protected[:16])) +
                       ' 或关联组已登记或已消费独立测试，不能参与训练、寻优或开发验证。请另选开发图。')
    level = 'blocked' if blocked else 'high' if shared or reused else 'unknown' if not eligible else (
        'warning' if overlap[1] or missing['test'] else 'low')
    title = ('按已声明实物' + ('及批次' if goal == 'batch' else '') + '分组未发现跨组泄漏。'
             if eligible else '数据独立性未验证。')
    return dict(goal=goal, level=level, eligible=eligible, blocked=blocked, shared=shared,
                counts=counts, missing=missing, unknown=unknown, no_batch=no_batch, groups=groups,
                touching_edges=adjacent, crossed=crossed, conflicts=conflicts, shared_objects=overlap[0], shared_batches=overlap[1],
                use_binding=getattr(exposed, 'binding', None), band_tuned=tuned, inconsistent=inconsistent, protected=protected,
                exposed=reused, reasons=reasons, advice=advice, summary=title + ''.join(reasons + advice),
                mapping_version=document.get('mapping_version', 0))


def brief_notices(report, document=None):
    """Concise, user-facing risk notices for the main draft card without internal audit jargon."""
    if not report:
        return []
    notices = []
    has_test = bool((document or {}).get('test')) if document is not None else bool(
        (report.get('counts') or {}).get('test', {}).get('images'))
    no_test = not has_test and (document or {}).get('test_usage') == 'none'
    if report.get('protected'):
        notices.append('部分图片已封存或已用于独立测试，不能参与训练或开发验证，请调整划分。')
    if not report.get('shared') and not no_test:
        conflicts = report.get('conflicts') or []
        if report.get('shared_objects') or any(c.get('kind') == 'object' for c in conflicts):
            notices.append('发现相同实物同时进入训练集和测试集，请调整划分。')
        elif any(c.get('kind') == 'source' for c in conflicts):
            notices.append('发现重复数据来源同时进入训练集和测试集，请调整划分。')
        elif report.get('crossed'):
            notices.append('发现关联组跨训练集和测试集，请调整划分。')
    if (report.get('missing') or {}).get('train'):
        notices.append('训练集缺少部分类别，请将对应类别留在训练集中。')
    if report.get('shared'):
        notices.append('仅训练定型，本次不产生留出测试成绩。' if no_test
                       else '训练与测试共用原图，本次仅作探索性验证。')
    elif no_test:
        notices.append('仅训练定型，本次不产生留出测试成绩。')
    if has_test and (report.get('band_tuned') or report.get('exposed')):
        notices.append('部分测试数据已参与开发，本次结果仅作开发验证。')
    if report.get('unknown'):
        notices.append('未提供完整实物编号，暂无法验证实物独立性。')
    if report.get('goal') == 'batch' and report.get('no_batch'):
        notices.append('按批次隔离缺少完整采集批次编号，请补齐后再做跨批次验证。')
    if has_test and (report.get('missing') or {}).get('test'):
        notices.append('测试集缺少部分类别，指标仅反映已覆盖类别。')
    return list(dict.fromkeys(notices))


def independence_detail(report):
    """Detailed independence breakdown kept inside a collapsible section unless requested."""
    if not report:
        return ''
    counts = report.get('counts') or {}
    goal = '实物及批次隔离' if report.get('goal') == 'batch' else '实物隔离'
    level = {'blocked': '存在阻断冲突', 'high': '仅作探索/开发验证', 'unknown': '独立性未验证',
             'warning': '有限制', 'low': '未发现跨组泄漏'}.get(report.get('level'), '已检查')
    lines = [f'检查结论：{level}（{goal}）']
    if train := counts.get('train'):
        lines.append(f"训练侧：{train.get('images', 0)} 图 · {train.get('objects', 0)} 实物 · {train.get('batches', 0)} 批次")
    if test := counts.get('test'):
        lines.append(f"测试侧：{test.get('images', 0)} 图 · {test.get('objects', 0)} 实物 · {test.get('batches', 0)} 批次")
    if unknown := report.get('unknown'):
        lines.append('缺少实物编号：图片 ' + '、'.join(map(str, unknown[:16])) + ('…' if len(unknown) > 16 else ''))
    if no_batch := report.get('no_batch'):
        lines.append('缺少批次编号：图片 ' + '、'.join(map(str, no_batch[:16])) + ('…' if len(no_batch) > 16 else ''))
    if crossed := report.get('crossed'):
        lines.append('跨侧关联组：' + ' / '.join('、'.join(map(str, group)) for group in crossed[:8]))
    if exposed := sorted(set(report.get('band_tuned') or []) | set(report.get('exposed') or [])):
        lines.append('已参与开发/调参的图片：' + '、'.join(map(str, exposed[:16])))
    if protected := report.get('protected'):
        lines.append('已封存测试图片：' + '、'.join(map(str, protected[:16])))
    if summary := report.get('summary'):
        lines.append('完整说明：' + summary)
    return '\n'.join(lines)


def refresh(document, *, exposed=()):
    result = audit(document, exposed=exposed)
    document['workspace_audit'] = result
    if document.get('test_usage') == 'none' and not document.get('test'):
        document['test_usage'] = 'none'
    else:
        document['test_usage'] = 'independent_test' if result['eligible'] and not document.get('development_only') else 'development_regression'
    return result


def propose(document, goal, fraction, seed):
    from .group_split import physical_test
    rows = document['workspace_selection']
    groups, _ = components(rows, goal)
    if len(groups) < 2:
        raise ValueError('只有一个不可拆分组，请补充独立图片或改用图内探索性验证。')
    if goal == 'batch' and any(identities(r)['batch_missing'] for r in rows):
        raise ValueError('按批次划分前请补齐缺少的批次编号。')
    lookup = {r['number']: r for r in rows}
    options = {g[0]: [dict(labels=lookup[n]['counts']) for n in g] for g in groups}
    labels = sorted(c['name'] for c in document['classes'])
    if any(not any(label in r['counts'] for r in rows) for label in labels):
        raise ValueError('清单缺少训练类别，请补充标注。')
    chosen = physical_test(options, labels, fraction, seed)
    if not chosen:
        raise ValueError('无法同时整组留出并保留全部训练类别，请补充各类独立组。')
    return sorted(n for g in groups if g[0] in chosen for n in g)


def alternatives(document, report, selected):
    """Only offer whole-component repairs with viable training coverage."""
    rows = document['workspace_selection']
    classes = {c['name'] for c in document['classes']}
    crossing = {n for group in report['crossed'] for n in group}
    candidates = [set(selected) | crossing, set(selected) - crossing]
    if report['goal'] == 'batch' and report['no_batch']:
        return []
    candidates.extend(set(group) for group in report['groups'])
    result = []
    for test in candidates:
        if test and test != set(selected) and sorted(test) not in result and classes <= {
                c for r in rows if r['number'] not in test for c in r['counts']}:
            result.append(sorted(test))
        if len(result) == 3:
            break
    return result


def map_rows(document, changes, declaration, token, replace=False):
    draft = deepcopy(document)
    rows = {r['number']: r for r in draft['workspace_selection']}
    seen, issues, matched = {}, defaultdict(list), set()
    for i, item in enumerate(changes, 1):
        n, region = item.get('number'), item.get('region_id')
        row = rows.get(n)
        if not row or region and region not in {r['region_id'] for r in row.get('regions', [])}:
            issues['unmatched'].append(i)
            continue
        fields = {k: v.strip() for k in ('object_id', 'batch') if (v := item.get(k)) and v.strip()}
        if not fields or any(not v.isprintable() or v.casefold() in ('null', 'nan', 'none', 'undefined', 'unknown', '未知')
                             for v in fields.values()):
            issues['empty'].append(i)
            continue
        if (n, region) in seen:
            issues['duplicate' if seen[n, region] == fields else 'conflict'].append(i)
            continue
        seen[n, region] = fields
        matched.add(n)
    if replace:
        for n in matched:
            rows[n].pop('identity', None)
    if declaration:
        for n, row in rows.items():
            mapping = row.setdefault('identity', {})
            if declaration == 'distinct':
                if mapping.get('object_id') or any(v.get('object_id') for v in mapping.get('regions', {}).values()):
                    issues['existing'].append(n)
                    continue
                # The user's explicit distinct declaration authorizes a new opaque ID.
                mapping['object_id'] = '独立声明-' + str(uuid5(UUID(token), row['cube_id']))
            mapping['single'] = True
            matched.add(n)
    for (n, region), fields in seen.items():
        mapping = rows[n].setdefault('identity', {})
        dest = mapping.setdefault('regions', {}).setdefault(region, {}) if region else mapping
        if any(dest.get(k, v) != v for k, v in fields.items()):
            issues['existing'].append(n)
        dest.update(fields)
    for n in sorted(matched):
        row = rows[n]
        mapping = row['identity']
        for field in ('object_id', 'batch'):
            values = {v[field] for v in mapping.get('regions', {}).values() if field in v}
            if (field in mapping and values - {mapping[field]}) or (
                    field == 'object_id' and mapping.get('single') and len(values) > 1):
                issues['inconsistent'].append(n)
        if not row.get('annotation_version') or not row.get('source_hash'):
            issues['legacy'].append(n)
    _, edges = components(list(rows.values()), 'object')
    for (kind, _), numbers in edges.items():
        if kind != 'source' or len(numbers) < 2:
            continue
        objects = {frozenset(identities(rows[n])['object_id']) for n in numbers
                   if not identities(rows[n])['object_id_missing']}
        if len(objects) > 1:
            issues['source'].extend(numbers)
    draft['mapping_version'] = document.get('mapping_version', 0) + 1
    draft.pop('study_selection', None)
    return draft, dict(matched=len(matched), records=len(seen), issues=dict(issues), replace=replace,
                       declaration=declaration, changed=sorted(matched))
