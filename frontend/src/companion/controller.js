import {blankDoubleClick} from "./mucaro-mobility.mjs"
import {TAP_WINDOW,HOLD_DELAY,canReact,reactionFor,isDrag,clampPet,nearestSafe,longReactionFor,longFrameAt,canStartLong,companionSleep} from "./mucarito-interaction.mjs"
import Wg from "./mucaro-atlas.png"
import { bounds as SPRITE_BOUNDS, frames as ty, motions as vr } from "./mucaro-movement.mjs"
function mountSprite(){
 const pet=document.createElement("button"), art=document.createElement("span")
 pet.id="sprite-v2"; pet.type="button"; pet.ariaLabel="Mucarito"
 pet.title="Use arrows · Return to perch with Enter · Double-click empty space to summon"
 pet.style.cssText="position:fixed;left:0;top:0;width:50px;height:50px;z-index:9000;background:none;border:0;padding:0;touch-action:none;cursor:pointer;user-select:none;-webkit-user-drag:none;overflow:visible"
 art.style.cssText="display:block;width:50px;height:50px;background:url("+Wg+") no-repeat;background-size:600% 600%;transform-origin:50% 92%;pointer-events:none"
 pet.append(art);pet.hidden=true;document.body.append(pet)
 const reduce=matchMedia("(prefers-reduced-motion: reduce)")
 const controls='a,button,input,textarea,select,summary,label,[contenteditable],[role=button],[role=dialog],[role=menu],canvas,iframe,[data-map],[data-mucaro-no-summon]'
 let anchor,perch,manual,pos,trip,animation,raf,timer,mood="idle",since=0
 const mobile=!!document.querySelector('meta[name="sprite-lab"]')
 const key="mucaro.sprite.rc3"
 const defaults={home:mobile?52.8:70.4,chat:52.8,locked:false,quiet:false}
 function validate(data){
  if(!data||data.version!==3||Object.keys(data).some(k=>!["version","home","chat","homeXY","chatXY","locked","quiet"].includes(k)))throw Error()
  const clean={}
  for(const k of ["home","chat"]){
   const n=data[k],xy=data[k+"XY"]
   if(!Number.isFinite(n)||n<32||n>96)throw Error()
   clean[k]=Math.max(mobile?32:36,Math.min(mobile?80:96,n))
   if(xy!=null){
    if(!Array.isArray(xy)||xy.length!==2||!xy.every(v=>Number.isFinite(v)&&v>=0&&v<=1))throw Error()
    clean[k+"XY"]=xy
   }
  }
  for(const k of ["locked","quiet"]){
   if(typeof data[k]!=="boolean")throw Error()
   clean[k]=data[k]
  }
  return clean
 }
 let pref={...defaults}
 try{pref=validate(JSON.parse(localStorage.getItem(key)))}catch{}
 function settings(){return JSON.stringify({version:3,...pref})}
 function save(){try{localStorage.setItem(key,settings());window.webkit?.messageHandlers?.preferences?.postMessage(settings())}catch{notice("Temporary session only")}}
 const status=document.createElement("div")
 status.setAttribute("role","status")
 status.style.cssText="position:fixed;bottom:14px;left:14px;z-index:9500;background:#211916;color:white;border-radius:12px;font:14px system-ui;pointer-events:none"
 document.body.append(status)
 let hideStatus
 function notice(text){
  clearTimeout(hideStatus);status.textContent=text;status.style.padding="10px"
  hideStatus=setTimeout(()=>{status.textContent="";status.style.padding="0"},2000)
 }
 function exportSettings(){
  const a=document.createElement("a")
  a.href=URL.createObjectURL(new Blob([settings()],{type:"application/json"}))
  a.download="Mucaro-Preferences.json";a.click()
  setTimeout(()=>URL.revokeObjectURL(a.href),3000)
 }
 function restore(){
  const file=document.createElement("input")
  file.type="file";file.accept=".json"
  file.onchange=async()=>{
   try{
    const f=file.files[0];if(!f||f.size>1024)throw Error()
    const next=validate(JSON.parse(await f.text()))
    pref=next;save();boxes=null;sync();render();notice("Preferences restored")
   }catch{notice("Invalid preferences. Settings unchanged.")}
  }
  file.click()
 }
 const root=document.querySelector("#root")
 const obstacles=controls+",[role=link],[role=tab],[role=menuitem],[role=switch],[role=slider],.mucaro-home-content header,.mucaro-stage-dock"+',.composer,.assistant-bubble,.user-bubble,.message,.mucaro-character,details[open],.feed p,.feed pre,[role="toolbar"]'
 let page="home",routeId=null,size=48,hit=48,boxes,frame=0,frameTimer,press,hold,tap,ignore=false,lastTap=-Infinity
 let reaction=null,reactionIndex=0,lastReaction=-Infinity,nextLong=-Infinity,lastHold=-Infinity,pendingMenu=false,activeManual=null,suspended=false,suspendedDirectory=null,dragStart=null;
 const workspaceBounds=()=>({left:0,top:Math.max(0,Math.min(innerHeight-hit,root.querySelector(".mucaro-command-band")?.getBoundingClientRect().bottom||0)),right:innerWidth,bottom:innerHeight});
 const clamp=point=>clampPet(point,workspaceBounds(),hit);
 function shownPoint(){
  if(animation&&trip){const r=pet.getBoundingClientRect();return clamp([r.left,r.top])}
  return pos&&clamp(pos)
 }
 function clearReaction(){reaction=null;lastTap=-Infinity;clearTimeout(tap)}
 function react(double=false){
  if(companionSleep.wake()){clearReaction();wake=performance.now();activity=wake;render();return}
  const now=performance.now();if(reaction?.long&&now-reaction.start<reaction.duration)return;
  if(!anchor||pet.hidden||suspended||press||trip||!panel.hidden||!canReact(now,lastReaction,pref.quiet))return;
  reaction={...reactionFor(reactionIndex++,double),start:now};lastReaction=now;render()
 }
 function performLong(kind,{holdGesture=false}={}){
  if(kind==="sleep"){if(!anchor||pet.hidden||suspended||trip||press?.dragging||press&&!holdGesture)return;clearReaction();companionSleep.sleep();render();return}
  if(companionSleep.get())return;
  const now=performance.now(),routine=longReactionFor(kind);
  if(!routine||!anchor||pet.hidden||suspended||trip||press?.dragging||press&&!holdGesture)return;
  if(!canStartLong(now,nextLong,{quiet:pref.quiet,reduced:reduce.matches,busy:!["idle","joy"].includes(mood),active:!!(reaction?.long&&now-reaction.start<reaction.duration)}))return;
  close();clearReaction();reaction={...routine,long:true,start:now};nextLong=now+routine.duration+300;lastReaction=now;render()
 }
 function holdGesture(){
  if(!press||press.dragging||press.longPressed)return;
  press.longPressed=true;ignore=true;lastHold=performance.now();clearTimeout(tap);lastTap=-Infinity;
  performLong("sleep",{holdGesture:true})
 }
 function dimensions(){
  const n=Math.min(pref[page],mobile?80:96,Math.max(44,Math.floor(innerWidth*.18)),Math.max(44,Math.floor(innerHeight*.2)))
  if(n===size&&pet.dataset.size)return
  size=n;hit=Math.max(48,n)
  pet.dataset.size=String(size)
  pet.style.width=pet.style.height=hit+"px"
  art.style.width=art.style.height=size+"px"
  art.style.margin="auto"
  const actual=shownPoint();stopMotion();if(actual)pos=clamp(actual);boxes=null;pet.dataset.phase="resize"
 }
 function safe(p){
  if(!p)return false
  const [x,y]=p;const bounds=workspaceBounds();if(x<bounds.left||y<bounds.top||x+hit>bounds.right||y+hit>bounds.bottom)return false
  if(!boxes){
   const feed=root.querySelector(".feed"),clip=feed?.getBoundingClientRect()
   boxes={outside:[],inside:[],clip}
   for(const el of root.querySelectorAll(obstacles)){
    if(getComputedStyle(el).visibility==="hidden"||el.closest("[hidden],[aria-hidden=true],[inert]"))continue;
    if(feed?.contains(el)&&clip.height&&!el.matches('[role=menu],[role=dialog]'))boxes.inside.push(el)
    else{
     // Only the part its scroll area shows: a control scrolled under the top bar is not in the way there.
     const r=el.getBoundingClientRect(),c=el.parentElement?.closest(".workspace,.conversation-list")?.getBoundingClientRect()
     const b=c?{left:r.left,right:r.right,top:Math.max(r.top,c.top),bottom:Math.min(r.bottom,c.bottom)}:r
     if(r.width&&r.height&&b.bottom>b.top&&b.bottom>0&&b.top<innerHeight)boxes.outside.push(b)
    }
   }
  }
  const overlaps=b=>b.right>x&&b.left<x+hit&&b.bottom>y&&b.top<y+hit
  if(boxes.outside.some(overlaps))return false
  if(!boxes.clip||!overlaps(boxes.clip))return true
  if(!boxes.inner)boxes.inner=boxes.inside.map(el=>el.getBoundingClientRect()).filter(b=>b.width&&b.height&&overlapsFeed(b,boxes.clip))
  return !boxes.inner.some(overlaps)
 }
 function overlapsFeed(b,f){return b.bottom>f.top&&b.top<f.bottom&&b.left<f.right&&b.right>f.left}
 function dock(){
  const b=anchor.getBoundingClientRect()
  const preferred=clamp([b.left+(b.width-hit)/2,b.bottom-hit])
  if(safe(preferred))return preferred
  const {top}=workspaceBounds(),choices=[[innerWidth-hit-12,top+12],[12,top+12],[(innerWidth-hit)/2,top+8],[12,innerHeight-hit-12],[innerWidth-hit-12,innerHeight-hit-12]];
  for(let y=top+8;y+hit<innerHeight;y+=Math.max(24,Math.floor(hit/2)))for(let x=8;x+hit<innerWidth;x+=Math.max(24,Math.floor(hit/2)))choices.push([x,y]);
  return nearestSafe(preferred,choices.map(clamp),safe)
 }
 function remember(point){
  activeManual=point?[point[0]/Math.max(1,innerWidth-hit),point[1]/Math.max(1,innerHeight-hit)]:null;
  if(routeId==="home"||routeId==="chat"){pref[page+"XY"]=activeManual;save()}
 }
 function queue(){
  boxes=null
  if(frame||document.hidden)return
  // In a visible webview mutation/route events can arrive without animation
  // frames. Sync the actual dock by a bounded timer if the next frame stalls.
  // Coalesce both paths and prevent a stale callback from re-running sync.
  let flushed=false
  const flush=()=>{
   if(flushed)return;flushed=true
   cancelAnimationFrame(frame);frame=0;clearTimeout(frameTimer);frameTimer=null
   if(!document.hidden)sync()
  }
  frame=requestAnimationFrame(flush);frameTimer=setTimeout(flush,160)
 }

 const smooth=t=>t*t*t*(10+t*(-15+6*t))
 const unit=t=>Math.max(0,Math.min(1,t))
 const transform=([x,y])=>"translate3d("+x+"px,"+y+"px,0)"
 function trajectory({from:a,to:b,d,fly,glide},t){
  // Reduced motion and Do not disturb: a short straight glide. No arc, no wings, and no jump either.
  if(glide){const k=smooth(unit(t));return clamp([a[0]+(b[0]-a[0])*k,a[1]+(b[1]-a[1])*k])}
  const u=unit((t-.055)/.855),k=smooth(u)
  const arc=Math.min(fly?96:12,d*.18,Math.min(a[1],b[1]))*4*k*(1-k)
  const settle=t<.055?1.8*Math.sin(Math.PI*t/.055)**2:t>.91?2*Math.sin(Math.PI*(t-.91)/.09)**2:0
  return clamp([a[0]+(b[0]-a[0])*k,a[1]+(b[1]-a[1])*k-arc+settle])
 }
 function stopMotion(){
  if(animation){animation.cancel();animation=null}
  trip=null
 }
 function move(to,route=false){
  if(animation&&trip){
   const r=pet.getBoundingClientRect()
   pos=clamp([r.left,r.top])
  }
  stopMotion();clearReaction()
  const d=pos?Math.hypot(to[0]-pos[0],to[1]-pos[1]):0
  if(!pos||d<2)pos=to
  else{
   const glide=reduce.matches||pref.quiet,fly=!glide&&(route||d>110||Math.abs(to[1]-pos[1])>22)
   const duration=glide?240:fly?Math.min(1450,525+.77*d):260+d*1.9
   trip={from:pos,to,start:performance.now(),fly,glide,d,duration};pet.dataset.lastFlightFrom=JSON.stringify(pos);pet.dataset.lastFlightTo=JSON.stringify(to);pet.dataset.lastFlightRoute=routeId||"";
   if(pet.animate){
    const n=Math.ceil(duration/12)
    const keys=Array.from({length:n+1},(_,i)=>({transform:transform(trajectory(trip,i/n))}))
    animation=pet.animate(keys,{duration,easing:"linear",fill:"both"})
   }
  }
  render()
 }
 let activity=performance.now(),wake=-Infinity
 const sleepAfter=300000
 function active(){
  const now=performance.now(),idle=now-activity
  activity=now
  if(!pet.hidden&&mood==="idle"&&!trip&&idle>=20000){
   if(idle>=sleepAfter&&!pref.quiet&&!reduce.matches)wake=now
   render()
  }
 }
 for(const name of ["pointermove","pointerdown","keydown","wheel","touchstart","focus"])window.addEventListener(name,active,{passive:true})
 function render(){
  clearTimeout(timer);cancelAnimationFrame(raf)
  if(!anchor||document.hidden||pet.hidden)return
  const now=performance.now(),age=now-since,still=reduce.matches||pref.quiet
  let phase="rest",pose="refNeutral",lift=0,tilt=0,sway=0,delay=0;
  if(reaction?.long&&(still||!["idle","joy"].includes(mood)))reaction=null
  const elapsed=animation?.currentTime??(trip?now-trip.start:0)
  if(trip&&(still&&!trip.glide||animation?.playState==="finished"||elapsed>=trip.duration)){pos=trip.to;stopMotion()}
  if(trip){
   const {from:a,to:b,fly,duration}=trip,t=unit(elapsed/duration),right=b[0]>a[0]
   const u=unit((t-.055)/.855)
   if(trip.glide)phase="glide"
   else if(t<.055){phase="anticipate";pose="refSide"}
   else if(t>=.91){phase="land";pose=t<.95?"refWings":"refNeutral"}
   else if(fly){
    phase="flight";tilt=(right?1:-1)*5*Math.sin(Math.PI*u)
    pose=(Math.abs(b[0]-a[0])<25?"flight":right?"right":"left")+(Math.sin(u*Math.PI*2*Math.max(2,Math.round(duration/255)))>=0?"Up":"Down")
   }else{
    phase="hop";pose=u<.2||u>.8?"refSide":"refWings";tilt=(right?1:-1)*4*Math.sin(2*Math.PI*u)
   }
   pos=trajectory(trip,t)
  }else if(press?.dragging){
   phase="dragging";pose=still?"refNeutral":"refWings";tilt=still?0:Math.max(-8,Math.min(8,(press.direction||0)*.4))
  }else if(reaction&&now-reaction.start<reaction.duration){
   const elapsed=now-reaction.start,t=unit(elapsed/reaction.duration);
   phase="reaction-"+reaction.name;
   if(reaction.long){
    const f=longFrameAt(reaction.name,elapsed);
    if(f){({pose,lift,tilt,sway}=f);delay=16}
   }else{
    // Never disguise a real run or attention/error as an idle expression.
    const busyPose={failed:"refProblem",notify:"refAttention",waiting:"refPonder",working:"refLaptop"}[mood];
    pose=busyPose||reaction.pose;
    if(!busyPose&&!still){
     if(reaction.name==="playful")pose=t<.25?"refCelebrate":t<.52?"refWings":t<.78?"refWave":"refNeutral";
     else if(reaction.name==="flutter")pose=Math.sin(t*4*Math.PI)>0?"refWings":"refSide";
     else if(t>.78)pose="refNeutral";
     lift=(reaction.name==="playful"?9:4)*Math.sin(Math.PI*t)**2;
     tilt=(reaction.name==="curious"?9:4)*Math.sin(t*2*Math.PI)*Math.sin(Math.PI*t);
    }
    delay=still?reaction.duration-elapsed:16
   }
  }else if(mood==="failed")pose="refProblem"
  else if(mood==="notify")pose="refAttention"
  else if(mood==="waiting")pose="refPonder"
  else if(mood==="working"){phase="typing";pose="refLaptop"}
  else if(companionSleep.get()){phase="sleep";pose="refRest"}
  else if(mood==="joy"&&age<850){pose="refCelebrate";lift=still?0:5*Math.sin(Math.PI*age/850)**2;delay=still?851-age:16}
  else if(!still){
   const idle=now-activity,w=now-wake
   if(w<900){
    phase="wake";pose=w<160?"refRest":w<610?"refWings":w<800?"refWave":"refNeutral"
    lift=4*Math.sin(Math.PI*w/900)**2;tilt=4*Math.sin(w*Math.PI*4/900);delay=16
   }else if(idle>=sleepAfter){
    phase="sleep";pose="refRest"
    const f=unit((idle-sleepAfter)/700)
    lift=-2*smooth(f);tilt=-4*smooth(f);delay=f<1?16:0
   }else if(idle>=sleepAfter-1600){
    phase="drowsy";pose=idle<sleepAfter-850?"refPonder":"refRest"
    tilt=5*Math.sin(Math.PI*(sleepAfter-idle)/1600);delay=16
   }else if(idle>=20000&&idle<21200){
    phase="curious";pose="refSide";tilt=8*Math.sin(Math.PI*(idle-20000)/1200)**2;delay=16
   }else if(idle>=90000&&idle<91400){
    phase="stretch";pose="refWings";lift=3*Math.sin(Math.PI*(idle-90000)/1400)**2;delay=16
   }else{
    pose=age%4800<4660?"refNeutral":"blink"
    delay=Math.min((pose==="blink"?4800:4660)-age%4800,[20000,90000,sleepAfter-1600].find(n=>n>idle)-idle)
   }
  }
  const [x,y]=ty[pose], dy=(236-SPRITE_BOUNDS[pose][3])*size/256
  if(pet.dataset.pose!==pose)art.style.backgroundPosition=x*20+"% "+y*20+"%"
  art.style.transform="translate("+sway+"px,"+((phase==="flight"?0:dy)-lift)+"px) rotate("+tilt+"deg)"
  // In step with the flight too: WebKit can drop a finished animation before the next frame, and the owl's own
  // transform was then still the perch it had left.
  pet.style.transform=transform(pos)
  if(pet.style.pointerEvents!==(trip||suspended?"none":"auto"))pet.style.pointerEvents=trip||suspended?"none":"auto";
  if(suspendedDirectory){
   const b=suspendedDirectory.getBoundingClientRect(),[x,y]=pos;
   pet.style.visibility=b.right>x&&b.left<x+hit&&b.bottom>y&&b.top<y+hit?"hidden":"visible";
  }else pet.style.removeProperty("visibility")
  pet.toggleAttribute("data-user-sleep", companionSleep.get());
  // WebKit maps title to AXHelp, but not aria-description. Report actual user intent
  // and the dance phase without changing the stable accessible button name.
  const title=companionSleep.get()?"Sleeping by your request. Activate to wake Mucarito.":phase==="reaction-dance"?"Dancing · Mucarito":"Mucarito · Tap to greet · Double-tap to play · Right-click to dance · Hold to sleep · Tap to wake · Drag to move · Shift+right-click for controls";
  if(pet.title!==title)pet.title=title;
  pet.setAttribute("aria-description",companionSleep.get()?"Sleeping by your request. Activate to wake Mucarito. Drag or use arrows to move. Shift F10 opens controls.":"Activate for a greeting. Double-tap to play. Right-click or D to dance. Hold or H to sleep. Drag or use arrow keys to move. Shift F10 opens controls including Chat. Home returns to perch.");
  pet.toggleAttribute("data-laptop-active", pose==="refLaptop"&&mood==="working"&&!still&&phase==="typing");
  if(pet.dataset.pose!==pose)pet.dataset.pose=pose
  if(pet.dataset.phase!==phase)pet.dataset.phase=phase
  if(pet.dataset.mood!==mood)pet.dataset.mood=mood
  pet.toggleAttribute("data-owl-in-flight",!!trip?.fly);
  pet.dataset.reaction=phase.startsWith("reaction-")?phase.slice(9):"";
  pet.toggleAttribute("data-dragging",!!press?.dragging);
  if(trip)raf=requestAnimationFrame(render)
  else if(delay>0)timer=setTimeout(render,Math.ceil(delay)+1);
  if(pendingMenu&&!trip&&!suspended){pendingMenu=false;queueMicrotask(menu)}
 }
 const panel=document.createElement("div")
 panel.id="owl-options";panel.hidden=true;panel.setAttribute("role","group");panel.ariaLabel="Mucarito controls"
 panel.style.cssText="position:fixed;z-index:9100;background:#211916;color:#fff6ed;border:1px solid #846453;border-radius:16px;padding:9px;width:208px;box-sizing:border-box;max-height:calc(100vh - 16px);overflow:auto;font:14px system-ui;box-shadow:0 8px 28px #0005"
 document.body.append(panel)
 pet.title="Mucarito · Tap to greet · Double-tap to play · Right-click to dance · Hold to sleep · Tap to wake · Drag to move · Shift+right-click for controls"
 pet.setAttribute("aria-controls",panel.id)
 pet.setAttribute("aria-expanded","false")
 pet.setAttribute("aria-keyshortcuts","Shift+F10 D H Home ArrowUp ArrowDown ArrowLeft ArrowRight")
 pet.setAttribute("aria-description","Activate for a greeting. Double-tap to play. Right-click or D to dance. Hold or H to sleep; tap again to wake. Drag or use arrow keys to move. Shift F10 opens controls including Chat. Home returns to perch.")
 panel.addEventListener("keydown",e=>{
  if(e.key!=="Tab")return
  const list=panel.querySelectorAll("button,input")
  if(e.shiftKey&&e.target===list[0]){e.preventDefault();list[list.length-1].focus()}
  else if(!e.shiftKey&&e.target===list[list.length-1]){e.preventDefault();list[0].focus()}
 })
 function close(){panel.hidden=true;pet.setAttribute("aria-expanded","false")}
 function cancel(){
  clearReaction();clearTimeout(hold);
  if(press?.dragging&&dragStart){pos=shownPoint();stopMotion();press=null;ignore=true;const restore=clamp(dragStart);dragStart=null;move(safe(restore)?restore:dock()||restore);return}
  press=null;dragStart=null;ignore=true;close();sync()
 }
 function sync(){
  const confirmedWorking=!!root.querySelector(".chat[data-response-working=true]");
  const next=Array.from(root.querySelectorAll("main [data-mucaro-baby]")).find(e=>e.getClientRects().length);
  const modal=!!root.querySelector('dialog[open],[aria-modal=true]'),inert=!!root.querySelector("main[inert]");
  const directory=root.querySelector(".mucaro-workspace-directory");
  if(next&&inert&&directory&&!modal&&anchor&&pos&&!pet.hidden&&!document.hidden){
   // A directory is not a page. Keep the current flight alive and only occlude
   // the pet where the actual directory covers it. Retarget from the moving
   // geometry when the next workspace is selected rather than freezing/resetting.
   clearReaction();clearTimeout(hold);close();press=null;dragStart=null;
   if(mood==="working"&&!confirmedWorking){mood="idle";since=performance.now()}
   else if(confirmedWorking){mood="working";since=performance.now()}
   suspended=true;suspendedDirectory=directory;pet.setAttribute("aria-hidden","true");render();return
  }
  suspendedDirectory=null;
  if(!next||inert||modal||innerWidth<48||innerHeight<48||document.hidden){
   clearReaction();clearTimeout(hold);close();
   const actual=shownPoint();stopMotion();if(actual)pos=actual;press=null;dragStart=null;
   if(!next&&root.querySelector("main")?.dataset.workspace==="home"){
    anchor=null;routeId="home";manual=null;activeManual=null;pet.dataset.workspace="home";
   }
   suspended=true;pet.hidden=true;pet.style.removeProperty("visibility");pet.setAttribute("aria-hidden","true");return
  }
  const nextRoute=root.querySelector("main")?.dataset.workspace||"home";
  const route=nextRoute!==routeId;
  const first=!routeId;
  if(route){clearReaction();close();clearTimeout(hold);press=null;dragStart=null;activeManual=null}
  anchor=next;perch=next.dataset.perch;routeId=nextRoute;pet.dataset.workspace=routeId;
  page=nextRoute==="home"?"home":"chat";dimensions();
  const state=confirmedWorking?"working":pref.quiet?"idle":next.dataset.mood||"idle";
  const changed=state!==mood;
  if(changed){mood=state;if(reaction&&!["idle","joy"].includes(mood))clearReaction();since=performance.now();activity=since;wake=-Infinity}
  if(press)return;
  if(first&&root.querySelector(".app")?.dataset.owlLaunch!=="transforming"&&(routeId==="home"||routeId==="chat"))activeManual=pref[page+"XY"]||null;
  manual=activeManual&&clamp([activeManual[0]*(innerWidth-hit),activeManual[1]*(innerHeight-hit)]);
  const target=safe(manual)?manual:dock();
  if(!target){const actual=shownPoint();stopMotion();if(actual)pos=actual;pet.hidden=true;suspended=true;close();return}
  const wasSuspended=suspended;suspended=false;pet.hidden=false;pet.style.removeProperty("visibility");pet.removeAttribute("aria-hidden");
  const transforming=root.querySelector(".app")?.dataset.owlLaunch==="transforming";
  if(transforming){
   // The large-to-small overlay owns this flight; report only its destination.
   stopMotion();pos=target;render();return
  }
  const end=trip?.to||pos;
  if(!end||Math.hypot(end[0]-target[0],end[1]-target[1])>1)move(target,route||wasSuspended);
  else {
   // Two workspaces may share the exact same physical ledge. Retain the
   // continuous current trajectory rather than restart it merely because its
   // destination has a new route ID.
   if(route){pet.dataset.lastFlightRoute=routeId;pet.dataset.lastFlightTo=JSON.stringify(target)}
   if(changed||route||wasSuspended||!trip&&pet.dataset.phase!=="rest")render()
  }
  if(pendingMenu&&!trip){pendingMenu=false;menu()}
 }
 function closestLanding(p){
  boxes=null;const target=clamp(p);
  if(safe(target))return target;
  const [x,y]=target,candidates=[];
  for(const b of [...boxes.outside,...boxes.inner||[]]){
   if(b.right<x||b.left>x+hit||b.bottom<y||b.top>y+hit)continue;
   for(const a of [x,b.left-hit-3,b.right+3])for(const c of [y,b.top-hit-3,b.bottom+3])candidates.push(clamp([a,c]));
  }
  // Occupied controls can span several adjacent rows. Search locally and then
  // choose the closest valid landing rather than jumping back to the old dock.
  const bounds=workspaceBounds(),step=Math.max(16,Math.floor(hit/3));
  for(let dy=-3*hit;dy<=3*hit;dy+=step)for(let dx=-3*hit;dx<=3*hit;dx+=step)candidates.push(clamp([x+dx,y+dy]));
  candidates.push(clamp([bounds.left,y]),clamp([bounds.right-hit,y]),clamp([x,bounds.top]),clamp([x,bounds.bottom-hit]));
  if(dragStart)candidates.push(clamp(dragStart));
  const fallback=dock();if(fallback)candidates.push(fallback);
  return nearestSafe(target,candidates,safe)
 }
 function place(p,nearby=false){
  if(!anchor||pet.hidden||pref.locked)return;
  boxes=null;const target=nearby?closestLanding(p):clamp(p);
  if(safe(target)){remember(target);move(target)}
 }
 function reset(){if(!pref.locked){remember(null);boxes=null;sync()}}
 function resize(n){
  pref[page]=Math.max(mobile?32:36,Math.min(mobile?80:96,Math.round(n*10)/10))
  save();boxes=null;sync()
 }
 function chat(){
  close()
  if(mobile){window.webkit?.messageHandlers?.chat?.postMessage("focus");return}
  if(routeId==="home")root.querySelector(".mucaro-home-primary")?.click()
  else if(routeId==="chat")root.querySelector(".composer textarea,.composer [contenteditable=true]")?.focus({preventScroll:true})
  else window.dispatchEvent(new Event("mucarito-open-chat"))
 }
 function menu(){
  clearReaction();clearTimeout(hold);press=null;ignore=true;render()
  panel.replaceChildren()
  function item(label,action){
   const b=document.createElement("button")
   b.type="button";b.textContent=label
   b.style.cssText="display:block;width:100%;background:none;color:inherit;border:0;border-radius:8px;padding:9px 10px;text-align:left;font:inherit;cursor:pointer;min-height:"+(mobile?44:34)+"px"
   b.onmouseenter=()=>b.style.background="#49362c";b.onmouseleave=()=>b.style.background="none"
   b.onclick=()=>{close();pet.focus({preventScroll:true});action()}
   panel.append(b)
  }
  item(routeId!=="chat"&&!mobile?"Open Chat":"Focus composer",chat)
  item("Dance",()=>performLong("dance"));item(companionSleep.get()?"Wake Mucarito":"Put Mucarito to sleep",()=>{if(!companionSleep.wake())performLong("sleep")});
  const label=document.createElement("label"),slider=document.createElement("input")
  label.style.cssText="display:block;padding:8px 10px;color:#efc2aa"
  slider.type="range";slider.step="0.1";slider.min=mobile?32:36;slider.max=mobile?80:96;slider.value=pref[page];slider.ariaLabel="Companion size"
  slider.style.cssText="display:block;width:100%;accent-color:#c79a82;margin:9px 0"
  function caption(){label.firstChild.nodeValue="Size · "+size+(mobile?" pt":" px")}
  label.append("Size",slider);caption();panel.append(label)
  slider.oninput=()=>{resize(+slider.value);caption()}
  item(pref.locked?"Unlock position":"Lock position",()=>{pref.locked=!pref.locked;if(pref.locked)remember(pos);save()})
  if(!pref.locked)item("Return to perch",reset)
  item(pref.quiet?"Enable reactions":"Do not disturb",()=>{pref.quiet=!pref.quiet;save();sync();render()})
  if(!mobile){item("Save settings to file",exportSettings);item("Load settings from file",restore)}
  item("Reset settings",()=>{pref={...defaults};save();sync();render()})
  if(!mobile)item("Hide companion",()=>window.dispatchEvent(new Event("mucaro-rc2-hide")))
  panel.hidden=false;pet.setAttribute("aria-expanded","true")
  const [x,y]=pos
  const w=panel.offsetWidth,h=panel.offsetHeight
  const avoid=[pet,...root.querySelectorAll(obstacles+",h1")].map(el=>el.getBoundingClientRect()).filter(b=>b.width&&b.height)
  const choices=[[x+(hit-w)/2,y+hit+8],[x+(hit-w)/2,y-h-8],[x+hit+8,y],[x-w-8,y],[x,y+hit+8],[x,y-h-8],[8,innerHeight-h-8],[innerWidth-w-8,8]]
  const rated=choices.map(([a,b])=>{
   const l=Math.max(8,Math.min(innerWidth-w-8,a)),t=Math.max(8,Math.min(innerHeight-h-8,b))
   const area=r=>Math.max(0,Math.min(l+w,r.right)-Math.max(l,r.left))*Math.max(0,Math.min(t+h,r.bottom)-Math.max(t,r.top))
   const distance=Math.hypot(Math.max(0,l-x-hit,x-l-w),Math.max(0,t-y-hit,y-t-h))
   return {l,t,cost:avoid.reduce((n,r)=>n+area(r),0)+area(avoid[0])*50+distance*55}
  }).sort((a,b)=>a.cost-b.cost)
  panel.style.left=rated[0].l+"px";panel.style.top=rated[0].t+"px"
  panel.firstChild.focus({preventScroll:true})
 }
 if(mobile){
  let pinch
  const span=e=>Math.hypot(e.touches[1].clientX-e.touches[0].clientX,e.touches[1].clientY-e.touches[0].clientY)
  pet.addEventListener("touchstart",e=>{
   if(e.touches.length!==2)return
   e.preventDefault();cancel();pinch={start:Math.max(1,span(e)),size}
  },{passive:false})
  pet.addEventListener("touchmove",e=>{
   if(!pinch||e.touches.length!==2)return
   e.preventDefault();resize(pinch.size*span(e)/pinch.start)
  },{passive:false})
  pet.ontouchend=pet.ontouchcancel=()=>{pinch=null}
 }
 pet.oncontextmenu=e=>{
  e.preventDefault();e.stopPropagation();
  if(e.shiftKey){menu();return}
  // Touch/native context events may arrive after the hold timer; do not turn
  // that gesture into a second (different) routine.
  if(press?.pointerType==="touch"||performance.now()-lastHold<700)return;
  performLong("dance")
 }
 window.addEventListener("mucarito-open-controls",()=>{if(!pet.hidden&&!suspended&&!trip)menu();else{pendingMenu=true;queue()}})
 pet.onpointerdown=e=>{
  if(e.button||press||!e.isPrimary||e.ctrlKey||e.metaKey||e.altKey||e.shiftKey){ignore=true;return}
  close();ignore=false;clearTimeout(tap);
  const actual=shownPoint();if(!actual)return;
  try{pet.setPointerCapture(e.pointerId)}catch{if(e.isTrusted){cancel();return}}
  press={id:e.pointerId,x:e.clientX,y:e.clientY,origin:actual,dragging:false,direction:0,pointerType:e.pointerType,longPressed:false};
  hold=setTimeout(holdGesture,HOLD_DELAY)
 }
 pet.onpointermove=e=>{
  if(press?.id!==e.pointerId||press.longPressed)return;
  const dx=e.clientX-press.x,dy=e.clientY-press.y;
  if(!press.dragging&&!isDrag(dx,dy))return;
  clearTimeout(hold);clearReaction();ignore=true;
  if(pref.locked)return;
  if(!press.dragging){dragStart=press.origin;pos=shownPoint();stopMotion();press.dragging=true;}
  press.direction=Math.sign(dx);pos=clamp([press.origin[0]+dx,press.origin[1]+dy]);render();e.preventDefault()
 }
 pet.ondragstart=e=>e.preventDefault()
 pet.onlostpointercapture=pet.onpointercancel=pet.onpointerup=e=>{
  if(press?.id!==e.pointerId)return;
  if(e.type==="pointerup"&&!press.longPressed&&isDrag(e.clientX-press.x,e.clientY-press.y))pet.onpointermove(e);
  clearTimeout(hold);const dragging=press.dragging,longPressed=press.longPressed;
  if(longPressed){press=null;ignore=true;dragStart=null;render();return}
  if(e.type!=="pointerup"){cancel();return}
  press=null;
  if(dragging){const target=closestLanding(pos);dragStart=null;ignore=true;if(target){remember(target);move(target)}else sync();return}
  dragStart=null;sync()
 }
 pet.onclick=e=>{
  if(e.detail===0){if(panel.hidden)react(false);return}
  if(ignore||e.ctrlKey||e.metaKey||e.altKey||e.shiftKey)return;
  if(companionSleep.get()){react(false);return}
  clearTimeout(tap);
  const now=performance.now();
  if(now-lastTap<=TAP_WINDOW){lastTap=-Infinity;react(true)}
  else {lastTap=now;tap=setTimeout(()=>{lastTap=-Infinity;if(!press&&panel.hidden&&!pet.hidden)react(false)},TAP_WINDOW)}
 }
 addEventListener("blur",()=>{if(press||!panel.hidden)cancel();clearTimeout(tap)})
 pet.onkeydown=e=>{
  if(e.key==="ContextMenu"||e.key==="F10"&&e.shiftKey){e.preventDefault();menu();return}
  if(!e.ctrlKey&&!e.altKey&&!e.metaKey&&!e.shiftKey&&["d","h"].includes(e.key.toLowerCase())){e.preventDefault();performLong(e.key.toLowerCase()==="d"?"dance":"sleep");return}
  if(e.key==="Home"){e.preventDefault();reset();return}
  const delta={ArrowLeft:[-24,0],ArrowRight:[24,0],ArrowDown:[0,24],ArrowUp:[0,-24]}[e.key]
  if(delta&&!e.metaKey&&!e.altKey&&!e.ctrlKey){e.preventDefault();e.stopPropagation();place(pos.map((v,i)=>v+delta[i]))}
 }
 pet.addEventListener("wheel",e=>{if(e.altKey){e.preventDefault();resize(pref[page]-Math.sign(e.deltaY)*4)}},{passive:false})
 document.addEventListener("pointerdown",e=>{if(!panel.contains(e.target)&&!pet.contains(e.target)){clearTimeout(tap);close()}},true)
 document.addEventListener("keydown",e=>{if(e.key==="Escape"&&(press||!panel.hidden||document.activeElement===pet)){e.preventDefault();e.stopPropagation();cancel();pet.focus({preventScroll:true})}},true)
 document.addEventListener("dblclick",e=>{
  if(!panel.hidden||!blankDoubleClick(e,document.body,el=>!el.closest('.message,.composer,[role=switch],[role=checkbox],[role=radio],[role=toolbar],[data-action],[onclick],[tabindex]:not([tabindex="-1"]),video,audio')))return
  if(e.composedPath().some(n=>n instanceof Element&&n!==root&&(n.onclick||n.ondblclick||getComputedStyle(n).cursor==="pointer")))return
  place([e.clientX-hit/2,e.clientY-hit/2],true)
 })
 function inFeed(node){
  return page==="chat"&&!manual&&anchor&&pos&&boxes?.clip&&pos[1]+hit<=boxes.clip.top&&node instanceof Element&&node.closest(".feed")
 }
 new MutationObserver(records=>{
  if(records.every(r=>r.type==="childList"&&inFeed(r.target)&&[...r.addedNodes,...r.removedNodes].every(n=>n.nodeType===3)))return
  queue()
 }).observe(root,{childList:true,subtree:true,attributes:true,attributeFilter:["data-workspace","data-owl-launch","data-perch","data-mood","data-response-working","hidden","inert","aria-modal","open","class","style"]})
 new ResizeObserver(queue).observe(root)
 addEventListener("resize",()=>{close();queue()})
 document.addEventListener("visibilitychange",()=>{boxes=null;sync()})
 document.addEventListener("scroll",e=>{if(!panel.contains(e.target)&&!inFeed(e.target))queue()},true)
 reduce.addEventListener("change",()=>{if(reduce.matches&&reaction?.long)clearReaction();if(trip)move(trip.to);else render()})
 companionSleep.subscribe(()=>{clearReaction();render()})
 sync()
}
mountSprite()
