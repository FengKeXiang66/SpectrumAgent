"""Verified, session-owned result projections; never added to LLM context."""
import base64
from html.parser import HTMLParser
from io import BytesIO
import json
from zipfile import ZipFile, ZIP_DEFLATED

from spectrumagent.data import DataError
from .archive import holdout_summary
from .image_errors import image_errors, supported_roles
from .inputs import independent_duplicate_warning, split_check_text
from .report import split_warning_banner

PLOTS = ('train_input.png', 'train_processed.png', 'test_input.png', 'test_processed.png')
FILES = ('metrics.json', 'curves.json', 'config.json', 'sources.json', *PLOTS)
OPTIONAL_PLOTS = ('wavelength_importance.png',)
REGRESSION_PLOTS = ('regression_scatter.png', 'regression_residuals.png')
OPTIONAL_FILES = ('wavelength_importance.json', *OPTIONAL_PLOTS)
LIMIT = 16 * 1024 * 1024


class ReportImages(HTMLParser):
    def __init__(self):
        super().__init__()
        self.sources = set()

    def handle_starttag(self, tag, attrs):
        if tag == 'img' and (src := dict(attrs).get('src')) and not src.startswith('data:'):
            self.sources.add(src)


def artifact_size(record, name):
    item = (record.get('artifacts') or {}).get(name)
    size = item.get('bytes') if isinstance(item, dict) else None
    if type(size) is not int or size < 0:
        raise DataError('EXPERIMENT_ARTIFACT_NOT_FOUND', f'归档缺少有效的结果文件记录：{name}')
    return size


