import json
from hashlib import sha256

from .report import InvalidReport, read_file
from uuid import UUID

from spectrumagent.data import DataError
from spectrumagent.storage import guard


class Store:
    def __init__(self, csv):
        self.root = csv.root() / 'explorations'
        if self.root.resolve() != self.root:
            raise DataError('EXPLORATION_STORAGE', '探索目录已重定向。')

    def directory(self, identifier):
        folder = self.root / str(UUID(str(identifier)))
        if folder.resolve() != folder:
            raise DataError('EXPLORATION_STORAGE', '探索目录已重定向。')
        return folder

    def save(self, state):
        target = self.directory(state['run_id']) / 'state.json'
        with guard.atomic_output(target, kind='EXPLORATION', encoding='utf-8') as stream:
            json.dump(state, stream, ensure_ascii=False, allow_nan=False)

    def read(self, identifier, active):
        path = self.directory(identifier) / 'state.json'
        if path.resolve() != path or not path.is_file():
            raise DataError('EXPLORATION_NOT_FOUND', '本项目未找到该探索记录。')
        record = json.loads(path.read_text(encoding='utf-8'))
        if record['status'] in ('running', 'queued') and record['run_id'] != active:
            record.update(status='failed', error='引擎重启，探索已中断。')
            if record.get('holdout', {}).get('status') == 'running':
                record['holdout'] = dict(status='failed', reason='盲测中断，留出集可能已被读取，未自动重试。')
        return record

    def report_location(self, identifier, active):
        record = self.read(identifier, active)
        run_id = str(UUID(str(identifier)))
        if record.get('has_html') and record.get('run_id') == run_id:
            try:
                data = read_file(self.root, self.directory(run_id) / 'report.html')
            except InvalidReport:
                pass
            else:
                digest = sha256(data).hexdigest()
                if digest == record.get('report_sha256'):
                    return dict(exploration_root=str(self.root), run_id=run_id, report_sha256=digest)
        raise DataError('EXPLORATION_REPORT_INVALID', '当前项目未生成该报告或文件已变化。')

    def history(self, active):
        records = []
        for path in self.root.glob('*/state.json'):
            try:
                record = self.read(path.parent.name, active)
                records.append(dict(session_id=record.get('session_id'), **{key:record[key] for key in ('run_id','created_at','status','step_index','max_steps','source')}))
            except (OSError, ValueError, KeyError, DataError):
                continue
        return sorted(records, key=lambda item:item['created_at'], reverse=True)
