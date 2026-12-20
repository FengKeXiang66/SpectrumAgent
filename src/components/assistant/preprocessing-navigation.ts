/** Old workspace events are navigation hints, never execution requests. */
export function preprocessingPrompt(cubeId: string, current: string): string {
  return current.trim() ? current : `请在统一训练方案中为数据 ${cubeId} 配置预处理。先确认是分类训练还是回归训练，本轮只配置参数。`;
}
