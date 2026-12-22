"""Pure matching. The same plan runs for the local editor and the read-only agent."""
from collections import Counter, defaultdict
from dataclasses import dataclass
from itertools import islice
import re
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from spectrumagent.data import DataError
from . import folders
from .folders import norm
from .mapping_tables import role


class Closed(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)


Text = Annotated[str, Field(min_length=1, max_length=100)]
Column = Annotated[int, Field(ge=1, le=128)]


class Rule(Closed):
    source: Literal['directory', 'file'] = 'directory'
    level: int = Field(default=0, ge=0, le=10)  # zero selects the leaf
    method: Literal['full', 'split', 'prefix', 'suffix', 'regex'] = 'full'
    separator: str = Field(default='_', min_length=1, max_length=8)
    index: int = Field(default=0, ge=-20, le=19)
    length: int = Field(default=1, ge=1, le=100)
    pattern: str = Field(default='[0-9]+', max_length=64)

    @model_validator(mode='after')
    def safe(self):
        # One bounded alphabet run only, with optional boundary anchors.
        if self.method == 'regex' and not re.fullmatch(
                r'\^?(?:\\d|\[(?:0-9|a-z|A-Z|_){1,4}\])(?:\+|\{[1-9][0-9]?\})\$?', self.pattern):
            raise ValueError('仅支持单组数字或字母字符集及固定长度')
        return self

    def extract(self, item):
        value = item.file if self.source == 'file' else item.folder(self.level)
        if self.method == 'split':
            parts = value.split(self.separator)
            return parts[self.index] if -len(parts) <= self.index < len(parts) else ''
        if self.method == 'prefix':
            return value[:self.length] if len(value) >= self.length else ''
        if self.method == 'suffix':
            return value[-self.length:] if len(value) >= self.length else ''
        if self.method == 'regex':
            match = re.search(self.pattern, value)
            return match[0] if match else ''
        return value


class Merge(Closed):
    raw: Text
    name: Text


class Override(Closed):
    ref: Text
    basis: str = Field(default='', max_length=64)
    name: Text | None = None
    label_id: Text | None = None
    exclude: bool = False
    reset: bool = False

    @model_validator(mode='after')
    def single(self):
        if sum(map(bool, (self.name, self.label_id, self.exclude, self.reset))) != 1:
            raise ValueError('请指定一个类别或排除')
        return self


class MappingPlan(Closed):
    version: Literal[1] = 1
    basis: str = Field(default='', max_length=64)
    table: str = Field(default='', max_length=64)
    sheet: str = Field(default='', max_length=64)
    header: int = Field(default=1, ge=1, le=50000)
    height: int = Field(default=1, ge=1, le=8)
    key: Column = 1
    target: Column = 2
    rule: Rule = Field(default_factory=Rule)
    normalize: Literal['nfkc_casefold', 'exact'] = 'nfkc_casefold'
    merge: list[Merge] = Field(default_factory=list, max_length=256)
    keep: list[Text] = Field(default_factory=list, max_length=256)
    overrides: list[Override] = Field(default_factory=list, max_length=1000)
    unresolved: Literal['review', 'skip'] = 'review'

    @model_validator(mode='after')
    def distinct(self):
        if (self.table and not self.sheet
                or not self.table and self.sheet or len({norm(x.raw) for x in self.merge}) != len(self.merge)
                or len({x.ref for x in self.overrides}) != len(self.overrides)):
            raise ValueError('字段或覆盖项重复')
        return self


@dataclass(frozen=True)
class Item:
    cube: str
    directory: str
    parts: tuple
    file: str
    group: str
    ref: str

    def folder(self, level):
        if level > len(self.parts):
            return ''
        return self.parts[level-1]


def rules(items):
    for source in ('directory', 'file'):
        levels = [0] if source == 'file' else [0, *range(1, min(4, max(len(i.parts) for i in items)))]
        for level in levels:
            base = Rule(source=source, level=level)
            yield base
            names = {base.extract(i) for i in items}
            for sep in ('_', '-', '.', ' ', '#', '（', '('):
                if any(sep in v for v in names):
                    for index in (0, -1, 1, 2):
                        yield Rule(source=source, level=level, method='split', separator=sep, index=index)
            yield Rule(source=source, level=level, method='regex')


