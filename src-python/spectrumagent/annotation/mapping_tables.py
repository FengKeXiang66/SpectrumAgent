"""Bounded, inert table readers. Row and column positions are one-based."""
from dataclasses import dataclass
import csv
from hashlib import sha256
from io import BytesIO, StringIO
from pathlib import PurePosixPath
import re
from zipfile import ZipFile, BadZipFile
from zlib import error as CompressionError

from lxml import etree

from spectrumagent.data import DataError
from .folders import norm, stamp, stale


LIMIT = 16 * 1024 * 1024
MAX_ROWS, MAX_COLUMNS = 50000, 128


def invalid():
    return DataError('MAPPING_TABLE', '表格无法安全读取或过大，请选择其他表格或改用名称规则')


def read_bytes(path):
    before = stamp(path)
    if before[2] > LIMIT:
        raise invalid()
    with path.open('rb') as stream:
        data = stream.read(LIMIT + 1)
    if len(data) != before[2] or before != stamp(path):
        raise stale()
    return data, sha256(data).hexdigest()


def _xml(book, name):
    info = book.getinfo(name)
    if info.file_size > 2 * LIMIT:
        raise invalid()
    root = etree.fromstring(book.read(info), etree.XMLParser(
        resolve_entities=False, no_network=True, load_dtd=False, recover=False))
    if root.getroottree().docinfo.doctype:
        raise invalid()
    return root


def _position(address):
    match = re.fullmatch(r'([A-Z]{1,3})([1-9][0-9]{0,6})', address)
    if not match:
        raise invalid()
    col = 0
    for char in match[1]:
        col = col * 26 + ord(char) - 64
    return int(match[2]), col


def _text(node):
    return ''.join(t.text or '' for t in node.iter('{*}t'))


def _sheet(book, part, check):
    strings, masks = [], []
    if 'xl/sharedStrings.xml' in book.namelist():
        strings = [_text(s) for s in _xml(book, 'xl/sharedStrings.xml').findall('{*}si')]
    if 'xl/styles.xml' in book.namelist():
        styles = _xml(book, 'xl/styles.xml')
        formats = {f.get('numFmtId'): f.get('formatCode', '').split(';')[0]
                   for f in styles.findall('{*}numFmts/{*}numFmt')}
        masks = [formats.get(f.get('numFmtId'), '') for f in styles.findall('{*}cellXfs/{*}xf')]
    sheet = _xml(book, part)
    cells = {}
    for i, cell in enumerate(sheet.iter('{*}c')):
        if i % 512 == 0:
            check()
        if i >= 500000:
            raise invalid()
        kind = cell.get('t', 'n')
        value = cell.findtext('{*}v') or ''
        if cell.find('{*}f') is not None or kind in ('e', 'b', 'd'):
            continue  # Never trust a cached formula or turn an error into a class.
        if kind == 'inlineStr':
            value = _text(cell)
        elif kind == 's':
            if not value.isdecimal():
                raise invalid()
            value = strings[int(value)]
        elif kind == 'n' and value:
            mask = masks[int(cell.get('s', '0'))] if masks else ''
            if re.fullmatch(r'[0-9]+(?:\.0+)?', value):
                value = value.partition('.')[0]
                if re.fullmatch('0{2,64}', mask):
                    value = value.zfill(len(mask))
        if value.strip():
            cells[_position(cell.get('r', ''))] = value
    expanded = 0
    for merge in sheet.findall('{*}mergeCells/{*}mergeCell'):
        first, last = map(_position, merge.get('ref', '').split(':'))
        r, c = first
        if last[0] < r or last[1] < c:
            raise invalid()
        expanded += (last[0]-r+1)*(last[1]-c+1)
        if expanded > 100000:
            raise invalid()
        if first in cells:
            for y in range(r, last[0]+1):
                for x in range(c, last[1]+1):
                    cells.setdefault((y, x), cells[first])
    height = max((r for r, _ in cells), default=0)
    width = max((c for _, c in cells), default=0)
    if height > MAX_ROWS or width > MAX_COLUMNS or height * width > 1000000:
        raise invalid()
    return [[cells.get((r, c), '') for c in range(1, width+1)] for r in range(1, height+1)]


