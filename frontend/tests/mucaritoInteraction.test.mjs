import test from "node:test";
import assert from "node:assert/strict";
import {reactionFor,SINGLE_REACTIONS,PLAYFUL,TAP_WINDOW,REACTION_COOLDOWN,canReact,isDrag,clampPet,nearestSafe} from "../src/companion/mucarito-interaction.mjs";
test("single greeting sequence cycles deterministically and double tap is distinct",()=>{
 assert.deepEqual(SINGLE_REACTIONS.map(x=>x.name),["greet","curious","celebrate","flutter"]);
 assert.equal(reactionFor(4).name,"greet");assert.equal(reactionFor(-1).name,"flutter");
 assert.equal(reactionFor(3,true),PLAYFUL);assert.ok(TAP_WINDOW<REACTION_COOLDOWN);
});
test("quiet mode and repeated taps cannot extend unbounded reaction",()=>{
 assert.equal(canReact(1000,0),false);assert.equal(canReact(REACTION_COOLDOWN,0),true);assert.equal(canReact(5000,0,true),false);
 assert.ok(SINGLE_REACTIONS.every(x=>x.duration<=REACTION_COOLDOWN));assert.ok(PLAYFUL.duration<=REACTION_COOLDOWN);
});
test("drag threshold distinguishes touch jitter and clamps hitbox above reserved header",()=>{
 assert.equal(isDrag(3,3),false);assert.equal(isDrag(6,0),true);
 const bounds={left:0,top:56,right:390,bottom:820};
 assert.deepEqual(clampPet([-90,-90],bounds,50),[0,56]);assert.deepEqual(clampPet([900,999],bounds,50),[340,770]);
 assert.deepEqual(clampPet([130,180],bounds,50),[130,180]);
});
test("nearest legal ledge excludes occupied area and never invents a position",()=>{
 const legal=([x,y])=>x>=50&&y>=50;
 assert.deepEqual(nearestSafe([0,0],[[100,100],[60,60],[5,5]],legal),[60,60]);assert.equal(nearestSafe([0,0],[[2,2]],legal),undefined);
});

import {HOLD_DELAY,longReactionFor,longFrameAt,canStartLong} from "../src/companion/mucarito-interaction.mjs";
test("right-click dance and long-click stretch have distinct exact finite timelines",()=>{
 const dance=longReactionFor("dance"),stretch=longReactionFor("stretch");
 assert.equal(dance.duration,8400);assert.equal(stretch.duration,4700);
 for(const routine of [dance,stretch]){
  assert.equal(routine.frames.reduce((a,[_,n])=>a+n,0),routine.duration);
  assert.ok(routine.frames.length>10);assert.equal(longFrameAt(routine.name,routine.duration),null);
  for(let ms=0;ms<routine.duration;ms+=100){const f=longFrameAt(routine.name,ms);assert.ok(f.pose);assert.ok(Math.abs(f.sway)<=12);assert.ok(Math.abs(f.tilt)<=15);assert.ok(Math.abs(f.lift)<=14)}
 }
 assert.notDeepEqual(dance.frames,stretch.frames);assert.ok(dance.frames.some(([pose])=>pose==="refCelebrate"));assert.ok(stretch.frames.some(([pose])=>pose==="refRest"));
 assert.ok(HOLD_DELAY>TAP_WINDOW);
});
test("long gestures are disabled while reduced motion, quiet, busy, or already active",()=>{
 assert.equal(canStartLong(100,100),true);assert.equal(canStartLong(99,100),false);
 for(const key of ["reduced","quiet","busy","active"])assert.equal(canStartLong(1000,0,{[key]:true}),false);
});

import {makeSleepIntent} from "../src/companion/mucarito-interaction.mjs";
test("explicit sleep is launch scoped, idempotent and only explicit wake clears",()=>{
 const a=makeSleepIntent(),b=makeSleepIntent();let changes=0;
 const dispose=a.subscribe(()=>changes++);
 assert.equal(a.get(),false);a.sleep();a.sleep();assert.equal(a.get(),true);assert.equal(b.get(),false);
 assert.equal(changes,1);assert.equal(a.wake(),true);assert.equal(a.wake(),false);assert.equal(changes,2);
 dispose();a.sleep();assert.equal(changes,2)
});