def recommend(items, ref, table, goal='', check=lambda: None):
    """Rank columns by actual join coverage, then header semantics and simplicity."""
    if not ref:
        return MappingPlan(), 0
    options = [(rule, Counter(norm(rule.extract(i)) for i in items)) for rule in rules(items)]
    best, selected = None, None
    for header in table.headers()[:3]:
        fields = table.columns(header, 1)
        if len(fields) < 2:
            continue
        roles = [role(f) for f in fields]
        for pos in range(len(fields)):
            check()
            keys = {norm(row[pos]) for row in table.rows[header:] if row[pos].strip()}
            for rule, counts in options:
                hits = sum(n for k,n in counts.items() if k and k in keys)
                score = (hits, roles[pos] == 'key', sum(bool(r) for r in roles), -header)
                if best is None or score > best:
                    target = max((i for i in range(len(fields)) if i != pos),
                                 key=lambda i: (bool(goal) and roles[i] == goal,
                                                roles[i] == 'material', roles[i] == 'category'))
                    selected = MappingPlan(table=ref, sheet=table.sheet, header=header,
                                           key=pos+1, target=target+1, rule=rule)
                    best = score
    if not selected:
        raise DataError('MAPPING_TABLE', '未找到可匹配的两列，请调整工作表或表头')
    return selected, best[0]


def problem(value, category=False):
    if re.search(r'[\r\n]', value):
        return 'multiple'
    if len(value.strip())>100 or re.search(r'[\x00-\x1f\x7f]', value):
        return 'invalid'
    value = norm(value)
    if value in {'', '-', '--', '?', '未知', '无', '待定', '空', '待确认', '待核对', '不明',
                 '不确定', '其他未知', 'unknown', 'none', 'null', 'nan', 'n/a', 'na', '未分类', '未匹配',
                 '未知类别','未知材质','无法确定','待确认材质','不详','未填写','未标明','unspecified','unclassified'}:
        return 'missing'
    # Descriptors inside a named category are not separate labels. Keep
    # explicit alternatives (including PET/PE) and top-level lists blocked.
    if category and re.match(r'^[^()]+\(', value):
        value = re.sub(r'\([^()]*\)', lambda m: re.sub(r'[,、]', '', m[0]), value)
    if re.search(r'[/\\,，;；、+&|]|(?:\s(?:or|and)\s)|或|混合|多材质|^mixed$', value):
        return 'multiple'
    return ''


