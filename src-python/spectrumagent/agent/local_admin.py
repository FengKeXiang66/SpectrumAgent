"""Retired agent operations. The desktop uses separate, authenticated APIs."""
from spectrumagent.data import DataError


_LOCAL_ONLY = {
    'settings.llm_set': '请在本机模型设置中修改连接、密钥和外发选项。',
    'projects.paths_set': '请在本机项目设置中修改数据源或保存位置。',
    'datasets.delete': '请在数据集界面重新预览影响清单并亲自确认永久删除。',
}
# Unpublished names are absent from the gateway's reverse mapping.
_LOCAL_ONLY.update({'sa_' + name.replace('.', '__'): hint for name, hint in _LOCAL_ONLY.items()})


def local_hint(name):
    return _LOCAL_ONLY.get(name)


def require_agent_access(names):
    """Check the entire proposal before per-call parsing, retries or execution."""
    for name in names:
        if hint := local_hint(name):
            raise DataError('LOCAL_ADMIN_REQUIRED', '本组操作未执行。' + hint)


def private_history(name, result):
    """Keep obsolete management arguments and deletion capabilities off the wire."""
    return bool(local_hint(name) or (
        name in {'datasets.delete_preview', 'sa_datasets__delete_preview'}
        and ('deletion_ref' in result or 'preview_token' in result)
    ))
