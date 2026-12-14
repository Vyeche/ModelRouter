// Model Router reminder for oh-my-pi (omp): before a side-job-shaped tool call (a subagent, writing a doc, reading a
// web page), add a short note suggesting the queue. The tool always runs; nothing is blocked.
// It also passes on each message the person sends (before_agent_start), for the every-few-messages check-in and
// the message reminders: the note joins the message as a hidden one the model reads first.
// Install: list this file under `extensions:` in ~/.omp/agent/config.yml, or copy it to ~/.omp/agent/extensions/.
import { spawnSync } from "node:child_process";

function run(payload: object): string {
	const r = spawnSync("model-router", ["nudge", "--agent", "omp"], {
		input: JSON.stringify(payload),
		encoding: "utf8",
		timeout: 3000,
	});
	return String(r.stdout || "").trim();
}

function sessionOf(ctx: any): string {
	try {
		return ctx?.sessionManager?.getSessionId?.() || "omp-" + process.pid;
	} catch {
		return "omp-" + process.pid;
	}
}

export default function (pi: any) {
	pi.on("before_agent_start", async (event: any, ctx: any) => {
		try {
			if (ctx?.agent?.kind === "sub") return undefined; // a subagent's task, not the person's message
			if (event?.reason && event.reason !== "prompt") return undefined; // not a message the person sent
			if (typeof event?.prompt !== "string" || !event.prompt.trim()) return undefined;
			const line = run({
				hook_event_name: "UserPromptSubmit",
				prompt: event.prompt,
				session_id: sessionOf(ctx),
				cwd: ctx?.cwd || process.cwd(),
			});
			return line ? { message: { customType: "model-router", content: line, display: false } } : undefined;
		} catch {
			return undefined; // never get in the way of the message
		}
	});
	pi.on("tool_call", async (event: any, ctx: any) => {
		try {
			if (ctx?.agent?.kind === "sub") return undefined; // subagents and the advisor: leave them be
			const line = run({
				tool_name: event?.toolName,
				tool_input: event?.input,
				session_id: sessionOf(ctx),
				cwd: ctx?.cwd || process.cwd(),
			});
			return line ? { additionalContext: line } : undefined;
		} catch {
			return undefined; // a tool_call handler that throws would block the tool: never do that
		}
	});
}
