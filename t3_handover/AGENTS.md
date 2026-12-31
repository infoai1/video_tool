# English captions for Maulana Wahiduddin Khan's talks

The owner is Junaid. They are not a coder. Use everyday words and short, full sentences.

## The goal
Take the transcripts of video.spiritualmessage.org, translate them, and make caption files that Junaid can upload to
the matching YouTube videos. A person checks every caption before it goes to YouTube.

## What Junaid decided (31 December 2026)
- Only Maulana Wahiduddin Khan's own videos: those whose title has a date before April 2021.
- Every caption is checked by a person, on a page of the site with its own login.
- The work is handed over to ChatGPT (you), here in T3.

English was assumed for the first talks. Junaid has seen that and has not objected, but has not confirmed it either.

## Where things stand
- The checking page is live: https://video.spiritualmessage.org/captions . The checker plays each caption, corrects the
  words or the timing, ticks it, and approves the talk. The approved file downloads as .srt for YouTube. Junaid has the
  login. Never ask for it or write it here.
- Two talks were translated by Claude and are on that page, not checked by anyone yet:
  - srz_i7rXuDc, Creation Plan of God, April 30, 2016
  - t2vt4rkgd_8, Bury Your Complaints This Ramazan, April 26, 2020
- Not certain in those two, the checker has to listen:
  - t2vt4rkgd_8 at 0:58: the name of the person quoted could not be made out, so the caption only says "a saying".
  - srz_i7rXuDc at 17:00 to 17:30: "Azamgarh" and "Shah Naseer" are readings of an unclear transcript.
  - t2vt4rkgd_8 from 11:28: the names of the people who sent comments.
- Nobody has tested with a real person whether Play works on the page. YouTube blocks playback from the server.

## What is in this folder
- `videos.csv`: 1,808 videos with a title date before April 2021. `state` is "complete" (transcript reaches the end of
  the video) or "incomplete" (it stops early). The lengths come from the server and were not checked against YouTube.
  Another 133 videos have no date in the title and are not listed.
- `transcripts/YOUTUBE_ID.txt`: the transcripts of the "complete" ones. Each line: start second, end second, words.
- `examples/`: the two finished translations, in the format to follow.
- `drafts/`: your translations. `out/`: caption files made from them.
- `make_srt.py`: builds the caption file and checks times, length and reading speed. It cannot check the meaning.
- `site-code/`: the checking page's program, to read only. Changing it here changes nothing on the site.

## How to do one talk
1. Read the whole transcript first. It was made by a machine: words are misheard, sentences break in the middle, and
   some Urdu talks are written in Hindi letters. A few talks are really in English: tidy those, do not translate them.
2. Write `drafts/YOUTUBE_ID.en.txt` like the examples. Translate the meaning in plain, faithful English. Keep each
   passage at its own time. Leave nothing out and add nothing.
3. Quran and hadith: give the meaning. Do not invent a reference, a name or a word you could not make out. Use a
   neutral wording and list the time for the checker.
4. Run `python3 make_srt.py YOUTUBE_ID` and fix what it reports.
5. Tell Junaid what is ready and which times the checker should listen to closely.

## Getting files onto the checking page
This account cannot reach the site, its database or its keys, on purpose. When files in `out/` are ready, Junaid asks
Claude Code, which has server access, to load them. Loading never replaces a talk that is already on the page.

## Rules
- Translate with the ChatGPT plan Junaid already pays for. No paid service and no key without a clear yes.
- Do not start on many talks at once. Junaid was advised to let the checker finish one talk first, so that the
  corrections improve the next ones. Ask which talks come next.
- Never say something was checked, heard or tested if it was not.
- Ask before deleting any file. Never write passwords or keys here.
- Keep the "Where things stand" part up to date.
