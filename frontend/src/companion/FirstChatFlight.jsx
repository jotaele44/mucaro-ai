import React, {useLayoutEffect,useRef,useState} from "react";
import {createPortal} from "react-dom";
import {AnimatedOwl} from "./MucaroStage.jsx";

const still=()=>matchMedia("(prefers-reduced-motion: reduce)").matches;
export function captureOwl() {
  const art=document.querySelector("[data-owl-launch-flight] .reference-owl")||document.querySelector(".mucaro-home .mucaro-character .reference-owl")||document.querySelector("#sprite-v2:not([hidden]) > span");
  const box=art?.getBoundingClientRect();
  if(!box?.width||!box.height||box.bottom<=0||box.top>=innerHeight||box.right<=0||box.left>=innerWidth||
    document.hidden||still()||localStorageQuiet())return null;
  return {x:box.x,y:box.y,w:box.width,h:box.height};
}
function localStorageQuiet(){
  try{return JSON.parse(localStorage.getItem("mucaro.sprite.rc3")||"null")?.quiet===true;}
  catch{return false;}
}
export function FirstChatFlight({origin,destination="small",done}){
  const ref=useRef(null);
  const [pose,setPose]=useState("idle");
  useLayoutEffect(()=>{
    const art=ref.current, mq=matchMedia("(prefers-reduced-motion: reduce)");
    let anim,frame,timer,startWatchdog,limit,wings,land,attempts=0,completed=false;
    const finish=()=>{
      if(completed)return;
      completed=true;
      clearTimeout(startWatchdog);clearTimeout(timer);clearTimeout(limit);
      done();
    };
    const key=(x,y,scale,rotate=0)=>({transform:'translate('+x+'px,'+y+'px) scale('+scale+') rotate('+rotate+'deg)'});
    const measure=()=>{
      if(completed||anim)return;
      if(mq.matches||document.hidden||!art.animate){finish();return;}
      const returning=destination==="home";
      const pet=document.querySelector(returning?".mucaro-home .mucaro-character .reference-owl":"#sprite-v2:not([hidden])");
      const b=pet?.getBoundingClientRect();
      if(!b?.width||!b.height){if(++attempts<12)frame=requestAnimationFrame(measure);else finish();return;}
      const size=returning?b.width:Number(pet.dataset.size)||b.width;
      const x=returning?b.x:b.x+(b.width-size)/2, y=returning?b.y:b.y+(b.height-size)/2;
      const dx=x-origin.x, dy=y-origin.y, ratio=size/origin.w, sign=dx<0?-1:1;
      const arch=Math.min(66,origin.y*.46);
      art.dataset.dockWidth=String(size);
      // Travel on a shallow arc. Scale changes in depth, not in discrete poses.
      const frames=Array.from({length:49},(_,i)=>{
        const t=i/48,e=t*t*(3-2*t);
        const scale=Math.pow(ratio,e);
        const arc=Math.sin(Math.PI*e)*arch;
        const anticipation=t<.14?Math.sin(Math.PI*t/.14)*3:0;
        const cx=origin.x+origin.w/2+(x+size/2-origin.x-origin.w/2)*e;
        const cy=origin.y+origin.h/2+(y+size/2-origin.y-origin.h/2)*e;
        return key(cx-origin.x-origin.w*scale/2-sign*anticipation,cy-origin.y-origin.h*scale/2-arc,scale,sign*5*Math.sin(Math.PI*e));
      });
      try {anim=art.animate(frames,{duration:960,fill:"both"});}
      catch {finish();return;}
      clearTimeout(startWatchdog);cancelAnimationFrame(frame);
      // The flight begins with the first frame drawn, which a busy page can delay:
      // its deadline and poses count from there. `limit` covers a flight that never begins.
      Promise.resolve(anim.ready).then(()=>{
        if(completed)return;
        timer=setTimeout(finish,1140);
        wings=setTimeout(()=>setPose(sign<0?"flightLeft":"flightRight"),111);
        land=setTimeout(()=>setPose("idle"),820);
      },()=>{});
      anim.finished?.then(finish,()=>{});
    };
    // Start a timer at mount, before either animation frame. A visible host
    // can still starve rAF while delivering JS timers and navigation events.
    // WebKit can take over a second to draw Home the first time, so a late start
    // still flies; the overlay is released after `limit` whatever happens.
    startWatchdog=setTimeout(measure,1200);
    limit=setTimeout(finish,4000);
    frame=requestAnimationFrame(()=>{frame=requestAnimationFrame(measure);});
    mq.addEventListener("change",finish);
    addEventListener("resize",finish);
    document.addEventListener("visibilitychange",finish);
    return ()=>{
      completed=true;anim?.cancel();cancelAnimationFrame(frame);
      clearTimeout(startWatchdog);clearTimeout(timer);clearTimeout(limit);clearTimeout(wings);clearTimeout(land);
      mq.removeEventListener("change",finish);removeEventListener("resize",finish);
      document.removeEventListener("visibilitychange",finish);
    };
  },[origin,destination,done]);
  return createPortal(<div ref={ref} aria-hidden="true" className="mucaro-first-chat-flight" data-owl-launch-flight="" data-flight-destination={destination}
    data-origin-x={origin.x} data-origin-y={origin.y} data-origin-width={origin.w}
    style={{left:origin.x,top:origin.y,width:origin.w,height:origin.h}}>
    <AnimatedOwl name={pose}/>
  </div>,document.body);
}
