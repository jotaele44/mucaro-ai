// Only public run lifecycle records drive this indicator.
export function resolveActivity(view) {
  if (view.cancelled || view.final || view.interrupted || view.error || !["RUNNING","QUEUED","AWAITING_APPROVAL","AWAITING_INPUT"].includes(view.state)) return null;
  if (view.state === "AWAITING_APPROVAL") return ["🔒","Awaiting authorization",false];
  if (view.state === "AWAITING_INPUT") return ["💬","Awaiting your answer",false];
  if (view.state === "QUEUED") return ["⏳","Queued",false];
  const running = [...view.calls.values()].filter(c => c.status === "RUNNING");
  const registry = {"web.search":["🔍","Researching",true],"web.fetch":["📚","Retrieving sources",true],"repo.clone":["📂","Acquiring repository",true]};
  if (running.length === 1 && Object.hasOwn(registry,running[0].tool_name)) return registry[running[0].tool_name];
  if (running.length) return ["🛠️","Using tools",true];
  if (view.lastActivity === "text_delta") return ["📝","Composing",true];
  return ["🦉","Working",true];
}
