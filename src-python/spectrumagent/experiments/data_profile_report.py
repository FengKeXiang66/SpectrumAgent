"""Standalone offline HTML report builder for spectral data profiles."""
import base64
from html import escape


SOURCE_LABELS = {
    'project_csv': '项目 CSV',
    'workspace_annotations': '已保存 ENVI 标注',
    'active_draft': '当前草稿训练侧',
}

METRIC_LABELS = (
    ('sam_deg', '光谱角 SAM (°)'),
    ('cosine', '余弦距离 (1 - cos)'),
    ('euclidean', '欧氏距离'),
)

PLOT_LABELS = {
    'mean_curves.png': '均值光谱与总体标准差（原始输入）',
    'band_separability.png': '逐波段可分性（ANOVA F，原始输入）',
    'processed_mean_curves.png': '均值光谱与总体标准差（预处理后）',
    'processed_band_separability.png': '逐波段／分量可分性（ANOVA F，预处理后）',
}


def _num(value) -> str:
    if value is None:
        return '—'
    if isinstance(value, (int, float)):
        return f'{value:.5g}'
    return str(value)


def _data_uri(png_bytes: bytes) -> str:
    return 'data:image/png;base64,' + base64.b64encode(png_bytes).decode('ascii')


def _swatch(color: str, name: str, extra: str = '') -> str:
    safe_color = (color if isinstance(color, str) and len(color) == 7 and color.startswith('#')
                  and all(c in '0123456789abcdefABCDEF' for c in color[1:]) else '#2288cc')
    tail = f' <span class="muted">{escape(extra)}</span>' if extra else ''
    return f'<span class="swatch"><i style="background:{safe_color}"></i>{escape(name)}{tail}</span>'


def _render_matrix(stat: dict, *, ratio: bool) -> str:
    matrix = stat.get('separability' if ratio else 'between') or []
    within = stat.get('within') or []
    if not matrix or not within:
        return ''
    title = '可分性比值矩阵（S）' if ratio else '类间中心距离矩阵'
    closest = stat.get('closest')
    names = [row['name'] for row in within]
    head = ''.join(f'<th scope="col">{escape(name)}</th>' for name in names)
    rows_html = []
    for i, values in enumerate(matrix):
        cells = []
        for j, val in enumerate(values):
            highlighted = bool(closest and {names[i], names[j]} == {closest['first'], closest['second']} and i != j)
            cls = ' class="nearest"' if highlighted else ''
            cells.append(f'<td{cls}>{escape(_num(val))}</td>')
        rows_html.append(f'<tr><th scope="row">{escape(names[i])}</th>{"".join(cells)}</tr>')
    return (f'<div class="table-wrap"><table><caption>{title}</caption>'
            f'<thead><tr><th scope="col">类别</th>{head}</tr></thead>'
            f'<tbody>{"".join(rows_html)}</tbody></table></div>')


