// Model Router reminder for OpenCode: after a side-job-shaped tool call (a subagent, writing a doc, reading a web
// page), add a short note to the tool's result suggesting the queue. OpenCode's before-tool hook can't add a note,
// so it comes with the result instead, where the model reads it before its next step. Nothing is blocked.
// Install: copy this file to ~/.config/opencode/plugins/ (OpenCode loads every plugin in that folder).
// OpenCode 2 calls plugins through `setup` (ctx.tool.hook); older versions call the `server` entry's hooks.
import { spawnSync } from "node:child_process";

function reminder(tool: unknown, args: unknown, session: string, cwd: string): string {
	try {
		const r = spawnSync("model-router", ["nudge", "--agent", "opencode"], {
			input: JSON.stringify({ tool_name: tool, tool_input: args ?? {}, session_id: "opencode-" + session, cwd }),
			encoding: "utf8",
			timeout: 3000,
		});
		return String(r.stdout || "").trim();
	} catch {
		return ""; // never get in the tool's way
	}
}

// Older OpenCode: the tool's arguments reach the before-tool hook (output.args), not the after-tool one, so they are
// kept by call id until the result comes back. A call that never comes back (blocked) is dropped when the map fills.
export const ModelRouterNudge = async ({ directory }: { directory?: string }) => {
	const pending = new Map<string, unknown>();
	return {
		"tool.execute.before": async (input: { callID?: string }, output: { args?: unknown }) => {
			if (!input?.callID) return;
			if (pending.size > 200) pending.clear();
			pending.set(input.callID, output?.args);
		},
		"tool.execute.after": async (
			input: { tool: string; sessionID: string; callID?: string; args?: unknown },
			output: { output?: unknown },
		) => {
			const args = input?.args ?? (input?.callID ? pending.get(input.callID) : undefined) ?? {};
			if (input?.callID) pending.delete(input.callID);
			const line = reminder(input?.tool, args, input?.sessionID || String(process.pid), directory || process.cwd());
			if (line && typeof output?.output === "string") output.output += "\n\n" + line;
		},
	};
};

type ToolAfterEvent = {
	tool: string;
	input?: Record<string, unknown>;
	sessionID?: string;
	status?: string;
	result?: { output?: unknown; content?: unknown };
};

export default {
	id: "model-router-nudge",
	server: ModelRouterNudge,
	async setup(ctx: {
		location: { directory: string };
		tool: { hook: (name: "execute.after", handler: (event: ToolAfterEvent) => Promise<void>) => Promise<unknown> };
	}) {
		await ctx.tool.hook("execute.after", async (event) => {
			if (event?.status !== "completed" || !event.result) return;
			const line = reminder(event.tool, event.input, event.sessionID || String(process.pid), ctx.location.directory);
			if (!line) return;
			// The model sees the result's content when there is any (the output string only when there isn't)
			if (Array.isArray(event.result.content)) event.result.content = [...event.result.content, { type: "text", text: line }];
			else if (typeof event.result.output === "string") event.result.output += "\n\n" + line;
		});
	},
};
