import test from 'node:test';
import assert from 'node:assert/strict';
import {responseWorking} from '../src/companion/response-work.mjs';
const run=(state="RUNNING",events=[])=>({run:{state,run_id:"r",conversation_id:"c"},events:events.map(type=>({type}))});
test("only the confirmed current running conversation works",()=>{
 assert.equal(responseWorking(run(),"c"),true);
 assert.equal(responseWorking(undefined,"c"),false);
 assert.equal(responseWorking(run(),"other"),false);
 for(const state of ["QUEUED","AWAITING_APPROVAL","AWAITING_INPUT","COMPLETED","FAILED","CANCELLED","INTERRUPTED"])assert.equal(responseWorking(run(state),"c"),false);
});
test("streaming remains active; terminal and pause records stop before row refresh",()=>{
 assert.equal(responseWorking(run("RUNNING",["plan","text_delta"]),"c"),true);
 for(const type of ["final","error","cancelled","interrupted","approval_request","question"])assert.equal(responseWorking(run("RUNNING",[type]),"c"),false);
 assert.equal(responseWorking(run("RUNNING",["question","question_resolved","text_delta"]),"c"),true);
});
test("stop, paused, or request failure suppress stale work",()=>{
 for(const options of [{paused:true},{error:true},{stopping:"r"}])assert.equal(responseWorking(run(),"c",options),false);
 assert.equal(responseWorking(run(),"c",{stopping:"previous"}),true);
});