def _render_distance_section(distances: dict, distance_note: str | None, *, heading: str) -> str:
    parts = [f'<section><h2>{escape(heading)}</h2>']
    if distance_note:
        parts.append(f'<p class="muted">{escape(distance_note)}</p>')
    if not distances:
        parts.append('</section>')
        return ''.join(parts)
    for key, label in METRIC_LABELS:
        stat = distances.get(key)
        if not stat:
            continue
        parts.append(f'<div class="metric-block"><h3>{escape(label)}</h3>')
        parts.append(f'<p class="muted">{escape(stat["explanation"])}</p>')
        if stat.get('note'):
            parts.append(f'<p class="warn">{escape(stat["note"])}</p>')
        if closest := stat.get('closest'):
            parts.append(
                f'<p class="highlight">可分性比值最低：{escape(closest["first"])} 与 {escape(closest["second"])}'
                f'（S = {escape(_num(closest["ratio"]))}，距离 {escape(_num(closest.get("distance")))}）。'
                '这两类在当前数据中较难区分，仍需以独立测试结果为准。</p>'
            )
        within = stat.get('within') or []
        if within:
            body = ''.join(
                f'<tr><th scope="row">{escape(row["name"])}</th><td>{row["n"]:,}</td>'
                f'<td>{escape(_num(row["mean"]))}</td><td>{escape(_num(row["std"]))}</td>'
                f'<td>{escape(_num(row["median"]))}</td></tr>'
                for row in within
            )
            parts.append(
                '<div class="table-wrap"><table><caption>类内样本到本类中心的距离</caption>'
                '<thead><tr><th scope="col">类别</th><th scope="col">观测数</th>'
                '<th scope="col">均值</th><th scope="col">标准差</th><th scope="col">中位数</th></tr></thead>'
                f'<tbody>{body}</tbody></table></div>'
            )
        parts.append(_render_matrix(stat, ratio=False))
        parts.append(_render_matrix(stat, ratio=True))
        if stat.get('between'):
            parts.append('<p class="muted">可分性比值 S = 类间中心距离 ÷ 两类的类内距离标准差均值；分母过小时显示为「—」。</p>')
        parts.append('</div>')
    parts.append('</section>')
    return ''.join(parts)


def _render_comparison(comparison: dict) -> str:
    if not comparison:
        return ''
    if not comparison.get('available'):
        return (
            '<section><h2>预处理前后对比</h2>'
            f'<p class="warn">无法完成「{escape(comparison["pipeline_label"])}」对比：'
            f'{escape(comparison.get("reason") or "参数或输入不兼容")}。</p></section>'
        )
    parts = [
        '<section><h2>预处理前后对比</h2>',
        f'<p><strong>{escape(comparison["pipeline_label"])}</strong> · '
        f'{escape(comparison.get("training_only_note") or "")}</p>',
        f'<p>输出特征数：{comparison["output_feature_count"]}'
        + (f' · 波长范围 {_num(comparison["output_wavelength_range_nm"][0])}–'
           f'{_num(comparison["output_wavelength_range_nm"][1])} nm'
           if comparison.get('output_wavelength_range_nm') else ' · 按特征／分量序号')
        + '</p>',
    ]
    pair_label = lambda pair: (
        f'{escape(pair["first"])} 与 {escape(pair["second"])}（S = {escape(_num(pair["ratio"]))}）'
        if pair else '无法计算'
    )
    for key, label in METRIC_LABELS:
        stat = (comparison.get('metrics') or {}).get(key)
        if not stat:
            continue
        rows = ''.join(
            f'<tr><th scope="row">{escape(p["first"])} 与 {escape(p["second"])}</th>'
            f'<td>{escape(_num(p["before_distance"]))}</td><td>{escape(_num(p["after_distance"]))}</td>'
            f'<td>{escape(_num(p["before_ratio"]))}</td><td>{escape(_num(p["after_ratio"]))}</td>'
            f'<td>{escape(_num(p["delta_ratio"]))}</td></tr>'
            for p in stat.get('pairs') or []
        )
        parts.append(
            f'<div class="metric-block"><h3>{escape(label)} · 预处理前后变化</h3>'
            f'<p>平均可分性 S：{escape(_num(stat.get("mean_separability_before")))} → '
            f'{escape(_num(stat.get("mean_separability_after")))}（变化 ΔS = '
            f'{escape(_num(stat.get("delta_mean_separability")))}）</p>'
            f'<p>最易混淆类别对：处理前 {pair_label(stat.get("before_closest"))} → '
            f'处理后 {pair_label(stat.get("after_closest"))}</p>'
            '<div class="table-wrap"><table><caption>成对可分性对照</caption>'
            '<thead><tr><th scope="col">类别对</th><th scope="col">处理前距离</th><th scope="col">处理后距离</th>'
            '<th scope="col">处理前 S</th><th scope="col">处理后 S</th><th scope="col">变化 ΔS</th></tr></thead>'
            f'<tbody>{rows}</tbody></table></div></div>'
        )
    parts.append('</section>')
    return ''.join(parts)


