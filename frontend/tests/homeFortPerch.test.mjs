import test from "node:test";import assert from "node:assert/strict";import {existsSync,readFileSync} from "node:fs";
const policy=new URL("../src/companion/home-fort-perch.mjs",import.meta.url);
async function load(){assert.ok(existsSync(policy),"fort-relative perch geometry missing");return import(policy)}
test("perch projects onto the connecting fort wall, not the horizon",async()=>{
 const {FORT_PERCH,projectFortPerch}=await load();
 assert.deepEqual(FORT_PERCH,{imageWidth:1536,imageHeight:1024,x:810,y:361,foot:0.92});
 for(const [width,height] of [[1100,650],[420,760],[1800,400],[800,500],[320,400]]){
  const p=projectFortPerch(width,height);
  assert.ok(Math.abs(p.x-(p.offsetX+FORT_PERCH.x*p.scale))<.00001);
  assert.ok(Math.abs(p.y-(p.offsetY+FORT_PERCH.y*p.scale))<.00001);
  assert.ok(p.x>=p.heroSize/2&&p.x<=width-p.heroSize/2);
  assert.ok(p.y-p.heroSize*FORT_PERCH.foot>=0&&p.y<=height);
  assert.ok(p.offsetX<=0&&p.offsetY<=0);
 }
});
test("small idle owl's painted feet align to same projected ledge",async()=>{
 const {smallPerchTop,FORT_PERCH}=await load();
 assert.ok(Math.abs((smallPerchTop(250,70,60)+(70-60)/2+FORT_PERCH.foot*60)-250)<.0001);
});
test("Home keeps the original large layout without a floating ledge",()=>{
 const home=readFileSync(new URL("../src/companion/MucaroHome.jsx",import.meta.url),"utf8");
 const css=readFileSync(new URL("../src/companion/mucaro-home.css",import.meta.url),"utf8");
 const controller=readFileSync(new URL("../src/companion/controller.js",import.meta.url),"utf8");
 assert.doesNotMatch(home,/projectFortPerch|mucaro-home-perch/);
 assert.doesNotMatch(css,/--mucaro-perch-/);
 assert.match(css,/margin-inline-end:clamp\(2rem,12vw,12rem\); width:clamp\(9rem,31vw,22rem\)/);
 assert.doesNotMatch(controller,/smallPerchTop/);
});