def compile_rows(items, plan, table, labels, protected, check=lambda: None, *, basis):
    if plan.basis != basis or any(o.basis != basis for o in plan.overrides):
        raise folders.stale()
    normalize = norm if plan.normalize == 'nfkc_casefold' else str.strip
    lookup = defaultdict(list)
    fields, duplicates, conflicts, missing_keys = [], 0, 0, 0
    if table:
        fields = table.columns(plan.header, plan.height)
        if max(plan.key, plan.target) > len(fields):
            raise DataError('MAPPING_COLUMN', '匹配列或目标列超出表格范围')
        if plan.key==plan.target and role(fields[plan.key-1])!='key':
            raise DataError('MAPPING_COLUMN','仅在按编码分类时可将同一编码列用作匹配列和分类依据')
        start = plan.header + plan.height
        for number, row in enumerate(islice(table.rows, start-1, None), start):
            if number % 512 == 0:
                check()
            key = normalize(row[plan.key-1])
            if key:
                lookup[key].append((number, row))
            elif any(row):
                missing_keys += 1
        duplicates = sum(len(v)>1 for v in lookup.values())
        conflicts = sum(len({norm(row[plan.target-1]) for _,row in v})>1 for v in lookup.values())
    overrides = {o.ref:o for o in plan.overrides}
    if not overrides.keys() <= {key for item in items for key in (item.group,item.ref)}:
        raise folders.stale()
    merge = {norm(m.raw): m.name.strip() for m in plan.merge}
    keep = {norm(v) for v in plan.keep}
    active = {v['id']:v for v in labels if not v['deleted']}
    label_names = folders.foreground_names(active.values())
    names = defaultdict(dict)
    for label in active.values():
        for key in ('name', 'code'):
            names[norm(label[key])][label['id']] = label
    rows, assigned, counts = [], {}, Counter()
    evidence_cache = {}
    attribute_columns = [i for i,f in enumerate(fields,1) if role(f) in ('category','material')]
    category = bool(table and role(fields[plan.target-1]) == 'category')
    evidence_bytes = 0
    for item in items:
        check()
        code = plan.rule.extract(item)
        key = normalize(code)
        matches = lookup.get(key, [])
        raw = matches[0][1][plan.target-1] if matches else '' if table else code
        if key not in evidence_cache:
            conflict = len({norm(r[plan.target-1]) for _,r in matches}) > 1
            evidence = [dict(row=n, code=r[plan.key-1], value=r[plan.target-1],
                             attributes={str(i):r[i-1] for i in attribute_columns})
                        for n,r in matches[:20]]
            evidence_cache[key] = conflict, evidence, len(str(evidence).encode())
        conflict, evidence, size = evidence_cache[key]
        evidence_bytes += size
        if evidence_bytes > 16*1024*1024:
            raise DataError('MAPPING_LIMIT','映射原值过多，请缩小范围或选择更精简的对应表')
        status = 'unmatched' if table and not matches else 'conflict' if conflict else problem(raw, category)
        if not table and folders.kind(raw, label_names=label_names):
            status = 'uncertain'
        name = merge.get(norm(raw), raw.strip())
        status = status or problem(name, category)
        if not status and keep and norm(name) not in keep:
            status = 'excluded'
        original = status
        directory = overrides.get(item.group)
        override = directory if directory and directory.exclude else overrides.get(item.ref) or directory
        manual = bool(override and not override.reset)
        explicit = None
        if manual:
            explicit = override.label_id
            name = active.get(explicit, {}).get('name', '') if explicit else (override.name or '').strip()
            status = 'excluded' if override.exclude else problem(name, category)
            if explicit and explicit not in active:
                raise folders.stale()
        elif not override and item.cube in protected and protected[item.cube].get('basis') == basis:
            prior = protected[item.cube]
            manual = True
            explicit = prior.get('label_id')
            name = active.get(explicit, {}).get('name', '')
            status = 'excluded' if prior['status'] == 'excluded' else (
                'protected' if not name or name != prior['name'] else '')
        if (plan.rule.source == 'directory' and status != 'excluded'
                and not (manual and override and override.ref == item.ref)
                and any(folders.kind(part) in ('混合目录', '背景或参考板')
                        for part in item.directory.split('/'))):
            status = 'uncertain'
        label = None
        if not status:
            candidates = names[norm(name)]
            if explicit:
                label = active[explicit]
            elif len(candidates) > 1:
                status = 'conflict'
            elif candidates:
                label = next(iter(candidates.values()))
            if label:
                name = label['name']
                if label['is_background'] or problem(name, category):
                    status = 'conflict'
            else:
                name = assigned.setdefault(norm(name), name)
        status = status or 'mapped'
        counts[status] += 1
        rows.append(dict(cube=item.cube, group=item.group, ref=item.ref, directory=item.directory, basis=basis,
                         file=item.file, code=code, raw=raw, records=evidence, match_count=len(matches),
                         handling='expect' if status=='mapped' else 'skip' if status=='excluded' else plan.unresolved,
                         status=status, original=original, manual=manual, name=name if status=='mapped' else '',
                         label_id=label['id'] if label and status=='mapped' else None))
    stats = dict(total=len(items), directories=len({i.group for i in items}), counts=dict(counts),
                 matched=counts['mapped'], pending=len(items)-counts['mapped'],
                 hits=sum(bool(r['match_count']) for r in rows) if table else len(items),
                 duplicates=duplicates, conflicts=conflicts, missing_keys=missing_keys)
    return rows, stats, fields
