// Model Router reminder for oh-my-pi (omp): before a side-job-shaped tool call (a subagent, writing a doc, reading a
// web page), add a short note suggesting the queue. The tool always runs; nothing is blocked.
// Install: list this file under `extensions:` in ~/.omp/agent/config.yml, or copy it to ~/.omp/agent/extensions/.
import { spawnSync } from "node:child_process";

export default function (pi: any) {
	pi.on("tool_call", async (event: any, ctx: any) => {
		try {
			if (ctx?.agent?.kind === "sub") return undefined; // subagents and the advisor: leave them be
			let session = "omp-" + process.pid;
			try {
				session = ctx?.sessionManager?.getSessionId?.() || session;
			} catch {}
			const r = spawnSync("model-router", ["nudge", "--agent", "omp"], {
				input: JSON.stringify({
					tool_name: event?.toolName,
					tool_input: event?.input,
					session_id: session,
					cwd: ctx?.cwd || process.cwd(),
				}),
				encoding: "utf8",
				timeout: 3000,
			});
			const line = String(r.stdout || "").trim();
			return line ? { additionalContext: line } : undefined;
		} catch {
			return undefined; // a tool_call handler that throws would block the tool: never do that
		}
	});
}
