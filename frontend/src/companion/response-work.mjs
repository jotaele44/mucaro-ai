// This state describes a confirmed server run, never a visual timer or queued request.
// A streamed terminal record can precede the refreshed run row; stop immediately.
const CLOSED = new Set(["final","error","interrupted","cancelled","approval_request","question"]);
export function responseWorking(runEntry, conversationId, {paused=false,error=false,stopping=null}={}) {
 const run=runEntry?.run;
 if(!conversationId||run?.conversation_id!==conversationId||run.state!=="RUNNING"||paused||error||run.run_id===stopping)return false;
 const events=runEntry.events||[];
 // A resumed run can have old approval/question events. Only a newer live event
 // after the last hold can re-establish running, as confirmed by the RUNNING row.
 const terminal=events.some(event=>["final","error","interrupted","cancelled"].includes(event.type));
 if(terminal)return false;
 const last=events.at(-1);
 return !CLOSED.has(last?.type);
}
