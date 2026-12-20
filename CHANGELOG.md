# Changelog

## 0.7.0 (2026-12-20): a copy of the dashboard that only shows

### Added
- **`dashboard.py --look-only`, for pictures of a demo queue.** A second queue folder still shares the one real PC.
  Since 0.4.6 the dashboard wakes its queue, so a demo copy with a waiting demo job took a real Lemonade turn. A
  look-only copy starts nothing (no queue process, no job, no turn) and its buttons change nothing. The guard is in
  the queue itself (`MODEL_ROUTER_LOOK_ONLY=1`), so a process the page started cannot slip past it.

### Docs
- **The release plan says where each post goes.** `docs/RELEASING.md` gains rows for Instagram, TikTok and YouTube
  and a section 5b: what is posted in each place, how its description is written, and its tags.
- **README lists for new users are up to date.** All seven chat tools, the missing commands and `submit` options,
  six test files that were not listed, one answer on where the cloud order comes from (`config.json`), and plain
  words on using your own Ollama and on a cloud-only setup (#214).

