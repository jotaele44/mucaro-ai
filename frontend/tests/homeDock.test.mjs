import test from "node:test";
import assert from "node:assert/strict";
import {dockMagnet,DOCK_ICON_SIZE,DOCK_GLYPH_SIZE} from "../src/companion/dock-magnet.mjs";

test("home dock rests 25 percent larger than the original",()=>{
 assert.equal(DOCK_ICON_SIZE,46*1.25);
 assert.equal(DOCK_GLYPH_SIZE,28*1.25);
});

test("near icons magnify smoothly while a distant icon stays at rest",()=>{
 const center=dockMagnet(0,0),near=dockMagnet(40,0),far=dockMagnet(90,0),outside=dockMagnet(120,0);
 assert.ok(center.scale>near.scale&&near.scale>far.scale&&far.scale>1);
 assert.deepEqual(outside,{scale:1,x:0,y:0});
 assert.ok(center.scale<=1.18);
});

test("magnetic movement points toward cursor and stays within 5px",()=>{
 for(const [x,y] of [[40,20],[-40,-20],[0,40],[30,-30]]){
  const a=dockMagnet(x,y);
  assert.ok(a.x*x>=0&&a.y*y>=0);
  assert.ok(Math.hypot(a.x,a.y)<=5);
 }
 assert.deepEqual(dockMagnet(0,0),{scale:1.18,x:0,y:0});
});
