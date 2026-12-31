"""Publish an offline, static report after the AppContainer process has exited."""
from hashlib import sha256
from html import escape
from html.parser import HTMLParser
import re
import stat

from spectrumagent.storage import guard

LIMIT = 10 * 1024 * 1024
CSP = "default-src 'none'; style-src 'unsafe-inline'; img-src data:; base-uri 'none'; form-action 'none'"
TAGS = set("""title style main header footer nav aside section article div span a small strong b i em u
    h1 h2 h3 h4 h5 h6 p sup sub code pre kbd br wbr hr blockquote ol ul li dl dt dd details summary
    table caption colgroup col thead tbody tfoot tr th td mark figure figcaption img time abbr progress meter
    svg g rect circle ellipse line polyline polygon path text tspan defs clippath lineargradient radialgradient
    stop desc marker pattern symbol use mask""".split())
SVG_NAMES = {name.lower(): name for name in
             ('viewBox','clipPath','linearGradient','radialGradient','preserveAspectRatio','gradientUnits',
              'gradientTransform','patternUnits','markerWidth','markerHeight','refX','refY','textLength')}


class InvalidReport(ValueError):
    pass


def check_style(value):
    if re.search(r'@import|expression\s*\(|(?:url|image-set)\s*\((?!#[\w-]+\))|\\|https?://', value, re.I):
        raise InvalidReport('请使用内联样式，不引用外部资源。')


class StaticReport(HTMLParser):
    """Rebuild only passive elements. Apply browser policy before any model content."""
    def __init__(self):
        super().__init__()
        self.parts = []
        self.in_style = False
        self.in_title = False
        self.visible = False

    def handle_starttag(self, tag, attrs):
        if tag in ('html', 'head', 'body', 'meta'):
            return
        if tag not in TAGS:
            raise InvalidReport('报告只能使用静态 HTML、内联样式、SVG 或内嵌 PNG，请移除脚本和外链。')
        self.in_style = tag == 'style'
        self.in_title = tag == 'title'
        rendered = []
        for key, value in attrs:
            value = value or ''
            if key.startswith('on') or key in ('action','formaction','srcset','srcdoc','background','ping'):
                raise InvalidReport('报告含活动内容，请移除事件和外链。')
            if key == 'src':
                if tag != 'img' or not re.fullmatch(r'data:image/png;base64,[A-Za-z0-9+/=\s]+', value):
                    raise InvalidReport('报告图片仅支持内嵌 PNG 或 SVG。')
            elif key in ('href', 'xlink:href'):
                if not re.fullmatch(r'#[\w-]+', value):
                    raise InvalidReport('请移除外部链接。')
            elif key != 'xmlns' and not key.startswith('xmlns:'):
                check_style(value)
            if re.fullmatch(r'[a-z][a-z0-9_:-]*', key):
                rendered.append(f' {SVG_NAMES.get(key,key)}="{escape(value)}"')
        self.parts.append(f"<{SVG_NAMES.get(tag,tag)}{''.join(rendered)}>")

    def handle_endtag(self, tag):
        if tag in TAGS:
            self.parts.append(f'</{SVG_NAMES.get(tag,tag)}>')
        if tag == 'style':
            self.in_style = False
        if tag == 'title':
            self.in_title = False

    def handle_data(self, data):
        if self.in_style:
            check_style(data)
            if '<' in data:
                raise InvalidReport('样式内容无效。')
            self.parts.append(data)
        else:
            if data.strip() and not self.in_title:
                self.visible = True
            self.parts.append(escape(data, quote=False))


def read_file(root, path, *, limit=LIMIT):
    try:
        if root.resolve(strict=True) != root or path.resolve(strict=True) != path or not path.is_relative_to(root):
            raise InvalidReport('报告目录或文件被重定向。')
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not 0 < info.st_size <= limit:
            raise InvalidReport('报告必须是非空常规文件，最大 10 MB。')
        with path.open('rb') as stream:
            data = stream.read(limit+1)
        if len(data) != info.st_size:
            raise InvalidReport('报告大小已变化。')
        return data
    except (OSError, RuntimeError) as exc:
        raise InvalidReport('没有可读取的报告，请先用 Python 写入 REPORT_HTML。') from exc


