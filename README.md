# GitHub work journal

A private archive of my GitHub work. It holds weekly activity data, written summaries, and HTML reports with Plotly charts, and it's the source for quarterly and year-in-review reports.

## Layout
```
journal.json                 who and what to track (user, orgs, repos, timezone)
data/weekly/2026-W51.json    collected activity for one ISO week, plus its summary
data/quarterly/2026-Q4.json  quarterly summary
data/yearly/2026.json        year-in-review summary
reports/…                    rendered HTML, same layout
reports/index.html           browse page: every year, quarter and week with headlines
index.html                   redirects to reports/index.html
tools/ghjournal.py           collector and renderer (Python standard library only)
```

## Setup
1. Edit `journal.json`: set `user` to your GitHub login and `orgs` to every org you work in.
2. Push this folder as a **private** GitHub repository.
3. Optional: to include private repos, add a personal access token as the Actions secret `REPORT_TOKEN`.
4. In the **Actions** tab, run *Collect weekly activity* once by hand to check that it works. You can enter a range such as `2026-W01..2026-W13` to backfill.

From then on, every Monday morning last week's data and its HTML page are committed automatically.

## With Claude
These skills read and write this repository:
- **`github-weekly-report`**: "make my weekly report" collects the week if needed, writes the headline, highlights and impact notes, renders the page, and commits it.
- **`github-review-report`**: "make my 2026 report" backfills missing weeks and writes weekly, quarterly and year summaries. It then renders the year in review, with a week-by-week breakdown, each quarter's report, and links to every week.

## By hand
```bash
python tools/ghjournal.py collect                      # last completed week
python tools/ghjournal.py collect --year 2026          # backfill a year (skips weeks you already have)
python tools/ghjournal.py status --year 2026           # what's collected, summarized and rendered
python tools/ghjournal.py digest --week 2026-W51       # compact text to write a summary from
python tools/ghjournal.py set-summary --week 2026-W51 --file summary.json
python tools/ghjournal.py render --all 2026            # every week, quarter and the year
python tools/test_ghjournal.py                         # offline test with a synthetic year
```

## What counts
- **PRs merged:** size, time to merge, and the issues each one closes
- **Open PRs:** your open PRs that had activity during the week
- **Reviews given:** on other people's PRs
- **Comments:** issue and PR conversations, plus inline review comments
- **Issues:** issues opened, and assigned issues closed

Only activity in the configured orgs and repos is counted, and only what the token can see. Every review and comment is checked against its timestamp, so each one counts in the week it was actually written.

Weeks are ISO weeks (Monday to Sunday) in your timezone, and each belongs to the quarter and year that contain its Thursday.
