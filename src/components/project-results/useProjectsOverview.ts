import {useEffect,useState} from 'react';
import {projectResults,type ProjectsOverview} from './api';
import {requestError} from '../assistant/sse';

export type OverviewState={data:ProjectsOverview|null;loading:boolean;error:string;refresh():void};
export default function useProjectsOverview(active:boolean,generation:number):OverviewState{
  const [saved,setSaved]=useState<{generation:number;data:ProjectsOverview|null;loading:boolean;error:string}>({generation:-1,data:null,loading:true,error:''});
  const [version,setVersion]=useState(0);
  useEffect(()=>{
    if(!active)return;
    let stopped=false,timer:ReturnType<typeof setTimeout>|undefined;
    setSaved({generation,data:null,loading:true,error:''});
    async function read(){
      try{
        const data=await projectResults.overview();
        if(!stopped)setSaved({generation,data,loading:false,error:''});
      }catch(error){if(!stopped)setSaved({generation,data:null,loading:false,error:requestError(error)});}
      finally{if(!stopped)timer=setTimeout(read,15000);}
    }
    void read();
    return()=>{stopped=true;if(timer)clearTimeout(timer);};
  },[active,generation,version]);
  return {...(saved.generation===generation?saved:{data:null,loading:true,error:''}),refresh:()=>setVersion(v=>v+1)};
}
