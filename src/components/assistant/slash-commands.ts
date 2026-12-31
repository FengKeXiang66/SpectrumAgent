export type SlashCommandId = 'explore';

export type SlashCommand = {
  id: SlashCommandId;
  name: string;
  aliases: readonly string[];
  description: string;
};

export const SLASH_COMMANDS: readonly SlashCommand[] = [
  {
    id: 'explore',
    name: '探索',
    aliases: ['explore', 'ai', '方案探索', 'ai方案探索'],
    description: '启动 AI 方案探索，自动对比波段、预处理与模型并生成离线 HTML 报告',
  },
];

export function matchSlashQuery(text: string): string | null {
  const match = /^\s*\/([^\s]*)$/.exec(text);
  return match ? match[1] : null;
}

export function filterSlashCommands(query: string): SlashCommand[] {
  const needle = query.trim().toLowerCase();
  if (!needle) return [...SLASH_COMMANDS];
  return SLASH_COMMANDS.filter(cmd =>
    cmd.name.toLowerCase().includes(needle) ||
    cmd.description.toLowerCase().includes(needle) ||
    cmd.aliases.some(alias => alias.toLowerCase().includes(needle))
  );
}

export function parseSlashSubmission(text: string): { command: SlashCommand; arg: string } | null {
  const match = /^\s*\/([^\s]+)(?:\s+([\s\S]*))?$/.exec(text);
  if (!match) return null;
  const token = match[1].toLowerCase();
  const command = SLASH_COMMANDS.find(cmd =>
    cmd.name.toLowerCase() === token || cmd.aliases.some(alias => alias.toLowerCase() === token)
  );
  return command ? { command, arg: (match[2] ?? '').trim() } : null;
}