def _csv(data, check):
    encoding = 'utf-16' if data.startswith((b'\xff\xfe', b'\xfe\xff')) else 'utf-8-sig'
    try:
        text = data.decode(encoding)
    except UnicodeDecodeError:
        text = data.decode('gb18030')
    try:
        dialect = csv.Sniffer().sniff(text[:8192], delimiters=',;\t|')
    except csv.Error:
        dialect = csv.excel
    rows, width = [], 0
    for i, row in enumerate(csv.reader(StringIO(text, newline=''), dialect, strict=True)):
        if i % 512 == 0:
            check()
        width = max(width, len(row))
        if i >= MAX_ROWS or width > MAX_COLUMNS or width * (i+1) > 1000000:
            raise invalid()
        rows.append(row)
    return [row + [''] * (width-len(row)) for row in rows]


@dataclass
class Table:
    version: str
    sheets: list[str]
    sheet: str
    rows: list[list[str]]

    def columns(self, header, height):
        if header < 1 or height < 1 or header+height-1 > len(self.rows):
            raise invalid()
        return [' · '.join(dict.fromkeys(s.strip() for s in values if s.strip())) or f'列{i}'
                for i, values in enumerate(zip(*self.rows[header-1:header-1+height]), 1)]

    def headers(self):
        options = []
        for i, row in enumerate(self.rows[:20], 1):
            fields = set(norm(v) for v in row if v.strip())
            if fields:
                score = sum(5 for v in fields if role(v)) + min(5, len(fields))
                options.append((score, i))
        return [i for _, i in sorted(options, key=lambda x: (-x[0], x[1]))[:5]]

    def inspect(self, header=0, height=1, offset=0):
        candidates = self.headers()
        header = header or next(iter(candidates), 1)
        names = self.columns(header, height)
        start = header + height - 1
        fields = []
        for i, name in enumerate(names):
            values = [r[i] for r in self.rows[start:start+100] if r[i].strip()]
            kind = ('空' if not values else '数字文本' if all(v.isdecimal() for v in values)
                    else '日期' if all(re.fullmatch(r'\d{4}[-.]\d\d?[-.]\d\d?', v) for v in values) else '文本')
            fields.append(dict(column=i+1, name=name[:100], kind=kind, role=role(name)))
        return dict(sheets=self.sheets, sheet=self.sheet, headers=candidates, header=header,
                    height=height, fields=fields, records=len(self.rows)-start,
                    samples=[dict(row=i+1, cells=[s[:64] for s in row[:12]])
                             for i, row in enumerate(self.rows[start+offset:start+offset+5], start+offset)])


def role(name):
    for key, pattern in (
        ('material', r'材质|材料|material|matière|werkstoff|素材|재질'),
        ('key', r'编码|编号|代号|代码|貨号|コード|코드|code|sku|identifier|\bid\b|nummer|código'),
        ('category', r'品类|类别|名称|分類|分类|标签|品名|category|class|label|name|type|nom\b|名称|종류')):
        if re.search(pattern, norm(name)):
            return key
    return ''


def read(path, sheet='', check=lambda: None):
    try:
        data, version = read_bytes(path)
        check()
        if path.suffix.lower() == '.csv':
            if sheet not in ('', 'CSV'):
                raise stale()
            table = Table(version, ['CSV'], 'CSV', _csv(data, check))
        else:
            with ZipFile(BytesIO(data)) as book:
                if (len(book.filelist) > 2048 or len(set(book.namelist())) != len(book.filelist)
                        or sum(item.file_size for item in book.filelist) > LIMIT * 4):
                    raise invalid()
                links = {r.get('Id'): r.get('Target', '') for r in _xml(book, 'xl/_rels/workbook.xml.rels')
                         if r.get('TargetMode', 'Internal') == 'Internal' and r.get('Type', '').endswith('/worksheet')}
                parts = {}
                for item in _xml(book, 'xl/workbook.xml').findall('{*}sheets/{*}sheet'):
                    rid = next((v for k, v in item.attrib.items() if k.endswith('}id')), '')
                    if rid in links:
                        part = str(PurePosixPath('xl') / links[rid]).lstrip('/')
                        if '..' in part.split('/') or not part.startswith('xl/worksheets/'):
                            raise invalid()
                        parts[item.get('name')] = part
                if not parts or len(parts) > 128:
                    raise invalid()
                sheet = sheet or next(iter(parts))
                if sheet not in parts:
                    raise stale()
                table = Table(version, list(parts), sheet, _sheet(book, parts[sheet], check))
        if any(len(v) > 2048 or '\0' in v for row in table.rows for v in row):
            raise invalid()
        return table
    except (OSError, RuntimeError, ValueError, IndexError, TypeError, KeyError, BadZipFile,
            csv.Error, etree.XMLSyntaxError, OverflowError, CompressionError, EOFError) as exc:
        raise invalid() from exc
