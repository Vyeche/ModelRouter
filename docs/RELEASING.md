# Releasing and announcing ModelRouter

How a release is made and how people hear about it. Nothing here is posted or published without the maintainer's
yes, given for each item.

## 1. When to release

The version uses `RELEASE.FEATURE.BUG`; a separate integer is the build number. `version.py` is the source of truth.
The dashboard and its sign-in page show all four, centered in the footer, as `Build: RELEASE.FEATURE.BUG.BUILD`.
`tools/version_bump.py` applies the rules below and the Gitea tests check refuses a pull request whose build number
didn't go up, so the number can't sit still while `main` moves.

- **Release:** increment for a breaking change; reset Feature and Bug to 0.
- **Feature:** increment for a backward-compatible feature; reset Bug to 0.
- **Bug:** increment for a backward-compatible fix.
- The Release number stays at 0 until the project is ready for its first stable major release.
- **Build:** increment for each change merged to `main` and deployed. Do not change it for restarting or
  redeploying the same code, and do not reset it when the three-part version changes.

Before opening the pull request, run `python3 tools/version_bump.py` with what the change is (`--feature`, `--bug`,
`--release`, or nothing for a plain change) and commit `version.py` in the same pull request.

For example, `0.2.0+build.2` means Release 0, Feature 2, Bug 0, Build 2. Run `model-router --version` to print the
version and build. `model-router status --json`, the MCP `serverInfo.version`, and the front door and hub `/health`
responses expose them for debugging.

Release when a set of changes has run on a real queue for at least a day with no new failures.

## 2. Release steps

1. The work is merged on Gitea, each change through its own pull request with checks passing.
2. `version.py` already names the number: every change's pull request raised the build, and a feature or a bug its
   own number (`tools/version_bump.py`). Add the version's section to `CHANGELOG.md`: New, Fixed, and "What is still
   early" with the real numbers.
3. In the same change, update the README, this guide, the wiki's Releasing page, and any picture that no longer
   matches the page.
4. Copy all of it to GitHub through a sync pull request (see `AGENTS.md`, "The public copy on GitHub"). Its body
   lists the changes it carries; the release notes come from it. Update the wiki.
5. The maintainer tags the release on GitHub, on the commit that sync brought, and publishes the notes. Nothing is
   tagged before the changelog and docs for that version are on GitHub.
   The tag goes on the newest commit of GitHub's `main`, so the release and `main` show the same build.
6. After that, `main` on GitHub stays as it is until the next release. Small changes, such as a line in the README,
   wait on Gitea and go out with the next version.

## 3. What gets made for each kind of release

| | Patch | Minor | Major |
|---|---|---|---|
| Release notes and changelog | yes | yes | yes |
| README and wiki | if affected | yes | yes |
| New README GIF | only if the page looks different | if the page looks different | yes |
| Short posts (X, Bluesky, Mastodon) | no | yes | yes |
| LinkedIn post | no | yes | yes |
| Blog post | no | if there is a story to tell | yes |
| Instagram (Reel or carousel) | no | if there is a video or GIF | yes |
| TikTok | no | if there is a video | yes |
| YouTube Short | no | if there is a video | yes |
| Video (and its full YouTube upload) | only if the current one would mislead | see below | yes |

## 4. When a video is needed

Make a new video when **any** of these is true, whatever the kind of release:

- the current video shows a page or a flow that has since changed, so it would mislead a new user;
- the release's main feature is something you have to watch to understand (a flow across several screens), and a
  GIF of a few seconds can't show it;
- it is a major release.

Otherwise a GIF is enough. A video replaces the old one: update the link in the README and the launch post in the
same change. Keep it under a minute, on demo data only, never on a real queue. Run the demo dashboard with
`--look-only`, so it starts nothing on the PC.

## 5. How the announcement goes out

In this order, so every post has something finished to link to:

1. **GitHub release** with its notes.
2. **Docs:** README, wiki, GIF or video in place.
3. **Blog post**, if there is one. It tells the story and gives the numbers.
4. **Short posts.** One idea each, under the platform's limit (280 characters on X, 300 on Bluesky, 500 on
   Mastodon), with the link. Draft two or three with different openings and let the maintainer pick.
5. **LinkedIn post.** About 150 to 200 words: what the project is, what changed, one honest number, the link.
6. **The video places**, when there is a video: YouTube first (the others can point at it), then Instagram and
   TikTok.

### 5b. Where each post goes

What is posted in each place, how its description is written and which tags it carries, so a release's posts are
quick to draft and look alike. The limits were noted in December 2026 and change: check them before posting.

- **LinkedIn** (minor and major). Limit: 3,000 characters.
  - About 150 to 200 words: what ModelRouter is, what changed, one honest number, then the links.
  - The first line is the hook: what a user can now do. Links to GitHub, the video and the blog go at the end.
  - Tags (3 to 5): #OpenSource #LocalAI #LLM #DeveloperTools #SelfHosted
- **Instagram** (minor and major, when there is a video or GIF). Limit: 2,200 characters, 30 tags.
  - A Reel cut from the release video (upright 9:16, under 60 seconds), or a carousel of 3 to 5 zoomed
    screenshots.
  - Caption: one or two short sentences, then "link in bio" (captions don't link), then the tags.
  - Tags (8 to 15): #OpenSource #LocalAI #LLM #AI #Python #SelfHosted #HomeLab #DevTools #Coding
    #MachineLearning #AIAgents #MCP
- **Blog** (as section 3 says).
  - The story and the numbers, screenshots, the video embedded.
  - Meta description: 120 to 155 characters, with the focus keyphrase.
  - Tags or categories: ModelRouter, Local AI, Open Source, Release notes. The SEO and readability checks are both
    green before it goes out.
- **TikTok** (minor and major, when there is a video). Limit: 4,000 characters.
  - The same upright cut as Instagram, under 60 seconds, with the captions burned in (most people watch muted).
    Cute, upbeat sound, in the style of the release video.
  - Description: one sentence, under 150 characters before the tags; link in bio.
  - Tags (3 to 6): #OpenSource #LocalAI #AI #Coding #HomeLab #TechTok
- **YouTube** (when section 4 says a video is needed; a Short from the upright cut for any minor release with a
  video). Limits: 100-character title, 5,000-character description, 500-character tags field.
  - Title under 70 characters, saying what the viewer will see.
  - Description: the first two lines say what ModelRouter is and what changed (they show before "more"). Then
    chapters (00:00 ...), the links (GitHub, blog), and "made with the assistance of AI".
  - Tags field: ModelRouter, local AI, LLM router, open source, self-hosted AI, MCP, Python, home lab. Plus three
    tags in the description: #OpenSource #LocalAI #LLM

The same rules hold everywhere:

- the first sentence says what ModelRouter is;
- numbers stay honest;
- no names of people or private machines;
- links go only to public pages;
- "made with the assistance of AI" goes in each description;
- section 7 holds: each post is drafted for the maintainer, approved one by one, and never posted by an agent on
  its own.

## 6. How the messages are written

- Plain, short English. Say what a user can now do, not which function changed.
- The first sentence says what ModelRouter is, for someone who has never heard of it.
- Numbers must be true and sized honestly: say how many jobs or marks stand behind a claim, and call early results
  early.
- Say what is off by default and what is not yet proven.
- No names of people, private machines or private projects. No promises about dates.
- Every post links to the repo or the blog post, never to a private address.

## 7. Approval

- Drafts go to the maintainer in one file: each post under its own heading, one heading per place, with its
  character count and its tag count.
- The maintainer approves, changes or drops **each post separately**. An approval for one post is not an approval
  for another, or for a later edit of the same post.
- An AI agent never posts on its own: it drafts, the maintainer posts or says yes to that exact text.
