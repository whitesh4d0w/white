# 3-day review (owner, 2026-12-30: "kazde tri dny kontrolovat, jak videa funguji, a pripadne upravovat")

Goal: YPP (1,000 subs + 10M Shorts views / 90 days; 20M for new applicants from Feb 1, 2027).
The current ceiling is the ~1k test batch: only ~45-56 % of viewers do not swipe in the first seconds.
YouTube pushes a Short further at roughly 70 %+.

## Steps
1. Data (read-only, free):
   - `venv/bin/python3 reach_check.py --last 12`: live views, engaged % (did not swipe), clip reuse, music.
   - Retention curves of the videos since the last review (Analytics `audienceWatchRatio` by
     `elapsedVideoTimeRatio`): start (engaged), middle (50 %), end (last 15 %).
   - Compare with the previous review in `ops/review_log.md` (gitignored, it names videos). Analytics lags 2-3
     days, so judge videos that are 3+ days old.
2. Health: empty slots (qa_log / morning summary), Gemini budget (`gemini_client.py`), TikTok/Buffer result in
   cron.log, daily agent log (`ops/agent/state/agent-*.log`), auto-fixes branch (review and merge), free moments,
   fresh B-roll per category (police is the scarce one), new footage from the owner.
3. Change ONE thing that the data points to (an A/B-able change, with the old behaviour behind a flag), test it
   offline or with one dry run inside the budget, commit, grep the staged diff for secrets/doxx, push.
   Never two changes to the first 2 seconds at once: Dec 21 hook + cold open together cost 10 pts of engaged %.
4. Write the result + the next hypothesis to `ops/review_log.md`. Tell the owner in 3-5 Czech lines (no
   diacritics) only what changed and why; Discord only for real problems.

## Known results
- Spoken like/subscribe outro: median 47 % kept through the end; without it 85 % (Dec 21-30). Keep it off.
- Moments cold open + "How did we get there?": engaged 28-50 % vs 51-64 % before. Off (COLD_OPEN).
- Classic "WATCH THIS <thing>" hooks: 43-47 %. Banned in the prompt.
- Best Shorts so far: concrete warning / GTA 5 vs 6 hooks (titles + numbers only in the local review log).
