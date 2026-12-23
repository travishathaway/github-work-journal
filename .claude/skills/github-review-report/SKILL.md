---
name: github-review-report
description: Build quarterly and year-in-review reports of the user's GitHub work from their ghjournal data directory (one profile at a time), backfilling missing weeks. Produces week-by-week, quarterly and year-end Plotly HTML reports. Use for "2026 report", "year in review", "Q3 summary", "quarterly review".
---

# GitHub quarterly and year-in-review reports

This skill builds on the weekly archive from `github-weekly-report`, which lives in a profile's folder inside the user's **data directory**. For a request like "make my 2026 report", it produces all of the following:

- every week of the year, collected and summarized: `<profile>/reports/weekly/2026-Wnn.html`
- a review for each quarter: `<profile>/reports/quarterly/2026-Q1.html` … `2026-Q4.html`
- the year in review: `<profile>/reports/yearly/2026.html`, which has a week-by-week chart, a weekly breakdown table, a quarter-by-quarter section, and an activity calendar
- `<profile>/reports/about.html`, an "About these reports" page explaining how every number is calculated, linked from every page and rebuilt by `render` (never write it by hand)
- `<profile>/reports/index.html`, the overview page with a chart, the last 5 weeks and a summary card for each year, each linking to its year in review (quarters and weeks are reached from the year page), and the data directory's `index.html` that lists every profile

For "Q3 report" or "last quarter", do only the steps for that quarter.

