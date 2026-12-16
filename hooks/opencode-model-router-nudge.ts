// Model Router reminder for OpenCode, in two places:
//  - before the work: when the person sends a message, the check-in (every few messages) asks whether part of the
//    request should go to the queue, and a request for a draft is pointed at the queue too. It is added to the
//    message the model is about to read, so the agent can ask before it starts.
//  - after a side-job-shaped tool call (a subagent, writing a doc, reading a web page), a short note comes with the
//    tool's result suggesting the queue. OpenCode's before-tool hook can't add a note, so it comes with the result.
// Nothing is blocked, and a failure here never gets in the way.
// Install: copy this file to ~/.config/opencode/plugins/ (OpenCode loads every plugin in that folder).
// OpenCode 2 calls plugins through `setup` (ctx.tool.hook, ctx.session.hook); older versions call `server`'s hooks.
import { spawnSync } from "node:child_process";

function ask(args: Record<string, unknown>): string {
	try {
		const r = spawnSync("model-router", ["nudge", "--agent", "opencode"], {
			input: JSON.stringify(args),
			encoding: "utf8",
			timeout: 3000,
		});
		return String(r.stdout || "").trim();
	} catch {
		return ""; // never get in the way
	}
}

function reminder(tool: unknown, args: unknown, session: string, cwd: string): string {
	return ask({ tool_name: tool, tool_input: args ?? {}, session_id: "opencode-" + session, cwd });
}

function checkIn(text: string, session: string, cwd: string): string {
	return ask({
		hook_event_name: "UserPromptSubmit",
		prompt: text,
		session_id: "opencode-" + session,
		cwd,
	});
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

type PromptEvent = {
	sessionID?: string;
	prompt?: { text?: string };
};

export default {
	id: "model-router-nudge",
	server: ModelRouterNudge,
	async setup(ctx: {
		location: { directory: string };
		tool: { hook: (name: "execute.after", handler: (event: ToolAfterEvent) => Promise<void>) => Promise<unknown> };
		session?: {
			hook: (name: "prompt", handler: (event: PromptEvent) => Promise<void>) => Promise<unknown>;
		};
	}) {
		await ctx.tool.hook("execute.after", async (event) => {
			if (event?.status !== "completed" || !event.result) return;
			const line = reminder(event.tool, event.input, event.sessionID || String(process.pid), ctx.location.directory);
			if (!line) return;
			// The model sees the result's content when there is any (the output string only when there isn't)
			if (Array.isArray(event.result.content)) event.result.content = [...event.result.content, { type: "text", text: line }];
			else if (typeof event.result.output === "string") event.result.output += "\n\n" + line;
		});
		// Before the model reads the person's message: the check-in, or a pointer at the queue for a draft request.
		if (!ctx.session?.hook) return;
		await ctx.session.hook("prompt", async (event) => {
			const text = event?.prompt?.text;
			if (typeof text !== "string" || !text.trim()) return;
			const line = checkIn(text, event.sessionID || String(process.pid), ctx.location.directory);
			if (line) event.prompt!.text = text + "\n\n" + line;
		});
	},
};
