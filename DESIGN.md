---
name: ModelRouter
description: "The batch dashboard (dashboard.py): a dark page in the COSMIC style. Tokens are CSS variables in dashboard.py's :root; sizes are CSS px and rem."
colors:
  bg: "#1b1b1b"
  panel: "#242424"
  panel_2: "#2b2b2b"
  line: "#383838"
  line_2: "#464646"
  text: "#e8e8e8"
  muted: "#a9a9a9"
  faint: "#9a9a9a"
  accent: "#e67e00"
  accent_soft: "rgba(230,126,0,.14)"
  accent_text: "#ffa53d"
  on_accent: "#1b1b1b"
  ok: "#6cc788"
  bad: "#f07a6e"
  bad_text: "#f58a7f"
  wait: "#9fb4d6"
  relay: "#c49be8"
  switch: "#e8c76a"
typography:
  sans:
    fontFamily: "Fira Sans, Open Sans, system-ui, sans-serif"
  mono:
    fontFamily: "Fira Mono, ui-monospace, monospace"
    fontSize: ".8rem"
rounded:
  radius: "10px"
---

# Design System: ModelRouter

## Overview

One page, the batch dashboard. It is a working view for someone who has handed jobs over and wants to see where they
are, so it stays calm: dark panels, one warm accent, and colour only where it means something.

## Colors

- **Accent `#e67e00`** (text on dark: `#ffa53d`): the one brand colour. Links, the current view, the focus ring, and
  the README banner, social preview and posts.
- **States:** `ok` green for done, `bad` red for failed or refused, `wait` blue-grey for waiting. Each has a `-soft`
  background at about 13% for chips and rows.
- **Where a job ran:** a bold **Local** in `ok` green (it stayed on this PC or your network) or **Cloud** in the
  accent's text colour (it left this PC), before the model's name in each job row.
- **Status lights** (Activity tabs): green ready, accent working (pulsing), a red diamond for not answering, an empty ring for off. Always with
  the state as a word: in the tab's name for screen readers and in the line under the tabs.
  The Servers page uses the same lights at 17 px with a soft glow (`--ok-glow`, `--accent-glow`, `--bad-glow`), the
  state as a word at the right of each card, and the card's edge in the same colour. Glow is for these lights only.
- **Servers page charts:** readings are accent lines on a fixed scale of 0 to 100%, with a dot for now; jobs per hour
  are bars in `wait`, failed ones `bad` on top; what wasn't recorded stays empty.
- **Callers on the Activity chart:** `relay` lavender and `switch` yellow, so a model switch never looks like
  an ordinary job.
- Text runs `text` > `muted` > `faint`. Never put body text in `faint`. `faint` is set so small labels still reach 4.5:1 on `panel_2`
  (hovered and open rows). Red pill text uses `bad_text` for the same reason.

## Type

Fira Sans for text, Fira Mono for ids, model names, commands and numbers. Both fall back to system fonts; the page
loads no web fonts.

## Rules

- New colours go into `:root` as variables first, then here.
- **Motion** is small, plays once and only when something happened (a new job slides in, the Finished count hops, a
  light that changed sends out a ring, bars glide to a new number). None of it plays with reduced motion on.
- **Sounds** are soft, off by default and at most one for each refresh. Nothing is said by sound alone.
- Controls side by side in one row share one height.
- Keep the page readable without colour: every state also has a word.
- Prompts and answers can be private: screenshots and GIFs for docs or posts use demo data, never the live queue.
  Start the demo copy with `dashboard.py --look-only`: a second queue folder still shares the one real PC, and
  without it a waiting demo job can start real work there.
