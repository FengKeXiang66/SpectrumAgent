import { createElement as h } from 'react';
import type { PathValues } from './settings-forward.ts';
import type { PathFormState } from './project-path-form.ts';

export type ProjectPathsProps = { state: PathFormState; summary?: boolean;
  onEdit(field: keyof PathValues, value: string): void; onBrowse(field: keyof PathValues): void;
  onSave(): void; onRetry(): void };

export function ProjectPathsView(p: ProjectPathsProps) {
  const disabled = p.state.phase !== 'ready';
  return h('section', { className: 'project-paths', 'aria-label': p.summary ? '当前项目路径' : '项目路径设置' },
    h('h2', null, p.summary ? '当前项目路径' : '项目保存位置'),
    p.state.projectName && h('p', null, `项目：${p.state.projectName}`),
    h('p', null, '同项目共享数据与产物；每个对话的消息、方案和上下文分别保存。修改后立即生效，关闭再打开仍使用此位置。'),
    !p.state.values.output_root && h('p', { role: 'status' }, '请为现有项目选择保存位置，将已有产物一并保存到该位置。'),
    p.state.values.output_root && !p.state.values.output_enabled && h('p', { role: 'status' }, '项目目录不可用，请检查连接或选择新位置。'),
    p.state.phase === 'loading' && h('p', { role: 'status' }, '正在读取项目路径…'),
    p.state.error && h('p', { role: 'alert' }, p.state.error),
    p.state.values.save_error && h('p', { role: 'alert' }, p.state.values.save_error),
    p.state.phase === 'error' && h('button', { onClick: p.onRetry }, '重新读取项目路径'),
    p.state.projectId && (p.summary
      ? h('dl', null, ...(['source_path', 'output_root'] as const).map(field => h('div', { key: field },
        h('dt', null, field === 'source_path' ? '数据源（程序只读）' : `产物输出根（${p.state.values.output_enabled ? '已启用' : '未启用'}）`),
        h('dd', null, p.state.values[field] || '未配置'))))
      : h('form', { onSubmit: event => { event.preventDefault(); p.onSave(); } },
        ...(['source_path', 'output_root'] as const).map(field => h('div', { className: 'project-path-row', key: field },
          h('label', null, field === 'source_path' ? '默认数据源目录（可选）' : '项目保存目录的上级位置',
            h('input', { name: field, value: p.state.values[field], disabled, autoComplete: 'off', spellCheck: false,
              onChange: (event: { target: { value: string } }) => p.onEdit(field, event.target.value) })),
          h('button', { type: 'button', disabled, onClick: () => p.onBrowse(field) }, '浏览…'),
          field === 'source_path' && h('span', { className: 'readonly-badge' }, '源目录只读（程序不写）'))),
        h('button', { type: 'submit', disabled: disabled || !p.state.values.output_root.trim() }, p.state.phase === 'saving' ? '正在保存和复制已有产物…' : '保存项目位置'))),
    p.state.values.data_root && h('p', null, '实际项目文件夹：', h('code', null, p.state.values.data_root)),
    p.state.message && h('p', { role: 'status' }, p.state.message));
}
