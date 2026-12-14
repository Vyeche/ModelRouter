## Model Router first (save tokens)

Before you spend your own tokens on a self-contained side job, hand it to the `model-router` MCP tools: `advise`
for the right local model, `submit` the job, keep working, then pick it up with `result`.

- Use it for first drafts (docs, READMEs, PR and issue texts, release notes), summaries, rewrites, classifying or
  extracting text, checking images, and bulk text work. Hand off the draft **before** you write the text yourself:
  the reminder hook only fires once you are already writing it.
- Keep in your own hands: quick things (a few tool calls), work that needs your tools, a browser or live judgment,
  code review, and anything with secrets or private data, unless it stays on local models.
- Local models first. Set `cloud_ok` only when the prompt and files may leave this machine and the user has said so.
- Keep each job within the size the queue shows; chain long work with `continue_from`.
- Check every answer before you use it, fix what's wrong, and `rate` it 1-10. If the queue is busy, down or its
  answer is poor, do the job yourself and say so briefly.
