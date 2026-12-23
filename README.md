# ghjournal

A small tool (Python standard library only) that turns your GitHub activity into weekly, quarterly and year-in-review HTML reports with Plotly charts, with written summaries.

- **Profiles:** a profile is a named set of GitHub orgs and repos. Each profile is collected separately and gets its own data and its own reports, so you can keep, say, your `work` activity apart from your side projects.
- **Data stays out of the tool:** nothing you collect is stored in this repository. Report data lives in a *data directory* that is git-ignored here, so the repository can be shared or distributed as a generic tool.

## Quick start: with Claude
Most people use ghjournal through its two Claude skills, which do the collecting, writing and rendering for you. Ask for a year in review and you get a weekly report for every week, a review for each quarter, the year page and a browse index.

1. **Prerequisites:** Python 3.9+ and a GitHub login (`gh auth login`, or set `GITHUB_TOKEN`). Only public activity is collected unless you explicitly opt in to private repositories (see "Public data only" below).
2. **Install the skills:** they are in `.claude/skills/`, so they work as soon as you open Claude Code in this repository. To use them elsewhere, copy the two folders (`github-weekly-report`, `github-review-report`) into that project's `.claude/skills/`, or into `~/.claude/skills/` for every project.
3. **Ask for what you want:**
   - "Make my 2026 report" or "year in review": backfills missing weeks, writes the summaries, and renders everything.
   - "Q3 summary" or "quarterly review": the same for one quarter.
   - "Weekly report" or "what did I do this week": one week.
   - Name the profile when you have several: "my work 2026 report".
4. **First time only:** Claude asks for your GitHub login, timezone, and which orgs and repos to count, then creates the data directory and a profile for you.
5. **Open the result:** the reports are in the data directory (see below). Start at `ghjournal-data/index.html`, which lists your profiles and links to each profile's reports.

A full year takes a while to backfill (GitHub search is rate limited), and Claude tells you up front how many weeks are missing. The summaries are written by Claude from your collected activity; every one is stored as JSON in the data directory, so you can edit it and re-render.

## Quick start: command line
You can also run the tool yourself, with no Claude involved (this skips the written summaries, which the skills write):
```bash
# 1. create the data directory with your first profile
python tools/ghjournal.py init --user YOUR-LOGIN --timezone Europe/Berlin \
    --profile work --org my-org --org my-other-org

# 2. collect last week and build its report
python tools/ghjournal.py collect
python tools/ghjournal.py render

# 3. open the result
#    ghjournal-data/index.html
```
`collect` uses `GITHUB_TOKEN` or `GH_TOKEN` if set, otherwise your `gh` login.

## The data directory
By default the data directory is `ghjournal-data/` at the root of the git repository you run the tool from (or in the current directory outside a repository), and this repository's `.gitignore` excludes it. Put it elsewhere with either:

```bash
export GHJOURNAL_DATA_DIR=~/work-journal       # for every command
python tools/ghjournal.py render -d ~/work-journal   # for one command (--data-dir)
```
The flag wins over the environment variable. The tool never writes report data anywhere else.

```
ghjournal-data/
  config.json                         user, timezone and the profiles
  index.html                          lists every profile
  work/                               one folder per profile
    data/weekly/2026-W51.json         collected activity (+ the written summary)
    data/quarterly/2026-Q4.json       quarterly summary
    data/yearly/2026.json             year-in-review summary
    reports/index.html                overview: a chart, the last 5 weeks and one card per year
    reports/about.html                "How this is calculated" page linked from every report
    reports/weekly/2026-W51.html
    reports/quarterly/2026-Q4.html
    reports/yearly/2026.html
  side-projects/                      another profile, with its own data and reports
```
Back this directory up or keep it in its own (private) git repository. It is the only copy of your collected data and summaries.

### config.json
```json
{
  "user": "your-login",
  "timezone": "Europe/Berlin",
  "plotly_src": "https://cdn.jsdelivr.net/npm/plotly.js-dist-min@4.3.1/plotly.min.js",
  "profiles": {
    "work": { "orgs": ["my-org", "my-other-org"], "repos": [] },
    "side-projects": { "orgs": [], "repos": ["me/project-a", "me/project-b"], "title": "Side projects" }
  }
}
```
- `orgs` and `repos` (`owner/name`) define what a profile counts. A profile with neither counts all your public activity.
- A profile may override `user`, `timezone`, `plotly_src` and `custom_css` from the top level, and may set a display `title`.

