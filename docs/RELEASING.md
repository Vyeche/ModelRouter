# Releasing and announcing ModelRouter

How a release is made and how people hear about it. Nothing here is posted or published without the maintainer's
yes, given for each item.

## 1. When to release

- **Patch (0.1.x):** fixes only. No announcement beyond the release notes.
- **Minor (0.x.0):** something new a user would notice (a feature, a new page, a new setting).
- **Major:** a change that breaks existing setups.

Release when a set of changes has run on a real queue for at least a day with no new failures.

## 2. Release steps

1. The work is merged on Gitea, each change through its own pull request with checks passing.
2. Still on Gitea, add the version's section to `CHANGELOG.md`: New, Fixed, and "What is still early" with the
   real numbers.
3. In the same change, update the docs: README and any picture that no longer matches the page.
4. Copy all of it to GitHub through a sync pull request (see `AGENTS.md`, "The public copy on GitHub"). Its body
   lists the changes it carries; the release notes come from it. Update the wiki.
5. The maintainer tags the release on GitHub, on the commit that sync brought, and publishes the notes. Nothing is
   tagged before the changelog and docs for that version are on GitHub.

## 3. What gets made for each kind of release

| | Patch | Minor | Major |
|---|---|---|---|
| Release notes and changelog | yes | yes | yes |
| README and wiki | if affected | yes | yes |
| New README GIF | only if the page looks different | if the page looks different | yes |
| Short posts (X, Bluesky, Mastodon) | no | yes | yes |
| LinkedIn post | no | yes | yes |
| Blog post | no | if there is a story to tell | yes |
| Video | only if the current one would mislead | see below | yes |

## 4. When a video is needed

Make a new video when **any** of these is true, whatever the kind of release:

- the current video shows a page or a flow that has since changed, so it would mislead a new user;
- the release's main feature is something you have to watch to understand (a flow across several screens), and a
  GIF of a few seconds can't show it;
- it is a major release.

Otherwise a GIF is enough. A video replaces the old one: update the link in the README and the launch post in the
same change. Keep it under a minute, on demo data only, never on a real queue.

## 5. How the announcement goes out

In this order, so every post has something finished to link to:

1. **GitHub release** with its notes.
2. **Docs:** README, wiki, GIF or video in place.
3. **Blog post**, if there is one. It tells the story and gives the numbers.
4. **Short posts.** One idea each, under the platform's limit (280 characters on X, 300 on Bluesky, 500 on
   Mastodon), with the link. Draft two or three with different openings and let the maintainer pick.
5. **LinkedIn post.** About 150 to 200 words: what the project is, what changed, one honest number, the link.

## 6. How the messages are written

- Plain, short English. Say what a user can now do, not which function changed.
- The first sentence says what ModelRouter is, for someone who has never heard of it.
- Numbers must be true and sized honestly: say how many jobs or marks stand behind a claim, and call early results
  early.
- Say what is off by default and what is not yet proven.
- No names of people, private machines or private projects. No promises about dates.
- Every post links to the repo or the blog post, never to a private address.

## 7. Approval

- Drafts go to the maintainer in one file: each post under its own heading, with its character count.
- The maintainer approves, changes or drops **each post separately**. An approval for one post is not an approval
  for another, or for a later edit of the same post.
- An AI agent never posts on its own: it drafts, the maintainer posts or says yes to that exact text.
