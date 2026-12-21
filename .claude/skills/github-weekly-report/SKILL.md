---
name: github-weekly-report
description: Build the user's weekly GitHub work report. Collects a week of PRs, reviews, comments and issues across their orgs, writes summary items, renders a Plotly HTML report, and saves it to their work-journal repo. Use for "weekly report", "what did I do this week", "my week on GitHub".
---

# GitHub weekly report

This skill turns one ISO week (Monday–Sunday) of the user's GitHub activity into:
- `data/weekly/<YYYY>-W<NN>.json`: the raw activity plus a written `summary`
- `reports/weekly/<YYYY>-W<NN>.html`: a styled report with Plotly charts

Both files are saved in the user's **work-journal repository**. The sibling skill `github-review-report` uses that archive later to build quarterly and year-in-review reports.

All mechanics live in `scripts/ghjournal.py`, which needs only the Python standard library. Run it with `-j <journal dir>`. Every subcommand has `--help`.

## 1. Find the journal repository

The journal is a git repository with `journal.json` at its root. It holds `user`, `orgs` (a list), `repos`, and `timezone`.

1. Look for it in the working directories first, for example with `find ~ /home -maxdepth 4 -name journal.json -not -path '*/node_modules/*'`.
2. If it isn't there, ask the user which repository it is (`owner/name`). Then clone it: use the session's add-repository tool if one exists, otherwise `gh repo clone owner/name`.
3. If the user has no journal yet, create one:
   ```bash
   python scripts/ghjournal.py -j ./github-work-journal init --user LOGIN --org ORG1 --org ORG2 --timezone Europe/Berlin
   ```
   Then offer to push it as a **private** repository.

If the repo has `tools/ghjournal.py`, it may be newer or older than the copy in this skill. Use the skill's copy, since the data format is the same.

To include more orgs, edit `orgs` in `journal.json`. You can also override them for a single run with repeated `--org` flags.

## 2. Pick the week

- No week named: use the last completed week. This is the default of `collect` and `render`.
- "This week": use the current week. It gets marked `partial` and is collected again on the next run.
- Specific weeks: use `--week 2026-W51`, or a range like `--week 2026-W48..2026-W51`.
- Convert dates the user gives you to ISO weeks: `python -c "import datetime;print(datetime.date(2026,12,16).isocalendar())"`.

## 3. Collect

```bash
python scripts/ghjournal.py -j JOURNAL collect --week 2026-W51
```

- **Authentication:** the script uses `GITHUB_TOKEN`/`GH_TOKEN`, then `gh auth token`, then the `gh` CLI itself (`--transport gh`), which works through a session proxy that authenticates for it. If every route fails with an authentication error, tell the user that GitHub access needs to be connected, and stop.
- **Existing weeks** are skipped unless you pass `--force`. Refetch only when the user asks for it or the week is `partial`.
- **What gets collected:** merged PRs (size, time to merge, closing references), open PRs, reviews given, comments (issue and PR conversation plus inline review comments, each checked against its timestamp), issues opened, and assigned issues closed.

## 4. Write the summary (your part)

Read the compact digest. Don't load the raw JSON into context:

```bash
python scripts/ghjournal.py -j JOURNAL digest --week 2026-W51
```

Write a JSON summary to a temporary file:

```json
{
  "headline": "One sentence, under 20 words: the most important outcome of the week.",
  "highlights": ["2–4 bullets, outcome first, each traceable to items in the digest"],
  "impact": {"<merged PR url from the digest>": "Why it matters, in one sentence"},
  "engagement": "1–2 sentences on reviews, discussions and support for others, with counts",
  "themes": ["2–4 short tags, e.g. reliability, onboarding"],
  "next_week": ["optional: what is likely next, based only on in-progress PRs"]
}
```

`headline` and `highlights` are required. Everything else is optional.

Rules for writing the summary:
- **Ground everything in the digest.** Never invent numbers, customers, incidents, or outcomes. If a PR's purpose is unclear, describe what it changed rather than guessing at impact.
- **Lead with outcomes over activity.** Write "Payment retries now back off, stopping retry storms during outages" rather than "Worked on retries".
- **Count the engagement work.** Reviews, answering questions, and unblocking people are valuable to the organization. Mention who benefited by role or repo, and count threads started by others.
- **Each `impact` key must be a merged PR URL** from this week. `set-summary` rejects anything else.
- **Don't @-mention anyone, or invent names** that aren't in the data.
- **Use plain, confident language** the user could send to their manager as-is, without superlatives.
- **For a week with no activity,** write a short honest headline, such as "Quiet week: no recorded GitHub activity (holiday or off-GitHub work)".

Attach it, and fix any validation errors it reports:

```bash
python scripts/ghjournal.py -j JOURNAL set-summary --week 2026-W51 --file /tmp/summary.json
```

## 5. Render

```bash
python scripts/ghjournal.py -j JOURNAL render --week 2026-W51
```

This writes the week's HTML and regenerates the browse page `reports/index.html`, which lists every year, quarter and week with its headline and totals (the root `index.html` only redirects to it). Every `render` command does this automatically, so never write or edit the index by hand. Charts load plotly.js from the URL in `plotly_src` in `journal.json`, which defaults to jsDelivr. For a one-off run you can pass `--plotly-src <url-or-path>`.

Before delivering, check that the new week appears in `reports/index.html`, and check the week's page once. If a browser or screenshot tool is available, look at it. Otherwise make sure the file contains the headline and that the script ran without errors.

## 6. Save and deliver

1. **Save to the journal:** `git add data reports index.html && git commit -m "Weekly report 2026-W51"`, then push to the journal's default branch. Saving to the journal is the purpose of this skill, so do it as part of the run. Don't push anywhere else.
2. **Send the HTML file** to the user, with the headline as a one-line caption.
3. **In the reply**, give the headline and two or three highlights, then mention that the summary text can be edited in the week's JSON before re-rendering.

## Troubleshooting

- **"rate limited, waiting …":** this is normal on large weeks. The script retries on its own.
- **Search finds more than 1000 results:** GitHub caps search results. Narrow `orgs` or `repos`.
- **Activity in private repos is missing:** the token can't see those repos. A personal access token with `repo` scope fixes this.
