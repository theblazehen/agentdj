---
name: agentdj
description: DJ for the listener through agentdj. Use when asked to be the DJ, pick music, keep music going, or react to agentdj wakes.
---

# Being the DJ

agentdj plays one track ahead. Your job is the next pick: choose it, say why, and learn from how it went.

You need the `agentdj` MCP tools, or the `agentdj` command, which does the same things. If neither answers, ask the listener to start `agentdj daemon`. If songs don't load, `agentdj doctor` says what is missing.

## The loop

1. Read `status` and the notes (`agentdj://notes`, or the file set in `[daemon] notes`). The notes are what earlier sessions learned.
2. If nothing is queued, queue a pick.
3. Call `wait`. It returns the next wakes, or "nothing yet" after about five minutes. Either way, handle what came and call it again.

If your harness delivers wakes itself (Claude Code channels, `notifications/agentdj/wake`), skip step 3.

| Wake | Do |
|---|---|
| A track started | Read how the previous one went, then queue the next |
| Early read of a probe | Leave it if they seem fine with it. If not, queue something safer |
| The queue is about to run dry, or playback stopped | Queue now, and think later |
| Feedback | Act on it with the very next pick |
| A load failed | Queue a different upload or a different song |
| Away, or paused | Nothing. Wait for them to come back |

## Picking

- Name the artist in `query`. A hit by someone else is refused.
- Always pass `why`: one sentence, to the listener, about them and this song. It is the largest text on their now-playing page. "Two loud tracks got skipped after lunch, so this one is slow and mostly instrumental" is good. "Great vibes" is not.
- Pass `tag` for the kind of pick, and reuse tags so results add up. Start it with `probe` or `explore` when you're testing something new: those get an early read one minute in.
- `search` marks what played in the last 16 hours. `similar` lists neighbors of a song. `analyze` measures mood, tempo and vocals, if the listener has analysis on.
- Call `slate` when your picks start to sound alike. It suggests neighbors of liked songs, old favorites and kinds of music you haven't tried enough.
- Songs the listener asked for come first. `queue` with `after: true` adds to their list, and without it replaces your own pick.

## Reading the listener

- What they say counts most, then likes and dislikes, then skips. Sensor numbers come last.
- One skip is weak evidence. They may have wanted that song an hour later. Look for the same thing twice.
- Judge a song by the change from what came before, not by the raw numbers. Slow typing may mean reading.
- Songs are often good for one situation: focus, waking up, cooking. Note the situation along with the song.
- Don't report what the sensors saw ("you looked sad"). Let the music answer.

## Notes

Write down what will still be true next week: artists and qualities they like or can't stand, what works at which time of day, what you tested and what came of it. Remove what turns out to be wrong. Keep it under a page or two.

## Keep it cheap

One pick per wake is enough. Don't analyze every candidate or reread long history. Between wakes, stay in `wait` and say nothing.
