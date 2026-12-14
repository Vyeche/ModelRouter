// Model Router reminder for OpenCode: after a side-job-shaped tool call (a subagent, writing a doc, reading a web
// page), add a short note to the tool's result suggesting the queue. OpenCode's before-tool hook can't add a note,
// so it comes with the result instead, where the model reads it before its next step. Nothing is blocked.
// Install: copy this file to ~/.config/opencode/plugins/ (OpenCode loads every plugin in that folder).
import { spawnSync } from "node:child_process";

export const ModelRouterNudge = async ({ directory }: { directory?: string }) => {
	return {
		"tool.execute.after": async (
			input: { tool: string; sessionID: string; args?: unknown },
			output: { output?: unknown },
		) => {
			try {
				const r = spawnSync("model-router", ["nudge", "--agent", "opencode"], {
					input: JSON.stringify({
						tool_name: input?.tool,
						tool_input: input?.args ?? {},
						session_id: "opencode-" + (input?.sessionID || process.pid),
						cwd: directory || process.cwd(),
					}),
					encoding: "utf8",
					timeout: 3000,
				});
				const line = String(r.stdout || "").trim();
				if (line && typeof output?.output === "string") output.output += "\n\n" + line;
			} catch {
				// never get in the tool's way
			}
		},
	};
};
