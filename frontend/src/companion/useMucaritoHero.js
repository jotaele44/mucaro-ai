import {useEffect,useRef,useState,useSyncExternalStore} from "react";
import {TAP_WINDOW,HOLD_DELAY,canReact,reactionFor,isDrag,longReactionFor,canStartLong,companionSleep} from "./mucarito-interaction.mjs";

function preferences(){
 try{return JSON.parse(localStorage.getItem("mucaro.sprite.rc3")||"null")||{}}
 catch{return {}}
}
export function useMucaritoHero(enabled){
 const ref=useRef(null),gesture=useRef(null),tap=useRef(null),lastTap=useRef(-Infinity),last=useRef(-Infinity),index=useRef(0),expiry=useRef(null),suppress=useRef(false),hold=useRef(null),active=useRef(null),nextLong=useRef(-Infinity),lastHold=useRef(-Infinity);
 const sleeping=useSyncExternalStore(companionSleep.subscribe,companionSleep.get);
 const [reaction,setReaction]=useState(null),[dragging,setDragging]=useState(false);
 const clear=()=>{clearTimeout(tap.current);lastTap.current=-Infinity};
 const clearReaction=()=>{clearTimeout(expiry.current);active.current=null;setReaction(null)};
 const showReaction=next=>{
  active.current=next;setReaction(next);clearTimeout(expiry.current);
  expiry.current=setTimeout(()=>{active.current=null;setReaction(null)},next.duration)
 };
 const react=double=>{
  if(!enabled)return;
  if(companionSleep.wake()){clearReaction();return}
  const now=performance.now();if(!enabled||active.current?.long||!canReact(now,last.current,preferences().quiet))return;
  last.current=now;showReaction(reactionFor(index.current++,double))
 };
 const performLong=kind=>{
  if(kind==="sleep"){if(!enabled||gesture.current?.moved)return;clearReaction();companionSleep.sleep();return}
  if(companionSleep.get())return;
  const now=performance.now(),routine=longReactionFor(kind);
  if(!enabled||!routine||gesture.current?.moved||!canStartLong(now,nextLong.current,{quiet:preferences().quiet,reduced:matchMedia("(prefers-reduced-motion: reduce)").matches,active:!!active.current?.long}))return;
  clear();last.current=now;nextLong.current=now+routine.duration+300;
  showReaction({...routine,long:true})
 };
 const holdGesture=()=>{
  const g=gesture.current;if(!g||g.moved||g.longPressed)return;
  g.longPressed=true;suppress.current=true;lastHold.current=performance.now();clear();performLong("sleep")
 };
 const openAppearance=()=>{const details=ref.current?.closest(".mucaro-scene")?.querySelector(".mucaro-appearance");if(details){details.open=true;details.querySelector("summary")?.focus()}};
 // Home is a fixed hero, while all tap, hold, double-tap and dance reactions remain.
 useEffect(()=>{
  const mq=matchMedia("(prefers-reduced-motion: reduce)");
  function still(){if(mq.matches&&active.current?.long)clearReaction()}
  mq.addEventListener("change",still);
  return()=>{clearTimeout(tap.current);clearTimeout(hold.current);clearTimeout(expiry.current);mq.removeEventListener("change",still)}
 },[]);
 useEffect(()=>{if(!enabled){clearTimeout(hold.current);clear();clearReaction();gesture.current=null;setDragging(false)}},[enabled]);
 const onPointerDown=e=>{
  if(!enabled||e.button!==0||!e.isPrimary||e.ctrlKey||e.metaKey||e.altKey||e.shiftKey)return;
  clearTimeout(tap.current);suppress.current=false;
  const r=e.currentTarget.getBoundingClientRect();
  gesture.current={id:e.pointerId,startX:e.clientX,startY:e.clientY,left:r.left,top:r.top,moved:false,longPressed:false,pointerType:e.pointerType};
  clearTimeout(hold.current);hold.current=setTimeout(holdGesture,HOLD_DELAY);
  try{e.currentTarget.setPointerCapture(e.pointerId)}catch{/* pointer delivery may be synthetic */}
 };
 const onPointerMove=e=>{
  const g=gesture.current;if(!g||g.id!==e.pointerId||g.longPressed)return;
  const dx=e.clientX-g.startX,dy=e.clientY-g.startY;if(!g.moved&&!isDrag(dx,dy))return;
  suppress.current=true;clearTimeout(hold.current);clear();clearReaction();g.moved=true;e.preventDefault()
 };
 const onPointerUp=e=>{const g=gesture.current;if(!g||g.id!==e.pointerId)return;
  clearTimeout(hold.current);if(!g.longPressed&&isDrag(e.clientX-g.startX,e.clientY-g.startY))onPointerMove(e);
  gesture.current=null;setDragging(false)
 };
 const onPointerCancel=e=>{const g=gesture.current;if(!g||g.id!==e.pointerId)return;
  clearTimeout(hold.current);gesture.current=null;suppress.current=true;setDragging(false);clear()
 };
 const onClick=e=>{
  if(e.detail===0){react(false);return}
  if(suppress.current)return;
  if(companionSleep.get()){react(false);return}
  clearTimeout(tap.current);const now=performance.now();
  if(now-lastTap.current<=TAP_WINDOW){lastTap.current=-Infinity;react(true)}
  else{lastTap.current=now;tap.current=setTimeout(()=>{lastTap.current=-Infinity;react(false)},TAP_WINDOW)}
 };
 const onContextMenu=e=>{
  e.preventDefault();e.stopPropagation();
  if(e.shiftKey){openAppearance();return}
  if(gesture.current?.pointerType==="touch"||performance.now()-lastHold.current<700)return;
  performLong("dance")
 };
 const onKeyDown=e=>{
  if(!enabled)return;
  if(e.key==="ContextMenu"||e.key==="F10"&&e.shiftKey){e.preventDefault();openAppearance();return}
  if(e.key==="Escape"){e.preventDefault();clearReaction();clearTimeout(hold.current);return}
  if(e.ctrlKey||e.altKey||e.metaKey||e.shiftKey)return;
  if(["d","h"].includes(e.key.toLowerCase())){e.preventDefault();performLong(e.key.toLowerCase()==="d"?"dance":"sleep");return}
  if(["Home","ArrowLeft","ArrowRight","ArrowUp","ArrowDown"].includes(e.key)){e.preventDefault();e.stopPropagation()}
 };
 return {ref,reaction,dragging,sleeping,handlers:{onPointerDown,onPointerMove,onPointerUp,onPointerCancel,onLostPointerCapture:onPointerCancel,onClick,onContextMenu,onKeyDown,onDragStart:e=>e.preventDefault()}};
}
