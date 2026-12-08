export function register(on) {
  on("prompt.submit", async ($, event, next) => {
    if (event.origin?.kind !== "composer") return next(event);
    const payload = {
      hook_event_name: "UserPromptSubmit",
      session_id: await $.session.id(),
      prompt: event.text
    };
    const result = await $.process.run(["agent-cache", "hook", "claude"], {
      stdin: JSON.stringify(payload)
    });
    if (result.exitCode !== 0) return {drop: result.stderr || "agent-cache failed"};
    const {status, context} = JSON.parse(result.stdout);
    if (!context) return next(event);
    $.ui.log(status);
    return next({...event, context: [...(event.context ?? []), context]});
  });
}