def _render_top_bands(stage: dict, *, wavelength_range, heading: str) -> str:
    bands = stage.get('top_bands') or []
    note = stage.get('band_note')
    if not bands and not note:
        return ''
    parts = [f'<section><h2>{escape(heading)}</h2>']
    if note:
        parts.append(f'<p class="muted">{escape(note)}</p>')
    if bands:
        pos_head = '波长 (nm)' if wavelength_range else '特征序号'
        rows = ''.join(
            f'<tr><td>{idx}</td><td>{escape(_num(row["position"]) if wavelength_range else str(row["band"]))}</td>'
            f'<td>{escape(_num(row["score"]))}</td></tr>'
            for idx, row in enumerate(bands, 1)
        )
        parts.append(
            '<div class="table-wrap"><table>'
            f'<thead><tr><th scope="col">排名</th><th scope="col">{pos_head}</th><th scope="col">ANOVA F</th></tr></thead>'
            f'<tbody>{rows}</tbody></table></div>'
        )
        ranges = [r for r in (stage.get('high_score_ranges') or []) if r['first_band'] != r['last_band']]
        if ranges:
            unit = ' nm' if wavelength_range else ''
            joined = '、'.join(f'{_num(r["start"])}–{_num(r["stop"])}{unit}' for r in ranges)
            parts.append(f'<p><strong>相邻高分区间：</strong>{escape(joined)}</p>')
    parts.append('</section>')
    return ''.join(parts)


def _render_annotations(summary: dict, annotation_images: dict[str, bytes]) -> str:
    previews = summary.get('annotation_previews') or []
    note = summary.get('annotation_preview_note')
    omitted = int(summary.get('annotation_previews_omitted') or 0)
    parts = ['<section data-annotation-previews="1"><h2>标注数据截图</h2>']
    if not previews:
        parts.append(f'<p class="muted">{escape(note or "当前体检未附带原图标注截图。")}</p></section>')
        return ''.join(parts)

    legend_map = {}
    has_held_out = False
    for item in previews:
        if item.get('held_out_regions'):
            has_held_out = True
        for cls in item.get('classes') or []:
            legend_map.setdefault(cls['name'], cls['color'])

    legend_html = ''.join(_swatch(color, name) for name, color in legend_map.items())
    if has_held_out:
        legend_html += _swatch('#d2dae2', '虚线浅灰区：留出未参与本次体检')
        legend_html += _swatch('#ffe848', '黄线：空间分界线')
    parts.append(
        '<p class="muted">每张图为「原图伪彩 + 半透明彩色标注填充 + 高对比轮廓描边」，用于直观核对参与本次分布与差异统计的标注区域。</p>'
        f'<div class="legend-bar">{legend_html}</div>'
    )
    if omitted > 0:
        parts.append(f'<p class="warn">为控制离线报告体积，本报告展示前 {len(previews)} 张原图，其余 {omitted} 张已省略。</p>')

    cards = []
    for item in previews:
        png = annotation_images.get(item['file'])
        if not png:
            continue
        shape = item.get('shape') or []
        shape_text = f'{shape[0]} × {shape[1]}' if len(shape) == 2 else ''
        waves = item.get('preview_wavelengths_nm')
        wave_text = f' · 伪彩波段 {" / ".join(_num(w) for w in waves)} nm' if waves else ''
        region_text = (f' · 共 {item["total_regions"]} 个区域'
                       if item.get('total_regions') is not None else '')
        pixel_text = f' · {item.get("total_annotated_pixels", 0):,} 像元'
        class_chips = ''.join(
            _swatch(
                cls['color'],
                cls['name'],
                (f'{cls["regions"]} 区域 / {cls["pixels"]:,} 像元'
                 if cls.get('regions') is not None else f'{cls["pixels"]:,} 像元'),
            )
            for cls in item.get('classes') or []
        )
        item_note = f'<p class="muted">{escape(item["note"])}</p>' if item.get('note') else ''
        cards.append(
            '<figure class="anno-card">'
            f'<img src="{_data_uri(png)}" alt="{escape(item["title"])} 标注叠加截图">'
            f'<figcaption><strong>{escape(item["title"])}</strong>'
            f'<div class="muted">{escape(shape_text + wave_text + region_text + pixel_text)}</div>'
            f'<div class="legend-bar">{class_chips}</div>{item_note}</figcaption></figure>'
        )
    parts.append(f'<div class="anno-grid">{"".join(cards)}</div></section>')
    return ''.join(parts)


