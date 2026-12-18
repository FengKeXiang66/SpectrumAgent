import {useEffect,useState} from 'react';
import {projectResults,type ProjectsOverview} from './api';
import {requestError} from '../assistant/sse';
import {pollDashboard} from './poll';

export type OverviewState={data:ProjectsOverview|null;loading:boolean;error:string;refresh():void};
export default function useProjectsOverview(active:boolean,generation:number):OverviewState{
  const [saved,setSaved]=useState<{generation:number;data:ProjectsOverview|null;loading:boolean;error:string}>({generation:-1,data:null,loading:true,error:''});
  const [version,setVersion]=useState(0);
  useEffect(()=>{
    const changed=()=>{
      if(active)setVersion(v=>v+1);
      else setSaved(prev=>({...prev,data:null}));
    };
    window.addEventListener('spectrumagent:spectral-tables-changed',changed);
    return ()=>window.removeEventListener('spectrumagent:spectral-tables-changed',changed);
  },[active]);
  useEffect(()=>{
    if(!active)return;
    setSaved(prev=>prev.generation===generation&&prev.data?prev:{generation,data:null,loading:true,error:''});
    return pollDashboard(15000,projectResults.overview,
      data=>setSaved({generation,data,loading:false,error:''}),
      error=>setSaved({generation,data:null,loading:false,error:requestError(error)}));
  },[active,generation,version]);
  return {...(saved.generation===generation?saved:{data:null,loading:true,error:''}),refresh:()=>setVersion(v=>v+1)};
}
