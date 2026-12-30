import { createContext, useEffect, useState, type ReactNode } from 'react';
import { NAV, navHighlight, type Screen } from './screens';
import './theme.css';
import './studio.css';

export const ShellPanels=createContext({left:true,guide:false,showGuide:(_open:boolean)=>{}});
export default function AppShell({ screen, bodyKey, onNavigate, topActions, children }: {
  screen: Screen; bodyKey?:Screen; onNavigate(screen: Screen): void; topActions: ReactNode;
  children: ReactNode;
}) {
  const preference='spectrumagent.assistant.sidebar-open';
  const [wide,setWide]=useState(()=>typeof window==='undefined'||window.innerWidth>=1060);
  const [preferred,setPreferred]=useState(()=>{
    try{return localStorage.getItem(preference)!=='closed';}catch{return true;}
  });
  const [drawer,setDrawer]=useState<'right'|null>(null);
  useEffect(()=>{
    const media=window.matchMedia('(min-width: 1060px)');
    const resize=()=>{setWide(media.matches);setDrawer(null);};
    resize();
    media.addEventListener('change',resize);
    return ()=>media.removeEventListener('change',resize);
  },[]);
  const left=wide;
  const guide=wide?preferred:drawer==='right';
  const showGuide=(open:boolean)=>{
    if(!wide)return setDrawer(open?'right':null);
    setPreferred(open);
    try{localStorage.setItem(preference,open?'open':'closed');}catch{/* Window only. */}
  };
  return <ShellPanels.Provider value={{left,guide,showGuide}}>
    <div className="app-main" data-current-screen={screen}>
      <main className="p-main">
        <header className="p-top">
          <span className="studio-brand">
            <svg width="26" height="24" viewBox="0 0 28 26" fill="none" aria-hidden="true" stroke="currentColor" strokeWidth="2.8" strokeLinecap="round">
              <path d="M2 11v4M7 7v12M12 3v20M17 8v10M22 6v14M27 12v2"/>
            </svg><span>SpectrumAgent</span>
          </span>
          <nav className="studio-topnav" aria-label="主导航">
            {NAV.flatMap(group=>group.items).filter(item=>item.screen!=='s11').map(item=>
              <button key={item.screen} type="button" data-nav={item.screen} title={item.label}
                aria-current={navHighlight(screen)===item.screen?'page':undefined}
                onClick={()=>onNavigate(item.screen)}>
                <span aria-hidden="true">{item.icon}</span>{item.screen==='s05'?'高级标注工作台':item.screen==='s01'?'对话':item.label}
              </button>)}
          </nav>
          {topActions}
        </header>
        <div className="p-body" key={bodyKey??screen}>{children}</div>
      </main>
    </div>
  </ShellPanels.Provider>;
}
