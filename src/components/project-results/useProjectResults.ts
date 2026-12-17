import {useEffect,useState} from 'react';
import {projectResults,type ProjectResultPage,type ResultQuery} from './api';
import {requestError} from '../assistant/sse';
import {pollDashboard} from './poll';

export type ProjectResultState={data:ProjectResultPage|null;loading:boolean;error:string};
export default function useProjectResults(projectId:string|null,active:boolean,generation:number,query:ResultQuery={}){
  const [saved,setSaved]=useState<ProjectResultState & {owner:string|null}>({owner:null,data:null,loading:true,error:''});
  const [version,setVersion]=useState(0);
  const encoded=JSON.stringify(query);
  useEffect(()=>{
    if(!active||!projectId)return;
    setSaved({owner:projectId,data:null,loading:true,error:''});
    return pollDashboard(5000,async()=>{
      const data=await projectResults.list(projectId,JSON.parse(encoded));
      if(data.project_id!==projectId)throw Error('结果项目与当前项目不一致');
      return data;
    },data=>setSaved({owner:projectId,data,loading:false,error:''}),
      error=>setSaved({owner:projectId,data:null,loading:false,error:requestError(error)}));
  },[projectId,active,generation,encoded,version]);
  const state:ProjectResultState=saved.owner===projectId?saved:{data:null,loading:true,error:''};
  return {...state,refresh:()=>setVersion(v=>v+1)};
}
