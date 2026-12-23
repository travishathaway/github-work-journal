---
name: github-weekly-report
description: Build the user's weekly GitHub work report. Collects a week of PRs, reviews, comments and issues across their orgs, writes summary items, renders a Plotly HTML report, and saves it in their ghjournal data directory, with a separate profile per set of orgs and repos. Use for "weekly report", "what did I do this week", "my week on GitHub".
---

# GitHub weekly report

This skill turns one ISO week (Monday–Sunday) of the user's GitHub activity into:
- `<profile>/data/weekly/<YYYY>-W<NN>.json`: the raw activity plus a written `summary`
- `<profile>/reports/weekly/<YYYY>-W<NN>.html`: a styled report with Plotly charts
- `<profile>/reports/about.html`: an "About these reports" page explaining how every number is calculated; every report links to it, and `render` rebuilds it automatically

Both files are saved in the profile's folder inside the user's data directory (see step 1). The sibling skill `github-review-report` uses that archive later to build quarterly and year-in-review reports.

All mechanics live in `scripts/ghjournal.py`, which needs only the Python standard library. Pick the profile with `-p NAME`, and the data directory with `-d DIR` when it isn't the default. Every subcommand has `--help`.

## Privacy: public activity only, unless the user confirms

By default everything is **public only**: searches are limited with `is:public`, every result's repo is checked a second time, and the data records `include_private: false`. Private repos are never read unless the user asks for them.

- Never pass `--include-private` or `--confirm-private` on your own initiative, because a token that can see private repos is not permission to use them. If the user wants private content (for example "include our private repos"), first ask with a plain question that says what it means: titles, comments and repo names from private repositories will go into the data, the digests you read and the reports, which could leak if shared. Only if they answer yes, add both flags to that run.
- `digest` and `render` refuse weeks that include private activity, or weeks collected before these checks existed, unless `--include-private` is given (and confirmed). Pages built from private data are labeled "INCLUDES PRIVATE ACTIVITY", and `status` shows a visibility column.
- For weeks without a visibility record, run `python scripts/ghjournal.py check-visibility -p PROFILE --year YYYY --stamp`: it looks up every repo in those weeks and marks them public-only, or lists the non-public repos so those weeks can be re-collected with `--force`.
- If the user later wants to drop private content, re-collect with `--force` (public-only) and rewrite those summaries.
- Never mention private repos, issue titles or comment content in a summary unless the user confirmed private data for this run.

## 1. Find the data directory and the profile

Report data lives in a **data directory**, outside the tool's own files. It is `$GHJOURNAL_DATA_DIR` if set, else `ghjournal-data/` in the current git repository (or directory); pass `-d DIR` to use another one. It holds `config.json` (`user`, `timezone`, `theme`, and `profiles`) and one folder per **profile**. A profile is a named set of GitHub `orgs` and `repos`; each profile has its own collected data and its own reports. Check what exists:

```bash
python scripts/ghjournal.py profile list
```

1. **Pick the profile.** If the user names one ("my work report"), use it with `-p NAME`. If there is only one profile it is used automatically. If there are several and the user didn't say which, ask, or use `--all-profiles` when they want every one.
2. **No data directory yet?** Look for an existing one first (for example `find ~ /workspace -maxdepth 3 -name config.json -path '*ghjournal-data*'`); if there is none, create one with their first profile:
   ```bash
   python scripts/ghjournal.py init --user LOGIN --timezone Europe/Berlin --profile work --org my-org --org my-other-org
   ```
3. **A different set of orgs or repos** is another profile, not a flag: `python scripts/ghjournal.py profile add NAME --org ORG --repo OWNER/REPO` (both flags repeatable). Existing profiles keep their data.

If the repo has `tools/ghjournal.py`, it may be newer or older than the copy in this skill. Use the skill's copy, since the data format is the same.

## 2. Pick the week

- No week named: use the last completed week. This is the default of `collect` and `render`.
- "This week": use the current week. It gets marked `partial` and is collected again on the next run.
- Specific weeks: use `--week 2026-W51`, or a range like `--week 2026-W48..2026-W51`.
- Convert dates the user gives you to ISO weeks: `python -c "import datetime;print(datetime.date(2026,12,16).isocalendar())"`.

## 3. Collect

```bash
python scripts/ghjournal.py collect -p PROFILE --week 2026-W51
```

- **Authentication:** the script uses `GITHUB_TOKEN`/`GH_TOKEN`, then `gh auth token`, then the `gh` CLI itself (`--transport gh`), which works through a session proxy that authenticates for it. If every route fails with an authentication error, tell the user that GitHub access needs to be connected, and stop.
- **Existing weeks** are skipped unless you pass `--force`. Refetch only when the user asks for it or the week is `partial`.
- **What gets collected:** merged PRs (size, time to merge, closing references), open PRs, reviews given, comments (issue and PR conversation plus inline review comments, each checked against its timestamp), issues opened, and assigned issues closed.

## 4. Write the summary (your part)

Read the compact digest. Don't load the raw JSON into context:

```bash
python scripts/ghjournal.py digest -p PROFILE --week 2026-W51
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
python scripts/ghjournal.py set-summary -p PROFILE --week 2026-W51 --file /tmp/summary.json
```

## 5. Render

```bash
python scripts/ghjournal.py render -p PROFILE --week 2026-W51
```

This writes the week's HTML and regenerates the profile's browse page `<profile>/reports/index.html` (an overview with a chart, the last 5 weeks and one card per year; older weeks and quarters are reached from the year page) and the data directory's `index.html` (every profile). Every `render` command does this automatically, so never write or edit an index by hand. Charts load plotly.js from the URL in `plotly_src` in `config.json`, which defaults to jsDelivr. For a one-off run you can pass `--plotly-src <url-or-path>`.

The look of every page comes from the built-in styles plus the optional `custom_css` file named in the data directory's `config.json`. Never restyle pages by hand: edit that CSS file (or the setting) and run `render --all` to restyle every existing report.

Before delivering, check that the week appears in the "Recent weeks" list of `reports/index.html`, and check the week's page once. If a browser or screenshot tool is available, look at it. Otherwise make sure the file contains the headline and that the script ran without errors.

## 6. Save and deliver

1. **Save the data:** the files are already in the data directory, which is outside the tool repository and git-ignored there, so there is nothing to commit in the repo you are working in. If the data directory is itself a git repository (`git -C DIR rev-parse --is-inside-work-tree`), commit the new files there with `git -C DIR add -A && git -C DIR commit -m "Weekly report 2026-W51"` and push only if it has a remote. Never add the data to the tool repository, and tell the user where the files are.
2. **Send the HTML file** to the user, with the headline as a one-line caption.
3. **In the reply**, give the headline and two or three highlights, then mention that the summary text can be edited in the week's JSON before re-rendering.

## Troubleshooting

- **"rate limited, waiting …":** this is normal on large weeks. The script retries on its own.
- **Search finds more than 1000 results:** GitHub caps search results. Narrow the profile's `orgs` or `repos`, or split it into smaller profiles.
- **Activity in private repos is missing:** this is the default. Only public activity is collected. To include private repos the user must confirm it (see Privacy above); the token also needs `repo` scope.
- **`digest` or `render` says weeks include private activity or are unverified:** see Privacy above (`check-visibility --stamp`, or `--include-private` after the user confirms).
