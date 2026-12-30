// Input policy is independent of the assistant's actual CRI state and provider.
export const TAP_WINDOW=240;
export const DRAG_THRESHOLD=6;
export const REACTION_COOLDOWN=1150;
export const SINGLE_REACTIONS=Object.freeze([
 {name:"greet",motion:"waveRight",pose:"refWave",duration:900,label:"¡Hola!"},
 {name:"curious",motion:"mucaritoCurious",pose:"refSide",duration:850,label:"¿Qué tal?"},
 {name:"celebrate",motion:"mucaritoCelebrate",pose:"refCelebrate",duration:950,label:"¡Qué bien!"},
 {name:"flutter",motion:"mucaritoFlutter",pose:"refWings",duration:900,label:"¡Pío!"}
]);
export const PLAYFUL=Object.freeze({name:"playful",motion:"mucaritoPlayful",pose:"refCelebrate",duration:1080,label:"¡Wepa!"});
export const reactionFor=(index,double=false)=>double?PLAYFUL:SINGLE_REACTIONS[((index%SINGLE_REACTIONS.length)+SINGLE_REACTIONS.length)%SINGLE_REACTIONS.length];
export function canReact(now,last,quiet=false){return !quiet&&now-last>=REACTION_COOLDOWN}
export function isDrag(dx,dy){return Math.hypot(dx,dy)>=DRAG_THRESHOLD}
export function clampPet([x,y],bounds,w,h=w){
 const cap=(v,lo,hi)=>Math.max(lo,Math.min(Math.max(lo,hi),v));
 return [cap(x,bounds.left,bounds.right-w),cap(y,bounds.top,bounds.bottom-h)];
}
export function nearestSafe(point,candidates,safe){
 const [x,y]=point;
 return [point,...candidates].filter(safe).sort((a,b)=>Math.hypot(a[0]-x,a[1]-y)-Math.hypot(b[0]-x,b[1]-y))[0];
}

// The long gestures are intentionally different and finite. All poses are from
// the already-approved atlas; the time table is also used by the hero sprite.
export const HOLD_DELAY=550;
const LONG_ROUTINES=Object.freeze({
 dance:Object.freeze({name:"dance",motion:"mucaritoDance",duration:8400,label:"¡A bailar!",frames:[
  ["refSide",300],["refWave",300],
  ["leftContact",180],["leftPass",180],["stepLeft",240],["refNeutral",200],
  ["rightContact",180],["rightPass",180],["stepRight",240],["refNeutral",200],
  ["refWings",300],["refWave",300],["refWings",300],["refCelebrate",300],
  ["flightUp",250],["flightDown",250],["refCelebrate",300],
  ["refWings",300],["refWave",350],["refSide",300],
  ["stepLeft",220],["leftPass",220],["refWings",280],["flightUp",280],["flightDown",280],["stepRight",220],["rightPass",220],["refCelebrate",500],["refWave",330],["refSide",450],["refNeutral",250]
 ]}),
 stretch:Object.freeze({name:"stretch",motion:"mucaritoStretch",duration:4700,label:"¡Qué sueño!",frames:[
  ["refNeutral",250],["blink",200],["refPonder",400],["refRest",600],
  ["refSide",350],["refWings",550],["wingLeft",350],["wingRight",350],
  ["refWings",450],["refRest",500],["blink",200],["refNeutral",500]
 ]})
});
export function longReactionFor(kind){return LONG_ROUTINES[kind]}
export function longMotion(kind){return LONG_ROUTINES[kind].frames}
export function canStartLong(now,nextAllowed,{quiet=false,reduced=false,busy=false,active=false}={}){
 return !quiet&&!reduced&&!busy&&!active&&now>=nextAllowed;
}
const unit=t=>Math.max(0,Math.min(1,t));
const pulse=t=>Math.sin(Math.PI*unit(t))**2;
export function longFrameAt(kind,elapsed){
 const routine=longReactionFor(kind);if(!routine||elapsed<0||elapsed>=routine.duration)return null;
 let t=elapsed,pose="refNeutral";
 for(const [frame,duration] of routine.frames){if(t<duration){pose=frame;break}t-=duration}
 if(kind==="dance"){
  // Measured low-amplitude steps, a wing flourish, two lifted beats and a bow.
  const step=unit((elapsed-600)/1400),flourish=unit((elapsed-2000)/1200),hop=unit((elapsed-3200)/1400),encore=unit((elapsed-5150)/2500),bow=unit((elapsed-7600)/800);
  return {pose,lift:3*pulse(step)+2*pulse(flourish)+8*pulse(hop)*Math.abs(Math.sin(hop*Math.PI*2))+10*pulse(encore)*Math.abs(Math.sin(encore*Math.PI*3))-2*pulse(bow),
   tilt:7*Math.sin(step*Math.PI*2)*Math.sin(step*Math.PI)+5*Math.sin(flourish*Math.PI*4)*Math.sin(flourish*Math.PI)+3*Math.sin(hop*Math.PI*2)+9*Math.sin(encore*Math.PI*4)*Math.sin(encore*Math.PI)-5*pulse(bow),
   sway:6*Math.sin(step*Math.PI*2)*Math.sin(step*Math.PI)+3*Math.sin(flourish*Math.PI*2)*Math.sin(flourish*Math.PI)+9*Math.sin(encore*Math.PI*2)*Math.sin(encore*Math.PI)}
 }
 const drowse=unit((elapsed-450)/1350),stretch=unit((elapsed-1800)/1700),settle=unit((elapsed-3500)/1200);
 return {pose,lift:-3*pulse(drowse)+5*pulse(stretch)-2*pulse(settle),
  tilt:-5*pulse(drowse)+5*Math.sin(stretch*Math.PI*2)*Math.sin(stretch*Math.PI)-2*pulse(settle),
  sway:2*Math.sin(stretch*Math.PI*2)*Math.sin(stretch*Math.PI)}
}

// Explicit user intent is session-only and shared by the large and small owl.
export function makeSleepIntent(){
 let sleeping=false;const listeners=new Set();
 const set=value=>{if(sleeping===value)return false;sleeping=value;for(const fn of listeners)fn();return true};
 return {get:()=>sleeping,subscribe:fn=>{listeners.add(fn);return()=>listeners.delete(fn)},sleep:()=>set(true),wake:()=>set(false)}
}
export const companionSleep=makeSleepIntent();