The mechanics are in `scripts/ghjournal.py` (standard library only; pick the profile with `-p NAME` and the data directory with `-d DIR` when it isn't the default).

## Calendar rules

These matter when explaining the results:
- Weeks are ISO weeks, Monday to Sunday, in the configured timezone.
- A week belongs to the quarter and the year that contain its **Thursday**. So `2026` covers Mon 29 Dec 2025 to Sun 3 Jan 2027, which is 53 weeks.
- Weeks that haven't started yet are skipped, and a week still in progress is marked `partial`.

## Privacy: public activity only, unless the user confirms

Collection is **public only** by default (`is:public` searches plus a per-repo visibility check, recorded as `include_private: false`). Follow the Privacy section of `github-weekly-report` exactly: never pass `--include-private` or `--confirm-private` unless the user has explicitly said yes to including private repositories for this run, after you told them that private titles, comments and repo names will end up in the data, the digests and the reports. `digest` and `render` refuse private or unverified weeks without that flag; for older archives run `check-visibility -p PROFILE --year YYYY --stamp` first. `status` shows a visibility column, and pages built from private data are labeled "INCLUDES PRIVATE ACTIVITY".

## 1. Find the data directory and profile

Follow step 1 of `github-weekly-report`: the data directory (`$GHJOURNAL_DATA_DIR`, else `ghjournal-data/` in the current git repository, or `-d DIR`) holds one folder per profile, and a profile is a named set of orgs and repos. Run `python scripts/ghjournal.py profile list`, pick the profile the user means (`-p NAME`; it is automatic when there is only one, and `--all-profiles` covers every one), or offer to create one with `init` or `profile add`. Everything below is per profile.

## 2. Check coverage

```bash
python scripts/ghjournal.py status -p PROFILE --year 2026
```

This prints, for every week, whether its data, summary, and HTML exist, followed by the quarter and year files.

## 3. Backfill missing weeks

```bash
python scripts/ghjournal.py collect -p PROFILE --week 2026-W01..2026-W13
```

- Weeks that are already collected are skipped, so it's safe to rerun.
- A busy week takes about 20–60 API calls. Search is limited to about 30 requests per minute, so a full year can take 30–60 minutes.
- Run it **one quarter at a time**, as a foreground command with a 10-minute timeout. If a batch times out, run the same command again: finished weeks were already saved.
- Tell the user up front how many weeks are missing and roughly how long the backfill will take.
- If authentication fails, stop and say GitHub access needs connecting.

## 4. Summarize the weeks that lack a summary

Read digests in small batches to keep context small:

```bash
python scripts/ghjournal.py digest -p PROFILE --week 2026-W01..2026-W04
```

For each week, write the weekly summary JSON and attach it with `set-summary --week`. The schema and writing rules are the same as in the weekly skill:
- `headline` and `highlights` are required.
- `impact` is optional and must be keyed by merged PR URLs.
- `engagement`, `themes`, and `next_week` are optional.

Ground everything in the digest, lead with outcomes, count reviews and discussions as real contributions, don't @-mention anyone, and never invent numbers. A week with no activity gets a one-line honest headline and the highlight "No recorded GitHub activity".

Keep existing summaries unless the user asks for them to be rewritten.

## 5. Write the quarterly summaries

For each quarter that has data:

```bash
python scripts/ghjournal.py digest -p PROFILE --quarter 2026-Q1
```

The digest has quarter totals, top repos, each week's headline and highlights, every merged PR (largest first), and the busiest discussions. Write:

```json
{
  "headline": "The quarter in one sentence",
  "narrative": "2–3 short paragraphs separated by a blank line: what the focus was, what changed because of it, how the work shifted over the quarter",
  "accomplishments": [{"title": "Short outcome", "detail": "One or two sentences", "links": ["PR or issue URLs from the digest"]}],
  "themes": ["3–5 tags"],
  "engagement": "Reviews, discussions and support for others: counts plus who benefited",
  "growth": ["Optional: new areas, bigger scope, leadership signals visible in the data"]
}
```

`headline`, `narrative`, and `accomplishments` (3–6 items) are required.

- **Accomplishments** should group related PRs into initiatives, such as "Payment reliability: 7 PRs across payments and infra", rather than listing single PRs.
- **Show change over time.** The rendered page shows deltas against the previous quarter, so the narrative can refer to the trend.

Attach it with `set-summary --quarter 2026-Q1 --file …`.

## 6. Write the year summary

```bash
python scripts/ghjournal.py digest -p PROFILE --year 2026
```

Use the same schema as the quarter, plus `"quarters": {"Q1": "one line", "Q2": "…", "Q3": "…", "Q4": "…"}`.
- **The narrative** should tell the story of the year: where it started, the main arcs, and where it ended.
- **Accomplishments** should be the 4–8 most significant across the whole year.
- **Engagement** should total the year's reviews and comments, and name which repos or teams the user supported most.

Attach it with `set-summary --year 2026 --file …`.

## 7. Render everything

```bash
python scripts/ghjournal.py render -p PROFILE --all 2026
```

This renders every collected week, each quarter, the year, and the browse pages (`<profile>/reports/index.html` and the data directory's `index.html`), with all links between them. The index is regenerated by every `render` command, so never write it by hand. The look of every page comes from the built-in styles plus the optional `custom_css` file named in the data directory's `config.json`. Never restyle pages by hand: edit that CSS file (or the setting) and run `render --all` to restyle every existing report. Look at the year page and `reports/index.html` once (screenshot them if a browser is available) before delivering.

## 8. Save and deliver

1. **Save the data:** it is already in the data directory, outside the tool repository (git-ignored there), so there is nothing to commit in the repo you are working in. If the data directory is itself a git repository, commit there (`git -C DIR add -A && git -C DIR commit -m "2026 year in review"`) and push only if it has a remote. Never add the data to the tool repository.
2. **Send the year HTML first,** then the four quarterly HTML files. Weekly pages are linked from them inside the profile's reports folder, so only send those if the user asks.
3. **In the reply,** give the year headline, the three biggest accomplishments, and any weeks that couldn't be collected.

## Notes

- **Re-running is cheap.** Collection skips finished weeks, and `render --all` rebuilds the pages from stored data in seconds.
- **The comparison tiles** ("vs previous") on a quarter page need the previous quarter's weeks to be collected. Q1 compares against Q4 of the year before.
- **The reports are for the user's own use** in reviews and promotion cases. Keep the tone factual so they can be shared without editing.