class ExperimentResults:
    def __init__(self, dialogue):
        self.dialogue, self.service = dialogue, dialogue.service

    def record(self, owner, task_id=None, *, experiment_id=None):
        if experiment_id is None:
            task = self.dialogue.tasks.view(owner, task_id)
            experiment_id = task['experiment_id'] if task['status'] == 'succeeded' else None
        record = self.service.get(experiment_id) if experiment_id else None
        if record is None or record['status'] != 'succeeded':
            error = DataError('EXPERIMENT_RESULT_NOT_READY', '实验尚未成功完成，暂无可展示的完整结果')
            error.status_code = 409
            raise error
        return record

    def read(self, record, name):
        if artifact_size(record, name) > LIMIT:
            raise DataError('EXPERIMENT_RESULT_TOO_LARGE', '该结果文件超过展示、报告导出上限')
        return self.service.artifact(record['experiment_id'], name).read_bytes()

    def image_errors(self, owner, experiment_id, role):
        record = self.record(owner, experiment_id=experiment_id)
        return image_errors(self.service, record, role)

    def summary(self, owner, task_id=None, *, experiment_id=None):
        record = self.record(owner, task_id, experiment_id=experiment_id)
        scores = json.loads(self.read(record, 'metrics.json'))
        checks = record.get('split_checks') or {'status':'unavailable'}
        audit = checks.get('workspace_audit')
        split_text = split_check_text(checks)
        if audit:
            split_text += f" 工作台映射版本 {audit['mapping_version']} · {len(audit['groups'])} 组。" + audit['summary']
            if audit['eligible'] and record['config']['test_usage'] == 'independent_test':
                split_text += '该留出集已完成评价，继续调参须另留独立测试组。'
        reserve = (record['config'].get('workspace_evidence') or {}).get('inference_reserve', [])
        if reserve:
            split_text += ' 仅推理图片（未参与本方案训练与测试）：' + '、'.join(str(r['number']) for r in reserve) + '。'
        optional = {key: record[key] for key in ('wavelength_importance', 'processed_wavelengths_nm') if key in record}
        model = self.service.archive.model_metadata(record['experiment_id'])
        return {**optional, **holdout_summary(record['config']), 'reserved_image_count': len(reserve),
                'task_type': model['task_type'], 'experiment_id': record['experiment_id'], 'name': model['name'],
                'sample_evaluation': self.service.sample_evaluations.view(record['experiment_id']),
                'metrics': scores, 'classes': record['config']['classes'],
                'image_error_roles': supported_roles(record['config']),
                'processed_axis': 'component' if any(step['op'] == 'pca' for step in record['config']['preprocessing']) else 'wavelength_nm',
                'has_importance_plot': OPTIONAL_PLOTS[0] in (record.get('artifacts') or {}),
                'score_definition': model['score_definition'],
                'training_sampling': record['config'].get('training_sampling'),
                'split_checks': checks, 'split_check_text': split_text,
                'split_warning': independent_duplicate_warning(record['config']['test_usage'], checks),
                'model': model}

    def plot(self, owner, task_id, name, *, experiment_id=None):
        if name not in PLOTS + OPTIONAL_PLOTS + REGRESSION_PLOTS:
            raise DataError('EXPERIMENT_ARTIFACT_NOT_FOUND', '只能读取本实验的代表性曲线与关键波段贡献图')
        data = self.read(self.record(owner, task_id, experiment_id=experiment_id), name)
        if len(data) > 4 * 1024 * 1024:
            raise DataError('EXPERIMENT_RESULT_TOO_LARGE', '图像超过界面展示上限，请核对实验产物')
        return {'name': name, 'png_base64': base64.b64encode(data).decode('ascii')}

    def export(self, owner, task_id, kind, *, experiment_id=None, output=None):
        if kind not in {'report', 'bundle'}:
            raise DataError('EXPERIMENT_ARTIFACT_NOT_FOUND', '不支持的导出类型')
        record = self.record(owner, task_id, experiment_id=experiment_id)
        report = self.read(record, 'report.html').decode('utf-8')
        # Upgrade old reports in memory without rewriting signed archive files.
        from .report import class_metrics_table, configuration_html, confusion_table, spatial_html, partition_html
        config = record['config']
        from .model_report import overview
        report = report.replace('</h1>', '</h1>'+overview(self.dialogue, owner, record), 1)
        if 'data-csv-partition=' not in report and record.get('csv_partition'):
            report = report.replace('</h1>', '</h1>'+partition_html(record), 1)
        if 'data-experiment-config=' not in report:
            report = report.replace('</h1>', '</h1>'+configuration_html(config), 1)
        for role in ('train', 'test'):
            if role not in record['metrics']:
                continue
            marker = '<details><summary>完整指标与混淆矩阵</summary>'
            start = report.find(marker)
            if start < 0:
                break
            end = report.index('</details>', start) + len('</details>')
            score = record['metrics'][role]
            table = report.rfind('<table><tr><th>类别</th><th>真值数</th>', 0, start)
            if table >= 0 and report.find('</table>', table) + len('</table>') == start:
                start = table
            report = report[:start] + class_metrics_table(score) + confusion_table(score, config['classes'], role) + report[end:]
        generated = {}
        members = config['train'].get('members', [])
        if 'data-spatial-split=' not in report and any((m.get('region_split') or {}).get('spatial') for m in members):
            from .spatial_split import report_maps
            sources = json.loads(self.read(record, 'sources.json'))
            figures = []
            for name, png, caption in report_maps(config, sources, self.service.paths.exports):
                if name:
                    generated[name] = png
                figures.append((name, caption))
            report = report.replace('</html>', spatial_html(figures)+'</html>')
        from .sample_evaluation import report_html
        sample_view = self.service.sample_evaluations.view(record['experiment_id'])
        if sample_view['report']:
            report = report.replace('</html>', report_html(sample_view, record['config']['classes'])+'</html>')
        if (record.get('split_checks') or {}).get('status') != 'completed':
            from html import escape
            report = report.replace('</html>', '<p>'+escape(split_check_text(record.get('split_checks')))+'</p></html>')
        if 'data-split-warning=' not in report:
            report = report.replace('</html>', split_warning_banner(record['config']['test_usage'], record.get('split_checks'))+'</html>')
        artifacts = record.get('artifacts') or {}
        maps = tuple(f'spatial_split_{i:03d}.png' for i in range(1, len(members)+1)
                     if f'spatial_split_{i:03d}.png' in artifacts)
        present_plots = tuple(name for name in PLOTS if name in artifacts)
        plots = present_plots + tuple(name for name in OPTIONAL_PLOTS if name in artifacts) + maps
        extra_files = tuple(name for name in OPTIONAL_FILES if name in artifacts) + maps
        if record['config'].get('task_type') == 'regression':
            plots += tuple(name for name in REGRESSION_PLOTS if name in artifacts)
            extra_files += tuple(name for name in REGRESSION_PLOTS if name in artifacts)
        images = ReportImages()
        images.feed(report)
        images.close()
        if images.sources.difference(plots, generated):
            raise DataError('EXPERIMENT_ARTIFACT_NOT_FOUND', '报告引用的图片缺少归档记录')
        report_size = len(report.encode('utf-8'))
        embedded_size = report_size + sum(4*((artifact_size(record,name)+2)//3) + 40 for name in plots)
        embedded_size += sum(4*((len(png)+2)//3) + 40 for png in generated.values())
        if embedded_size <= LIMIT:
            for name in plots:
                encoded = base64.b64encode(self.read(record, name)).decode('ascii')
                report = report.replace(f'src="{name}"', f'src="data:image/png;base64,{encoded}"')
            for name, png in generated.items():
                encoded = base64.b64encode(png).decode('ascii')
                report = report.replace(f'src="{name}"', f'src="data:image/png;base64,{encoded}"')
        data = report.encode('utf-8')
        if kind == 'report':
            if embedded_size > LIMIT or len(data) > LIMIT:
                raise DataError('EXPERIMENT_RESULT_TOO_LARGE', '报告超过导出上限')
            return data
        target = output if output is not None else BytesIO()
        with ZipFile(target, 'w', compression=ZIP_DEFLATED) as archive:
            archive.writestr('report.html', data)
            for name, png in generated.items():
                archive.writestr(name, png)
            archive.writestr('result.json', json.dumps(record, ensure_ascii=False, indent=2))
            if sample_view['report']:
                archive.writestr('sample_evaluation.json', json.dumps(sample_view, ensure_ascii=False, indent=2))
            base_files = tuple(name for name in FILES if name in artifacts)
            for name in base_files + extra_files:
                archive.write(self.service.artifact(record['experiment_id'], name), name)
        return target.getvalue() if output is None else None
