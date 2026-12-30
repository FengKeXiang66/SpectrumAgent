export type Mode = 'message'|'revise'|'keep';
export type Instruction = {
  references?:import('./object-refs').MessagePin[];
  request_id:string; project_id:string; goal_id:string|null; goal_version:number; content:string; mode:Mode;
};
export const labels = {
  accepted:'已排队', pending:'待判定', effective:'目标已生效', processed:'已处理',
  clarify:'待澄清，暂停新动作', conflict:'版本冲突，未生效', interrupted:'已中断，请核对',
  resolved:'已核对',
} as const;
export type GoalTask = {
  task_id:string; flow:'experiment'|'study'|'inference'; model_id:string|null;
  status:'running'|'queued'; goal_version:number|null;
};
export type GoalState = Pick<Instruction,'project_id'|'goal_id'|'goal_version'> & {
  session_id:string; objective:string|null; constraints:string[]; paused:boolean;
  tasks:GoalTask[]; receipt?:keyof typeof labels;
  instructions:{request_id:string; seq:number; status:keyof typeof labels; content:string;
    mode:Mode; answer:string|null; result_version:number|null}[];
};

export function belongs(state:GoalState|null, id:string|undefined, project:string|null|undefined):state is GoalState {
  return !!state && state.session_id===id && state.project_id===project;
}

export function canInterrupt(ready:boolean, locked:boolean, attached:boolean, pending:boolean, sending:boolean) {
  return ready && !locked && !attached && !pending && !sending;
}

export function instruction(state:GoalState, mode:Mode, content:string, retry?:Instruction):Instruction {
  if(retry && retry.project_id===state.project_id && retry.mode===mode && retry.content===content)return retry;
  const {project_id,goal_id,goal_version}=state;
  return {project_id,goal_id,goal_version,mode,content,request_id:crypto.randomUUID()};
}
