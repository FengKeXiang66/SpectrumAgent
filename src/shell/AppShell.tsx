import { createContext, useId, useEffect, useState, type ReactNode } from 'react';
import { NAV, SCREEN_TITLE, navHighlight, type Screen } from './screens';
import './theme.css';
import './studio.css';

export const ShellPanels=createContext({left:true,guide:false,showLeft:(_open:boolean)=>{},showGuide:(_open:boolean)=>{}});
function SideIcon({right=false}:{right?:boolean}) {
  return <svg aria-hidden="true" viewBox="0 0 24 24" width="21" height="21" fill="none" stroke="currentColor" strokeWidth="1.7">
    <rect x="2.8" y="4" width="18.4" height="16" rx="3"/><path d={right?'M15 4v16':'M9 4v16'}/>
  </svg>;
}
export default function AppShell({ screen, bodyKey, onNavigate, topActions, children, assistant }: {
  screen: Screen; bodyKey?:Screen; onNavigate(screen: Screen): void; topActions: ReactNode;
  children: ReactNode; assistant: ReactNode;
}) {
  const menu=useId();
  const preference='spectrumagent.assistant.sidebar-open';
  const [wide,setWide]=useState(()=>typeof window==='undefined'||window.innerWidth>=1060);
  const [menuVisible,setMenuVisible]=useState(true);
  const [preferred,setPreferred]=useState(()=>{
    try{return localStorage.getItem(preference)!=='closed';}catch{return true;}
  });
  const [drawer,setDrawer]=useState<'left'|'right'|null>(null);
  useEffect(()=>{
    const media=window.matchMedia('(min-width: 1060px)');
    const resize=()=>{setWide(media.matches);setDrawer(null);};
    resize();
    media.addEventListener('change',resize);
    return ()=>media.removeEventListener('change',resize);
  },[]);
  const left=wide?menuVisible:drawer==='left';
  const guide=wide?preferred:drawer==='right';
  const showLeft=(open:boolean)=>wide?setMenuVisible(open):setDrawer(open?'left':null);
  const showGuide=(open:boolean)=>{
    if(!wide)return setDrawer(open?'right':null);
    setPreferred(open);
    try{localStorage.setItem(preference,open?'open':'closed');}catch{/* Window only. */}
  };
  const chat=screen==='s01';
  return <ShellPanels.Provider value={{left,guide,showLeft,showGuide}}>
    <div className="app-main" data-current-screen={screen}>
      <main className="p-main">
        <header className="p-top">
          {chat ? <button className="studio-toggle" aria-label={left?'收起项目菜单':'展开项目菜单'} aria-expanded={left} title="项目与对话"
            onClick={()=>showLeft(!left)}><SideIcon/></button> :
            <button className="studio-toggle" onClick={()=>onNavigate('s01')}>← 对话</button>}
          <button className="studio-brand" popoverTarget={menu} aria-label="打开工作区菜单">
            <svg width="28" height="26" viewBox="0 0 28 26" fill="none" aria-hidden="true" stroke="currentColor" strokeWidth="2.8" strokeLinecap="round">
              <path d="M2 11v4M7 7v12M12 3v20M17 8v10M22 6v14M27 12v2"/>
            </svg>SpectrumAgent <span aria-hidden="true">⌄</span>
          </button>
          <nav id={menu} popover="auto" className="studio-menu" aria-label="主导航">
            {NAV.flatMap(g=>g.items).map(item=><button key={item.screen} data-nav={item.screen}
              aria-current={navHighlight(screen)===item.screen?'page':undefined}
              onClick={()=>{document.getElementById(menu)?.hidePopover(); onNavigate(item.screen);}}>
              <span aria-hidden="true">{item.icon}</span>
              {item.screen==='s05'?'高级标注工作台':item.screen==='s01'?'对话':item.label}
            </button>)}
            <small>版本 {__SPECTRUM_PRODUCT_VERSION__}</small>
          </nav>
          <span className="p-breadcrumb" aria-label="当前位置">{!chat && SCREEN_TITLE[screen]}</span>
          {topActions}
          {chat && <button className="studio-toggle" aria-label={guide?'收起工作侧栏':'展开算子与工具和对话上下文'}
            aria-expanded={guide} onClick={()=>showGuide(!guide)}><SideIcon right/> 算子与工具</button>}
        </header>
        <div className="p-body" key={bodyKey??screen}>{children}</div>
        {assistant}
      </main>
    </div>
  </ShellPanels.Provider>;
}