def render_html(summary: dict, plot_images: dict[str, bytes], annotation_images: dict[str, bytes]) -> str:
    """Build a complete self-contained offline HTML report for a data profile."""
    source_name = summary.get('source_name') or '数据体检'
    source_label = SOURCE_LABELS.get(summary.get('source_kind', ''), summary.get('source_kind', ''))
    wave_range = summary.get('wavelength_range_nm')
    range_text = f'{_num(wave_range[0])}–{_num(wave_range[1])} nm' if wave_range else '按特征序号'
    sg_text = summary.get('sg_note') or ('波长等距，可直接配置 SG 窗口等参数。' if summary.get('sg_ready') else
               '波长非等距，需先对齐等距网格再做 SG。' if wave_range and summary.get('equidistant') is False else
               '波长轴或波段数暂不满足直接做 SG 的条件。')
    quality = summary.get('quality') or {}

    parts = [
        f'<header><h1>数据分布与差异体检报告 · {escape(source_name)}</h1>',
        f'<p><strong>来源类型：</strong>{escape(source_label)} · '
        f'<strong>体检编号：</strong><code>{escape(summary.get("profile_id", ""))}</code></p>',
        f'<p>{escape(summary.get("source_note") or "")}</p>',
        f'<p class="notice">{escape(summary.get("notice") or "")}。</p></header>',
        '<section><h2>样本概览与质量统计</h2>',
        '<div class="kpi-grid">'
        f'<div class="kpi"><span>有效／总观测数</span><strong>{summary.get("valid_count", 0):,} / {summary.get("total_count", 0):,}</strong></div>'
        f'<div class="kpi"><span>特征数</span><strong>{summary.get("feature_count", 0):,}</strong></div>'
        f'<div class="kpi"><span>光谱轴</span><strong>{escape(range_text)}</strong></div>'
        f'<div class="kpi"><span>类别数</span><strong>{len(summary.get("classes") or [])}</strong></div>'
        '</div>',
        f'<p>{escape(sg_text)}</p>',
    ]
    if summary.get('target_distribution'):
        if summary.get('sampled'):
            parts.append(f'<p class="notice">整体光谱曲线抽样 {int(summary["cap_per_class"]):,} 条。</p>')
    elif summary.get('sampled'):
        parts.append(
            f'<p class="notice">距离、曲线与 ANOVA F 值按类无放回抽样，每类最多 '
            f'{summary.get("cap_per_class", 0):,} 条，随机种子 {summary.get("seed", 42)}。</p>'
        )
    elif summary.get('cap_per_class'):
        parts.append(f'<p class="notice">每类上限 {int(summary["cap_per_class"]):,} 条，使用全部有效观测。</p>')
    if summary.get('imbalanced'):
        parts.append(
            f'<p class="warn">样本分布不平衡，最多类约为最少类的 {escape(_num(summary.get("imbalance_ratio")))} 倍。</p>'
        )
    parts.append(
        '<div class="table-wrap"><table><caption>数据质量检查</caption>'
        '<thead><tr><th scope="col">含 NaN 行</th><th scope="col">含 Inf 行</th>'
        '<th scope="col">零方差行</th><th scope="col">全零行</th><th scope="col">零或极小范数行（距离计算跳过）</th></tr></thead>'
        f'<tbody><tr><td>{quality.get("nan_rows", 0):,}</td><td>{quality.get("inf_rows", 0):,}</td>'
        f'<td>{quality.get("zero_variance_rows", 0):,}</td><td>{quality.get("all_zero_rows", 0):,}</td>'
        f'<td>{quality.get("small_norm_rows", 0):,}</td></tr></tbody></table></div>'
    )

    if target := summary.get('target_distribution'):
        parts.append(
            '<h3>连续目标分布</h3>'
            '<div class="table-wrap"><table><thead><tr>'
            '<th scope="col">有效值</th><th scope="col">均值</th><th scope="col">标准差</th>'
            '<th scope="col">最小</th><th scope="col">中位数</th><th scope="col">最大</th>'
            '<th scope="col">缺失</th><th scope="col">非有限</th></tr></thead><tbody><tr>'
            f'<td>{target.get("n", 0):,}</td><td>{escape(_num(target.get("mean")))}</td>'
            f'<td>{escape(_num(target.get("std")))}</td><td>{escape(_num(target.get("min")))}</td>'
            f'<td>{escape(_num(target.get("median")))}</td><td>{escape(_num(target.get("max")))}</td>'
            f'<td>{target.get("missing", 0):,}</td><td>{target.get("nonfinite", 0):,}</td>'
            '</tr></tbody></table></div>'
        )

    if classes := summary.get('classes') or []:
        rows = ''.join(
            f'<tr><th scope="row">{escape(row["name"])}</th><td>{row["count"]:,}</td>'
            f'<td>{row["fraction"] * 100:.2f}%</td>'
            f'<td>{row["selected_count"]:,} / {row["valid_count"]:,}</td></tr>'
            for row in classes
        )
        parts.append(
            '<div class="table-wrap"><table><caption>各类别观测分布</caption>'
            '<thead><tr><th scope="col">类别</th><th scope="col">观测数</th>'
            '<th scope="col">占比</th><th scope="col">入选／有效</th></tr></thead>'
            f'<tbody>{rows}</tbody></table></div>'
        )
    parts.append('</section>')

    # Annotation screenshots right after overview so users immediately see the annotated samples!
    parts.append(_render_annotations(summary, annotation_images))

    # Plots (mean curves & ANOVA-F)
    plots_html = []
    for name in summary.get('plots') or []:
        png = plot_images.get(name)
        if not png:
            continue
        label = PLOT_LABELS.get(name, name)
        plots_html.append(
            f'<figure class="plot-card"><figcaption>{escape(label)}</figcaption>'
            f'<img src="{_data_uri(png)}" alt="{escape(label)}"></figure>'
        )
    if plots_html:
        parts.append(f'<section><h2>光谱均值曲线与波段可分性图</h2>{"".join(plots_html)}</section>')

    comparison = summary.get('preprocessing_comparison')
    if comparison:
        parts.append(_render_comparison(comparison))

    parts.append(_render_distance_section(
        summary.get('distances') or {},
        summary.get('distance_note'),
        heading='类内与类间光谱距离及可分性（原始输入）',
    ))
    parts.append(_render_top_bands(summary, wavelength_range=wave_range, heading='Top 差异波段（原始输入）'))

    if comparison and comparison.get('available') and comparison.get('processed'):
        processed = comparison['processed']
        proc_range = comparison.get('output_wavelength_range_nm')
        parts.append(_render_distance_section(
            processed.get('distances') or {},
            processed.get('distance_note'),
            heading='类内与类间光谱距离及可分性（预处理后）',
        ))
        parts.append(_render_top_bands(
            processed,
            wavelength_range=proc_range,
            heading='Top 差异波段／分量（预处理后）',
        ))

    css = (
        '*{box-sizing:border-box}'
        'body{font:15px/1.6 -apple-system,BlinkMacSystemFont,"Segoe UI","Microsoft YaHei",sans-serif;'
        'color:#182430;background:#f7f9fb;margin:0;padding:24px}'
        'main{max-width:1180px;margin:0 auto;background:#fff;padding:28px 32px;border-radius:12px;'
        'box-shadow:0 1px 6px rgba(16,36,58,.08)}'
        'h1{margin:0 0 8px;font-size:24px;color:#0f2b46}'
        'h2{margin:28px 0 12px;padding-bottom:6px;border-bottom:2px solid #e4ecf2;font-size:18px;color:#12385b}'
        'h3{margin:18px 0 8px;font-size:16px;color:#1e4468}'
        'section{margin-bottom:22px}'
        '.muted{color:#566778;font-size:13.5px}'
        '.notice{background:#eef6fc;border-left:4px solid #2b7cb3;padding:8px 12px;border-radius:4px}'
        '.warn{background:#fff4e8;border-left:4px solid #c96a1b;padding:8px 12px;border-radius:4px;color:#6e360a}'
        '.highlight{background:#fff8dc;border-left:4px solid #d4961a;padding:8px 12px;border-radius:4px;color:#5c410d}'
        '.kpi-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:12px;margin:12px 0}'
        '.kpi{background:#f3f7fa;border:1px solid #dde6ee;border-radius:8px;padding:10px 14px}'
        '.kpi span{display:block;font-size:12.5px;color:#566778}'
        '.kpi strong{font-size:18px;color:#0f2b46;font-variant-numeric:tabular-nums}'
        '.table-wrap{overflow-x:auto;margin:10px 0 14px}'
        'table{border-collapse:collapse;width:100%;font-size:13.5px;font-variant-numeric:tabular-nums}'
        'caption{text-align:left;font-weight:600;margin-bottom:6px;color:#1e3a56}'
        'th,td{border:1px solid #d7e1ea;padding:6px 10px;text-align:right;white-space:nowrap}'
        'th[scope="row"],th:first-child{text-align:left;background:#f7fafc}'
        'thead th{background:#edf3f8;text-align:center}'
        'td.nearest{background:#fff2cc;color:#68460b;font-weight:600}'
        '.metric-block{margin:14px 0 20px;padding:12px 16px;border:1px solid #e4ecf2;border-radius:8px;background:#fcfdff}'
        '.plot-card{margin:14px 0;padding:12px;border:1px solid #e4ecf2;border-radius:8px;background:#fff}'
        '.plot-card figcaption{font-weight:600;margin-bottom:8px;color:#1e3a56}'
        '.plot-card img{display:block;max-width:100%;height:auto;margin:0 auto}'
        '.legend-bar{display:flex;flex-wrap:wrap;gap:6px 12px;margin:8px 0}'
        '.swatch{display:inline-flex;align-items:center;gap:6px;font-size:13px;background:#f4f7fa;'
        'border:1px solid #dfe7ef;padding:2px 8px;border-radius:999px}'
        '.swatch i{display:inline-block;width:11px;height:11px;border-radius:3px;flex:none;border:1px solid rgba(0,0,0,.2)}'
        '.anno-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(340px,100%),1fr));gap:16px;margin-top:12px}'
        '.anno-card{margin:0;border:1px solid #dbe5ee;border-radius:8px;padding:12px;background:#fbfdff;break-inside:avoid}'
        '.anno-card img{display:block;width:100%;max-height:520px;object-fit:contain;background:#0e1720;border-radius:6px}'
        '.anno-card figcaption{margin-top:8px;font-size:13px}'
        '@media print{body{background:#fff;padding:0}main{box-shadow:none;padding:0}}'
    )
    return (
        '<!doctype html><html lang="zh"><head><meta charset="utf-8">'
        f'<meta name="viewport" content="width=device-width,initial-scale=1">'
        f'<title>数据分布与差异体检报告 · {escape(source_name)}</title>'
        f'<style>{css}</style></head><body><main>{"".join(parts)}</main></body></html>'
    )
