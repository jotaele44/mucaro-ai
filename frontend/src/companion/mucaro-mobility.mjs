const interactive = 'a,button,summary,input,select,textarea,label,form,[contenteditable]:not([contenteditable="false"]),[role="button"],[role="link"],[role="tab"],[role="menu"],[role="menuitem"],[role="dialog"],[role="grid"],[role="slider"],[role="listbox"],[role="option"],[draggable="true"]';
const mapArea = 'canvas,svg,iframe,[data-map],[data-map-container],.maplibregl-map,.mapboxgl-map,.leaflet-container,.cesium-viewer,[data-mucaro-no-summon]';
const textContent = 'p,h1,h2,h3,h4,td,th,li,code,pre,figcaption,article';
const clamp = (value,lo,hi) => Math.min(Math.max(lo,hi), Math.max(lo,value));

export function blankDoubleClick(e, scope, allowed) {
  if (e.defaultPrevented || e.button !== 0 || e.ctrlKey || e.metaKey || e.altKey || e.shiftKey) return false;
  const first = e.composedPath()[0];
  if (!(first instanceof Element) || !scope.contains(first)) return false;
  if (first.closest(interactive + "," + mapArea + "," + textContent)) return false;
  if (first.closest('[data-mucaro-companion],.mucaro-stage-dock,.mucaro-scene-brand')) return false;
  const selection = window.getSelection();
  // WebKit can select the nearest word even when the actual double-click hit blank
  // chrome. Only treat the selection as interactive when it intersects the click.
  if (selection && !selection.isCollapsed && selection.rangeCount) {
    const rects = selection.getRangeAt(0).getClientRects();
    if (Array.from(rects).some(r=>e.clientX>=r.left && e.clientX<=r.right && e.clientY>=r.top && e.clientY<=r.bottom)) return false;
  }
  return allowed(first);
}

export function installMobility({pet, scope, bounds, allowSummon,onTravel=()=>{}, frame="fixed", enabled=()=>true}) {
  const minDrag=6;
  const reduced=matchMedia("(prefers-reduced-motion: reduce)");
  let position=null, drag=null, swallowClick=false, animation=null, travelId=0;
  const original=pet.getAttribute("style");
  function stopTravel(){
    travelId++; animation?.cancel(); animation=null; onTravel(null);
  }
  function geometry() {return bounds(); }
  function paint(x,y) {
    const b=geometry(), r=pet.getBoundingClientRect();
    if (!b || b.right-b.left<r.width || b.bottom-b.top<r.height) return null;
    x=clamp(x,b.left,b.right-r.width); y=clamp(y,b.top,b.bottom-r.height);
    const parent=frame==="absolute" ? pet.offsetParent?.getBoundingClientRect() || scope.getBoundingClientRect(): {left:0,top:0};
    pet.style.position=frame;
    Object.assign(pet.style,{inset:"auto", left:(x-parent.left)+"px",top:(y-parent.top)+"px",
      margin:"0", width:r.width+"px", height:r.height+"px", maxHeight:"none", maxWidth:"none"});
    pet.dataset.mucaroPlaced="true";
    position={x,y};
    return {x,y};
  }
  function move(x,y,animate) {
    if (!enabled() || pet.hidden) return;
    const before=pet.getBoundingClientRect();
    stopTravel();
    const to=paint(x,y); if (!to || !animate || reduced.matches || !pet.animate) return;
    const dx=before.left-to.x, dy=before.top-to.y;
    const distance=Math.hypot(dx,dy);
    if(distance<3) return;
    const mode=(distance>170 ? "flight" : "walk")+(dx>0 ? "Left" : "Right");
    const id=++travelId;
    onTravel(mode);
    animation=pet.animate([ {transform:`translate(${dx}px,${dy}px)`}, {transform:"translate(0,0)"} ],
      {duration:clamp(distance*1.55,220,760),easing:"cubic-bezier(.2,.7,.2,1)"});
    animation.onfinish=()=>{if (id===travelId){animation=null;onTravel(null);}};
  }
  function reset() {
    stopTravel(); position=null;
    delete pet.dataset.mucaroPlaced;
    if(original===null) pet.removeAttribute("style");
    else pet.setAttribute("style",original);
  }
  const onDouble=e=>{
    if(!enabled()||pet.hidden||!blankDoubleClick(e,scope,allowSummon)) return;
    const r=pet.getBoundingClientRect();
    e.preventDefault();
    move(e.clientX-r.width*.5,e.clientY-r.height*.65,true);
  };
  const onDown=e=>{
    if(!enabled()||e.button!==0||!e.isPrimary) return;
    swallowClick=false;
    const r=pet.getBoundingClientRect();
    drag={id:e.pointerId,startX:e.clientX,startY:e.clientY,dx:e.clientX-r.left,dy:e.clientY-r.top,moved:false};
  };
  const onPointerMove=e=>{
    if(!drag||drag.id!==e.pointerId) return;
    if(!drag.moved&&Math.hypot(e.clientX-drag.startX,e.clientY-drag.startY)<minDrag) return;
    if(!drag.moved) {drag.moved=true;pet.setPointerCapture?.(e.pointerId);}
    move(e.clientX-drag.dx,e.clientY-drag.dy,false);
    e.preventDefault();
  };
  const onUp=e=>{if(drag?.id!==e.pointerId)return;swallowClick=drag.moved;drag=null;};
  const onClick=e=>{
    if(swallowClick && e.detail!==0){swallowClick=false;e.preventDefault();e.stopImmediatePropagation();}
  };
  const onKey=e=>{
    const delta={ArrowLeft:[-24,0],ArrowRight:[24,0],ArrowUp:[0,-24],ArrowDown:[0,24]}[e.key];
    if(!delta||!enabled()||e.ctrlKey||e.metaKey||e.altKey||e.shiftKey)return;
    const r=pet.getBoundingClientRect();
    move(r.left+delta[0],r.top+delta[1],false);e.preventDefault();e.stopPropagation();
  };
  const size=()=>{if (position&&!pet.hidden){reset();}};
  const preference=()=>{if(reduced.matches)stopTravel();};
  scope.addEventListener("dblclick",onDouble);
  pet.addEventListener("pointerdown",onDown);
  pet.addEventListener("click",onClick,true);
  pet.addEventListener("keydown",onKey);
  window.addEventListener("pointermove",onPointerMove,{passive:false});
  window.addEventListener("pointerup",onUp);
  window.addEventListener("pointercancel",onUp);
  window.addEventListener("resize",size);
  reduced.addEventListener("change",preference);
  return {reset,destroy(){
    reset();
    scope.removeEventListener("dblclick",onDouble);
    pet.removeEventListener("pointerdown",onDown);
    pet.removeEventListener("click",onClick,true);
    pet.removeEventListener("keydown",onKey);
    window.removeEventListener("pointermove",onPointerMove);
    window.removeEventListener("pointerup",onUp);
    window.removeEventListener("pointercancel",onUp);
    window.removeEventListener("resize",size);
    reduced.removeEventListener("change",preference);
  }};
}
