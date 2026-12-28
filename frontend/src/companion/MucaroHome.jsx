import React, {useCallback, useEffect, useRef, useState} from "react";
import {Icon} from "../components/WorkspaceDirectory.jsx";
import {MucaroStage} from "./MucaroStage.jsx";
import "./mucaro-home.css";
import {dockMagnet,DOCK_ICON_SIZE,DOCK_GLYPH_SIZE} from "./dock-magnet.mjs";

export function BabyOwl({state="idle",perch="center"}) {
 return <span className="mucaro-baby" data-mucaro-baby data-perch={perch}
   data-mood={state} aria-hidden="true" style={{transition:"none"}} />
}

export function useChatPerch() {
  const [perch,setPerch] = useState("center");
  const choose = useCallback(event=>{
    const el=event.target;
    if (!(el instanceof Element)) return;
    if (el.closest(".chat-workspaces,.mucaro-back-home")) setPerch("left");
    else if (el.closest(".composer")) setPerch("right");
    else if (el.closest(".feed,.chat-header")) setPerch("center");
  },[]);
  // Hovering is intentional only when remaining in a workflow zone.
  const pending = useRef(null);
  const pointer = useCallback(event=>{
    const target=event.target;
    if(!(target instanceof Element))return;
    const area=target.closest(".chat-workspaces,.mucaro-back-home,.composer,.feed,.chat-header");
    const from=event.relatedTarget;
    if(area&&(!(from instanceof Element)||!area.contains(from))){
      clearTimeout(pending.current);
      pending.current=setTimeout(()=>choose({target:area}),280);
    }
  },[choose]);
  useEffect(()=>()=>clearTimeout(pending.current),[]);
  return {perch,onFocusCapture:event=>{clearTimeout(pending.current);choose(event);},onPointerOver:pointer};
}

function useDockMagnet() {
 const dock=useRef(null);
 const pending=useRef(null), frame=useRef(0);
 const reset=useCallback(()=>{
   cancelAnimationFrame(frame.current); frame.current=0; pending.current=null;
   dock.current?.querySelectorAll(".dock-icon-slot").forEach(slot=>{
     slot.style.removeProperty("--dock-scale");slot.style.removeProperty("--dock-x");slot.style.removeProperty("--dock-y");
   });
 },[]);
 useEffect(()=>{
   const motion=matchMedia("(prefers-reduced-motion: reduce)");
   const stop=()=>{if(motion.matches)reset()};
   motion.addEventListener("change",stop);
   window.addEventListener("blur",reset);
   window.addEventListener("resize",reset);
   return()=>{motion.removeEventListener("change",stop);window.removeEventListener("blur",reset);window.removeEventListener("resize",reset);reset()};
 },[reset]);
 const move=useCallback(event=>{
   if(event.pointerType!=="mouse"||matchMedia("(prefers-reduced-motion: reduce)").matches){reset();return}
   pending.current={x:event.clientX,y:event.clientY};
   if(frame.current)return;
   frame.current=requestAnimationFrame(()=>{
     frame.current=0;
     const pointer=pending.current;
     if(!pointer)return;
     const slots=[...dock.current?.querySelectorAll(".dock-icon-slot")||[]];
     // Measure stationary slots before applying transforms; no layout-feedback loop.
     const gestures=slots.map(slot=>{
       const r=slot.getBoundingClientRect();
       return dockMagnet(pointer.x-r.left-r.width/2,pointer.y-r.top-r.height/2);
     });
     slots.forEach((slot,index)=>{
       const {scale,x,y}=gestures[index];
       slot.style.setProperty("--dock-scale",String(scale));
       slot.style.setProperty("--dock-x",x+"px");
       slot.style.setProperty("--dock-y",y+"px");
     });
   });
 },[reset]);
 return {ref:dock,onPointerMove:move,onPointerLeave:reset,onPointerCancel:reset};
}

function DockIcon({name}) {
 return <span className="dock-icon-slot" aria-hidden="true"><span className="dock-icon"><Icon name={name} size={DOCK_GLYPH_SIZE}/></span></span>;
}

export function MucaroHome({visible,large,state="idle",onVisible,onOpenChat,onOpenWorkspaces,onOpenTasks,t=x=>x}) {
  const magnet=useDockMagnet();
  return <section className="mucaro-home mucaro-reference" aria-labelledby="mucaro-home-title">
    <MucaroStage visible={visible} large={large} onVisible={onVisible} state={state} />
    <div className="mucaro-home-content">
      <header>
        <p className="mucaro-home-kicker">{t("Your workspace")}</p>
        <h1 id="mucaro-home-title" tabIndex={-1}>Múcaro AI</h1>
        <p className="mucaro-home-subtitle">{t("Your local AI workspace.")}</p>
      </header>

    </div>
    <nav aria-label={t("Dashboard functions")} className="mucaro-home-functions mucaro-home-dock" data-prii-motion-pane="" {...magnet} style={{"--dock-icon-size":DOCK_ICON_SIZE+"px"}}>
      <button type="button" aria-label="Open Chat" className="mucaro-home-primary" onClick={onOpenChat} title={t("Open Chat")}>
        <DockIcon name="chat"/><span className="dock-label">{t("Chat")}</span>
      </button>
      <button type="button" onClick={onOpenTasks} title={t("Tasks")} aria-label={t("Open Tasks")}>
        <DockIcon name="tasks"/><span className="dock-label">{t("Tasks")}</span>
      </button>
      <button type="button" className="mucaro-home-tools" aria-haspopup="dialog" onClick={onOpenWorkspaces} title={t("Workspaces")}>
        <DockIcon name="workbench"/><span className="dock-label">{t("Workspaces")}</span>
      </button>
    </nav>
  </section>;
}