def render(state, sandbox, html_path):
    if html_path != 'work/report.html':
        raise InvalidReport('报告必须写入 REPORT_HTML。')
    data = read_file(sandbox, sandbox / html_path)
    parser = StaticReport()
    try:
        parser.feed(data.decode('utf-8-sig'))
        parser.close()
    except (UnicodeError, AssertionError) as exc:
        raise InvalidReport('请生成格式正确的 UTF-8 HTML。') from exc
    if not parser.visible or parser.in_style or parser.in_title:
        raise InvalidReport('报告缺少有效正文。')
    notes = ['以下为开发集探索结果，供建模参考，不代表独立测试集成绩。' if state.get('evaluate_holdout')
             else '本报告仅基于开发集探索生成，供建模参考，不代表独立测试集结果']
    labels = state.get('local_label_map')
    if labels:
        notes.append('类别对照：' + ' · '.join(f'{k}={v}' for k,v in labels.items()))
    if warning := state['profile'].get('fold_warning'):
        notes.append(warning)
    header = '<br>'.join(escape(note) for note in notes)
    html = ('<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
            f'<meta http-equiv="Content-Security-Policy" content="{CSP}">'
            '<meta name="viewport" content="width=device-width,initial-scale=1"></head><body>'
            '<aside style="display:block!important;background:#edf6f6;color:#16424b;padding:12px 18px;'
            f'font:14px/1.7 sans-serif">{header}</aside>' + ''.join(parser.parts) + '</body></html>').encode()
    if len(html) > LIMIT:
        raise InvalidReport('报告含横幅后超过 10 MB，请精简后再提交。')
    return html


def publish(store, state, sandbox, html_path):
    html = render(state, sandbox, html_path)
    with guard.atomic_output(store.directory(state['run_id']) / 'report.html',
                             kind='EXPLORATION', exclusive=True) as stream:
        stream.write(html)
    state.update(has_html=True, report_sha256=sha256(html).hexdigest())


def holdout_section(result, labels):
    heading = '<h2>留出测试集本机单次盲测结果</h2>'
    if result['status'] != 'succeeded':
        return heading + '<p>盲测未完成。' + escape(result['reason']) + ' 开发集报告已保留。</p>'
    parts = [heading, '<strong>AI 退场后本机单次盲测，未用于调参；该留出集已参与本轮评估</strong>',
             f'<p>共 {result["n"]} 条留出观测，按冻结方案原顺序展示，未回传模型。</p>']
    if result['test_usage'] != 'independent_test':
        parts.append('<p>草稿标为开发验证，不代表独立测试成绩。</p>')
    columns = (('accuracy', '准确率'), ('macro_f1', 'Macro-F1'), ('balanced_accuracy', '平衡准确率')) if labels else (
        ('rmse', 'RMSE'), ('r2', 'R²'), ('mae', 'MAE'))
    parts.append('<table><thead><tr><th>方案</th>' + ''.join(f'<th>{name}</th>' for _,name in columns)
                 + '</tr></thead><tbody>')
    for row in result['candidates']:
        parts.append('<tr><th>' + escape(row['name']) + '</th>')
        for key, _ in columns:
            value = '未定义' if row[key] is None else format(row[key], '.5f')
            parts.append(f'<td>{value}</td>')
        parts.append('</tr>')
    parts.append('</tbody></table>')
    if labels:
        names = [escape(labels[str(k)]) for k in range(1, len(labels)+1)]
        for row in result['candidates']:
            parts.append('<h3>' + escape(row['name']) + '</h3><div style="overflow:auto">'
                         '<table style="width:auto;font-size:13px"><thead><tr><th>真值 ↓ ／ 预测 →</th>'
                         + ''.join(f'<th>{name}</th>' for name in names) + '<th>召回率</th></tr></thead><tbody>')
            for label, counts, recall in zip(names, row['confusion'], row['recall'], strict=True):
                rate = '未定义' if recall is None else format(recall, '.2%')
                parts.append(f'<tr><th>{label}</th>' + ''.join(f'<td>{n}</td>' for n in counts)
                             + f'<td>{rate}</td></tr>')
            parts.append('</tbody></table></div>')
    return ''.join(parts)


def attach_holdout(store, state):
    path = store.directory(state['run_id']) / 'report.html'
    data = read_file(store.root, path)
    if sha256(data).hexdigest() != state['report_sha256']:
        raise InvalidReport('报告已发生变化。')
    block = holdout_section(state['holdout'], state['local_label_map'])
    html = data.replace(b'<body>', ('<body><section style="padding:16px;border:2px solid #137982">'
                        + block + '</section>').encode(), 1)
    if len(html) > LIMIT:
        raise InvalidReport('合并后的报告过大。')
    with guard.atomic_output(path, kind='EXPLORATION') as stream:
        stream.write(html)
    state['report_sha256'] = sha256(html).hexdigest()