## Profiles
```bash
python tools/ghjournal.py profile add side-projects --repo me/project-a --repo me/project-b --title "Side projects"
python tools/ghjournal.py profile list
python tools/ghjournal.py profile remove side-projects     # removes it from config.json, keeps its folder
```
Commands that read or write data take `--profile NAME` (`-p`, repeatable) or `--all-profiles`. With exactly one profile it is chosen automatically. With several you must choose, or set `GHJOURNAL_PROFILE`. `digest` and `set-summary` work on one profile at a time.

To change what a profile counts, edit its entry in `config.json`. Weeks that are already collected keep the scope they were collected with; refetch them with `collect --force`.

## Everyday use
```bash
python tools/ghjournal.py collect -p work                      # last completed week
python tools/ghjournal.py collect -p work --year 2026          # backfill a year (skips weeks you already have)
python tools/ghjournal.py collect --all-profiles                # every profile, last completed week
python tools/ghjournal.py status -p work --year 2026           # what's collected, summarized and rendered
python tools/ghjournal.py digest -p work --week 2026-W51       # compact text to write a summary from
python tools/ghjournal.py set-summary -p work --week 2026-W51 --file summary.json
python tools/ghjournal.py render -p work --all 2026            # every week, quarter and the year
python tools/ghjournal.py render --all-profiles                 # refresh every profile's pages and indexes
python tools/test_ghjournal.py                                  # offline test with a synthetic year
```
`render` always rebuilds the profile's `reports/index.html` and `reports/about.html`, and the data directory's `index.html` and `about.html`.

Every page links to the About page ("? How this is calculated" in the top bar, and again in the footer). It explains the week and timezone rules, what each tile and chart counts, the profile's scope and public-only setting, and what the numbers do not measure. The text lives in `ABOUT_METRICS`, `ABOUT_CHARTS` and `ABOUT_LIMITS` in `tools/ghjournal.py`, so when you change how something is collected or counted, update it there too.

## Custom styling
Reports use a built-in look with light and dark modes. To restyle them, point `custom_css` in `config.json` (or in a single profile) at a CSS file. A relative path is resolved against the data directory, for example `"custom_css": "themes/mine.css"`. The file is inlined after the built-in styles in every page, so a single report file keeps its styling when sent on its own, and it can override the colour variables (`--page`, `--surface`, `--ink`, `--accent`, `--s1` to `--s4`, and so on), fonts and spacing. Because the file lives in the data directory, personal or branded styling stays out of this repository. After changing it, run `render --all-profiles --all 2026` to restyle existing pages.

## Public data only

By default ghjournal collects **public activity only**: every search is limited with `is:public`, each result's repository is checked again, and each week records `include_private: false`. Reports say "public activity only" in the footer.

To include private repositories you must opt in on purpose, for example `collect --include-private`. It asks you to type `yes` (or pass `--confirm-private` in a script), because titles, comments and repository names from private repos then end up in your data and reports. `digest` and `render` refuse weeks that include private activity unless you pass `--include-private` again, pages built from them are labeled "INCLUDES PRIVATE ACTIVITY", and `status` has a visibility column. The Claude skills never turn this on without asking you first.

Archives collected before these checks existed show as `unverified`. Run `check-visibility --year YYYY --stamp` to look up every repo they touch and mark the public-only weeks; it lists any that include non-public repos so you can re-collect them with `--force`.

## What counts
- **PRs merged:** size, time to merge, and the issues each one closes
- **Open PRs:** your open PRs that had activity during the week
- **Reviews given:** on other people's PRs
- **Comments:** issue and PR conversations, plus inline review comments
- **Issues:** issues opened, and assigned issues closed

Only activity in the profile's orgs and repos is counted, and only what the token can see. Every review and comment is checked against its timestamp, so each one counts in the week it was actually written.

Weeks are ISO weeks (Monday to Sunday) in your timezone, and each belongs to the quarter and year that contain its Thursday.

## License
MIT. See [LICENSE](LICENSE).
