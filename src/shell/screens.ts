export type Screen = 's01'|'s02'|'s03'|'s04'|'s05'|'s08'|'s09'|'s11';

export const NAV: { group: string; items: { screen: Screen; label: string; icon: string }[] }[] = [
  { group: '工作', items: [
    { screen: 's01', label: '对话', icon: '◈' },
    { screen: 's02', label: '工作台', icon: '◧' },
  ] },
  { group: '分析', items: [
    { screen: 's03', label: '数据', icon: '▤' },
    { screen: 's05', label: '高级标注工作台', icon: '✎' },
    { screen: 's08', label: '结果', icon: '◫' },
  ] },
  { group: '记录', items: [
    { screen: 's09', label: '实验台账', icon: '☰' },
  ] },
];

export const SCREEN_TITLE: Record<Screen, string> = {
  s01: '智能助手', s02: '工作台', s03: '数据', s04: '数据查看器',
  s05: '标注', s08: '结果',
  s09: '实验台账', s11: '设置与出域记录',
};

export function navHighlight(screen: Screen): Screen {
  return screen === 's04' ? 's03' : screen;
}
