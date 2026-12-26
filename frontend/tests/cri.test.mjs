import test from "node:test";import assert from "node:assert/strict";import {resolveActivity} from "../src/cri.js";
const v=(state="RUNNING",extra={})=>({state,calls:new Map(),...extra});
for(const state of ["COMPLETED","FAILED","CANCELLED","INTERRUPTED"])test(state,()=>assert.equal(resolveActivity(v(state)),null));
test("terminal event before refresh",()=>assert.equal(resolveActivity(v("RUNNING",{final:{}})),null));
test("error",()=>assert.equal(resolveActivity(v("RUNNING",{error:{}})),null));
test("tool and isolation",()=>{const a=v("RUNNING",{calls:new Map([["a",{status:"RUNNING"}]])});assert.equal(resolveActivity(a)[1],"Using tools");assert.equal(resolveActivity(v())[1],"Working");a.calls.get("a").status="EXECUTED";assert.equal(resolveActivity(a)[1],"Working")});
test("approval static",()=>assert.equal(resolveActivity(v("AWAITING_APPROVAL"))[2],false));
test("input static",()=>assert.equal(resolveActivity(v("AWAITING_INPUT"))[2],false));
test("stream",()=>assert.equal(resolveActivity(v("RUNNING",{lastActivity:"text_delta"}))[1],"Composing"));
test("unknown fails closed",()=>assert.equal(resolveActivity(v("UNKNOWN")),null));
test("historical plan is not activity",()=>assert.equal(resolveActivity(v("RUNNING",{plan:{},lastActivity:"plan"}))[1],"Working"));

test("cancel event before state refresh",()=>assert.equal(resolveActivity(v("RUNNING",{cancelled:true})),null));

test("registered search activity",()=>assert.equal(resolveActivity({state:"RUNNING",calls:new Map([["a",{status:"RUNNING",tool_name:"web.search"}]])})[0],"🔍"));
test("proposed search is not active",()=>assert.equal(resolveActivity({state:"RUNNING",calls:new Map([["a",{status:"PENDING_APPROVAL",tool_name:"web.search"}]])})[0],"🦉"));
test("mixed active tools remain generic",()=>assert.equal(resolveActivity({state:"RUNNING",calls:new Map([["a",{status:"RUNNING",tool_name:"web.search"}],["b",{status:"RUNNING",tool_name:"web.fetch"}]])})[0],"🛠️"));
