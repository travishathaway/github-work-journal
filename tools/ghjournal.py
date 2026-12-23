#!/usr/bin/env python3
"""
ghjournal.py - a GitHub work journal: collect weekly activity for named
profiles (sets of orgs and repos), keep the data in a data directory outside
the tool, attach written summaries, and render Plotly HTML reports for weeks,
quarters and years. Every profile gets its own data and its own reports.

Standard library only (Python 3.9+). Charts use plotly.js loaded in the page.

Data directory (default: ./ghjournal-data in the current git repository, or in
the current directory outside one; override with --data-dir or
$GHJOURNAL_DATA_DIR). The tool never stores report data anywhere else:
    config.json                           user, timezone and the profiles
    index.html                            lists every profile
    <profile>/data/weekly/2026-W51.json   collected activity (+ "summary" once written)
    <profile>/data/quarterly/2026-Q4.json quarterly summary
    <profile>/data/yearly/2026.json       year-in-review summary
    <profile>/reports/...                 rendered HTML (same layout as data/)
    <profile>/reports/index.html          browse page linking every report of the profile

Subcommands (run with --help on each for options):
    init          create the data directory and config.json
    profile       add, list or remove profiles (a profile is a set of orgs/repos)
    collect       fetch activity for a week, a range of weeks, or a whole year
    status        show which weeks are collected / summarized / rendered
    digest        compact text of a week, quarter or year for writing summaries
    set-summary   validate and attach a summary JSON to a week, quarter or year
    render        build HTML for a week, quarter, year (or everything in a year)

Commands that read or write a profile take --profile NAME (repeatable) or
--all-profiles. With exactly one profile it is chosen automatically.

Weeks are ISO weeks (Monday-Sunday) in the configured timezone. A week belongs
to the quarter and year that contain its Thursday (the ISO rule), so 2026 has
53 weeks: 2026-W01 starts on Mon 29 Dec 2025 and 2026-W53 ends on Sun 3 Jan 2027.
"""

from __future__ import annotations

import argparse
import datetime as dt
import html
import json
import os
import re
import shutil
import statistics
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from pathlib import Path

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None

SCHEMA = 2
API = "https://api.github.com"
PROJECT_URL = "https://github.com/travishathaway/github-work-journal"
GITHUB_ICON = ('<svg viewBox="0 0 16 16" width="16" height="16" aria-hidden="true" fill="currentColor"><path d="M8 0C3.58 0 0 '
               '3.58 0 8c0 3.54 2.29 6.53 5.47 7.59.4.07.55-.17.55-.38 0-.19-.01-.82-.01-1.49-2.01.37-2.53-.49-2.69-.94'
               '-.09-.23-.48-.94-.82-1.13-.28-.15-.68-.52-.01-.53.63-.01 1.08.58 1.23.82.72 1.21 1.87.87 2.33.66.07-.52'
               '.28-.87.51-1.07-1.78-.2-3.64-.89-3.64-3.95 0-.87.31-1.59.82-2.15-.08-.2-.36-1.02.08-2.12 0 0 .67-.21 '
               '2.2.82.64-.18 1.32-.27 2-.27.68 0 1.36.09 2 .27 1.53-1.04 2.2-.82 2.2-.82.44 1.1.16 1.92.08 2.12.51.56'
               '.82 1.27.82 2.15 0 3.07-1.87 3.75-3.65 3.95.29.25.54.73.54 1.48 0 1.07-.01 1.93-.01 2.2 0 .21.15.46.55'
               '.38A8.01 8.01 0 0 0 16 8c0-4.42-3.58-8-8-8z"/></svg>')
DEFAULT_PLOTLY = "https://cdn.jsdelivr.net/npm/plotly.js-dist-min@4.3.1/plotly.min.js"
CLOSING_RE = re.compile(
    r"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\s+((?:[\w.-]+/[\w.-]+)?#\d+)",
    re.IGNORECASE,
)
BODY_LIMIT = 1500       # characters of PR / issue description kept
COMMENT_LIMIT = 400     # characters kept per comment excerpt
EXCERPTS_PER_THREAD = 3


def log(msg: str) -> None:
    print(msg, file=sys.stderr)


# =========================================================================== #
# Config and paths
# =========================================================================== #
DEFAULT_DATA_DIRNAME = "ghjournal-data"
PROFILE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
GLOBAL_KEYS = ("user", "timezone", "plotly_src", "custom_css")


def default_data_dir() -> Path:
    """$GHJOURNAL_DATA_DIR, else ./ghjournal-data in the current git repository (or directory)."""
    env = os.environ.get("GHJOURNAL_DATA_DIR")
    if env:
        return Path(env).expanduser()
    try:
        top = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True,
                             check=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        top = ""
    return Path(top or os.getcwd()) / DEFAULT_DATA_DIRNAME


class Journal:
    """One profile: a set of orgs/repos with its own data/ and reports/ folders."""

    def __init__(self, root: Path, config: dict | None = None, name: str = "", profile_count: int = 1):
        self.root = Path(root).resolve()
        self.config = dict(config or {})
        self.name = name or self.root.name
        self.profile_count = profile_count

    # --- config (global settings merged with the profile's own) ---
    @property
    def title(self) -> str:
        return self.config.get("title") or self.name

    @property
    def user(self) -> str:
        return self.config.get("user", "")

    @property
    def orgs(self) -> list[str]:
        return list(self.config.get("orgs", []))

    @property
    def repos(self) -> list[str]:
        return list(self.config.get("repos", []))

    @property
    def tz(self):
        name = self.config.get("timezone", "UTC")
        return ZoneInfo(name) if ZoneInfo else dt.timezone.utc

    @property
    def custom_css(self) -> str:
        """Contents of the optional `custom_css` file (relative paths resolve against the data directory)."""
        return load_custom_css(self.root.parent, self.config)

    @property
    def plotly_src(self) -> str:
        return self.config.get("plotly_src", DEFAULT_PLOTLY)

    # --- paths ---
    def week_data(self, week: str) -> Path:
        return self.root / "data" / "weekly" / f"{week}.json"

    def quarter_data(self, q: str) -> Path:
        return self.root / "data" / "quarterly" / f"{q}.json"

    def year_data(self, y: int) -> Path:
        return self.root / "data" / "yearly" / f"{y}.json"

    def week_report(self, week: str) -> Path:
        return self.root / "reports" / "weekly" / f"{week}.html"

    def quarter_report(self, q: str) -> Path:
        return self.root / "reports" / "quarterly" / f"{q}.html"

    def year_report(self, y: int) -> Path:
        return self.root / "reports" / "yearly" / f"{y}.html"

    @property
    def index_page(self) -> Path:
        """The browse page every report of this profile links back to."""
        return self.root / "reports" / "index.html"

    @property
    def root_index(self) -> Path:
        """The data directory's page listing every profile."""
        return self.root.parent / "index.html"

    @property
    def about_page(self) -> Path:
        """The "how this report is calculated" page every report of this profile links to."""
        return self.root / "reports" / "about.html"

    def load_week(self, week: str) -> dict | None:
        p = self.week_data(week)
        return json.loads(p.read_text()) if p.exists() else None

    def save_json(self, path: Path, data: dict) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False, default=str) + "\n")
        tmp.replace(path)


class Store:
    """The data directory: config.json plus one folder per profile."""

    def __init__(self, root: Path):
        self.root = Path(root).expanduser().resolve()
        self.config_path = self.root / "config.json"
        self.config = json.loads(self.config_path.read_text()) if self.config_path.exists() else {}

    @property
    def profiles(self) -> dict:
        return self.config.setdefault("profiles", {})

    def require(self) -> "Store":
        if not self.config_path.exists():
            raise SystemExit(f"no ghjournal data directory at {self.root}\n"
                             f"create one with: ghjournal init --user LOGIN  (or point to it with --data-dir / "
                             f"$GHJOURNAL_DATA_DIR)")
        return self

    def journal(self, name: str) -> Journal:
        if name not in self.profiles:
            known = ", ".join(self.profiles) or "none yet"
            raise SystemExit(f"unknown profile {name!r} (known: {known})")
        cfg = {k: v for k, v in self.config.items() if k != "profiles"}
        cfg.update(self.profiles[name])
        return Journal(self.root / name, cfg, name, len(self.profiles))

    def save(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        self.config_path.write_text(json.dumps(self.config, indent=2, ensure_ascii=False) + "\n")


# =========================================================================== #
# Calendar helpers (ISO weeks, quarters)
# =========================================================================== #
WEEK_RE = re.compile(r"^(\d{4})-W(\d{2})$")
QUARTER_RE = re.compile(r"^(\d{4})-Q([1-4])$")


def week_id(d: dt.date) -> str:
    y, w, _ = d.isocalendar()
    return f"{y}-W{w:02d}"


def week_bounds(week: str) -> tuple[dt.date, dt.date]:
    m = WEEK_RE.match(week)
    if not m:
        raise SystemExit(f"bad week id {week!r}; expected e.g. 2026-W51")
    monday = dt.date.fromisocalendar(int(m[1]), int(m[2]), 1)
    return monday, monday + dt.timedelta(days=6)


def weeks_in_year(year: int) -> list[str]:
    last = dt.date(year, 12, 28).isocalendar()[1]  # Dec 28 is always in the last ISO week
    return [f"{year}-W{w:02d}" for w in range(1, last + 1)]


def quarter_of_week(week: str) -> str:
    thursday = week_bounds(week)[0] + dt.timedelta(days=3)
    return f"{thursday.year}-Q{(thursday.month - 1) // 3 + 1}"


def weeks_in_quarter(q: str) -> list[str]:
    m = QUARTER_RE.match(q)
    if not m:
        raise SystemExit(f"bad quarter id {q!r}; expected e.g. 2026-Q4")
    return [w for w in weeks_in_year(int(m[1])) if quarter_of_week(w) == q]


def prev_quarter(q: str) -> str:
    y, n = int(q[:4]), int(q[-1])
    return f"{y - 1}-Q4" if n == 1 else f"{y}-Q{n - 1}"


def shift_week(week: str, delta: int) -> str:
    return week_id(week_bounds(week)[0] + dt.timedelta(weeks=delta))


def parse_week_range(spec: str) -> list[str]:
    """'2026-W03' or '2026-W03..2026-W10'."""
    if ".." not in spec:
        week_bounds(spec)
        return [spec]
    a, b = spec.split("..", 1)
    start, end = week_bounds(a)[0], week_bounds(b)[0]
    out, d = [], start
    while d <= end:
        out.append(week_id(d))
        d += dt.timedelta(weeks=1)
    return out


def fmt_range(since: dt.date, until: dt.date) -> str:
    if since.year != until.year:
        return f"{since:%a %d %b %Y} – {until:%a %d %b %Y}"
    return f"{since:%a %d %b} – {until:%a %d %b %Y}"


def parse_ts(value: str) -> dt.datetime:
    return dt.datetime.fromisoformat(value.replace("Z", "+00:00"))


# =========================================================================== #
# GitHub transport
# =========================================================================== #
class GitHub:
    """REST client. Uses a token over HTTPS when one is available, otherwise the
    `gh` CLI (which may be authenticated by a proxy), otherwise anonymous."""

    def __init__(self, token: str | None = None, transport: str = "auto"):
        self.token = token
        if transport == "auto":
            transport = "https" if token or not shutil.which("gh") else "gh"
        self.transport = transport
        self.calls = 0

    def get(self, path: str, params: dict | None = None):
        url_path = path
        if params:
            url_path += ("&" if "?" in path else "?") + urllib.parse.urlencode(params)
        self.calls += 1
        if self.transport == "gh":
            return self._get_gh(url_path)
        return self._get_https(url_path)

    def _get_gh(self, url_path: str):
        for attempt in range(5):
            proc = subprocess.run(
                ["gh", "api", "-H", "Accept: application/vnd.github+json", url_path],
                capture_output=True, text=True,
            )
            if proc.returncode == 0:
                return json.loads(proc.stdout or "null")
            err = (proc.stderr or proc.stdout)[:400]
            if re.search(r"rate limit|HTTP 429|secondary", err, re.I) and attempt < 4:
                wait = 30 * (attempt + 1)
                log(f"  rate limited, waiting {wait}s ...")
                time.sleep(wait)
                continue
            if "HTTP 404" in err or "HTTP 410" in err:
                return None
            raise SystemExit(f"gh api failed for {url_path}\n{err}")
        raise SystemExit(f"gave up after repeated rate limiting on {url_path}")

    def _get_https(self, url_path: str):
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "ghjournal",
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        req = urllib.request.Request(API + url_path, headers=headers)
        for attempt in range(5):
            try:
                with urllib.request.urlopen(req, timeout=30) as resp:
                    return json.load(resp)
            except urllib.error.HTTPError as err:
                limited = err.code in (403, 429) and (
                    err.headers.get("Retry-After")
                    or err.headers.get("X-RateLimit-Remaining") == "0"
                )
                if limited and attempt < 4:
                    wait = _wait_seconds(err.headers)
                    log(f"  rate limited, waiting {wait}s ...")
                    time.sleep(wait)
                    continue
                if err.code in (404, 410):
                    return None
                body = err.read().decode(errors="replace")[:300]
                raise SystemExit(f"GitHub API error {err.code} for {url_path}\n{body}")
        raise SystemExit(f"gave up after repeated rate limiting on {url_path}")

    def search_issues(self, query: str) -> list[dict]:
        items, page = [], 1
        while True:
            data = self.get("/search/issues", {"q": query, "per_page": 100, "page": page})
            batch = (data or {}).get("items", [])
            items.extend(batch)
            total = (data or {}).get("total_count", 0)
            if len(batch) < 100 or len(items) >= min(total, 1000):
                if total > 1000:
                    log(f"  warning: {total} results for {query!r}; only 1000 retrievable")
                return items
            page += 1
            time.sleep(2)  # search API allows ~30 requests/minute

    def paged(self, path: str, params: dict | None = None) -> list:
        out, page = [], 1
        while True:
            batch = self.get(path, {**(params or {}), "per_page": 100, "page": page}) or []
            out.extend(batch)
            if len(batch) < 100:
                return out
            page += 1


def _wait_seconds(headers) -> int:
    if headers.get("Retry-After"):
        return min(int(headers["Retry-After"]), 300)
    reset = headers.get("X-RateLimit-Reset")
    if reset:
        return max(1, min(int(reset) - int(time.time()) + 1, 900))
    return 30


def find_token() -> str | None:
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if token:
        return token
    if shutil.which("gh"):
        try:
            out = subprocess.run(["gh", "auth", "token"], capture_output=True, text=True, timeout=10)
            if out.returncode == 0 and out.stdout.strip():
                return out.stdout.strip()
        except subprocess.TimeoutExpired:
            pass
    return None


# =========================================================================== #
# Collection
# =========================================================================== #
def repo_of(item: dict) -> str:
    return "/".join(item["repository_url"].rstrip("/").split("/")[-2:])


def in_scope(repo: str, orgs: list[str], repos: list[str]) -> bool:
    if not orgs and not repos:
        return True
    r = repo.lower()
    return r in {x.lower() for x in repos} or r.split("/")[0] in {o.lower() for o in orgs}


def clip(text: str | None, limit: int) -> str:
    text = re.sub(r"<!--.*?-->", "", text or "", flags=re.DOTALL).strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def repo_is_public(gh: GitHub, repo: str, cache: dict[str, bool]) -> bool:
    """True only when GitHub says the repo is public. Anything unclear (404, no access) counts as not public."""
    if repo not in cache:
        info = gh.get(f"/repos/{repo}")
        cache[repo] = bool(info) and not info.get("private") and info.get("visibility", "public") == "public"
    return cache[repo]


def collect_week(gh: GitHub, user: str, week: str, orgs: list[str], repos: list[str],
                 tz, now: dt.datetime | None = None, include_private: bool = False) -> dict:
    since, until = week_bounds(week)
    start = dt.datetime.combine(since, dt.time.min, tzinfo=tz)
    end = dt.datetime.combine(until, dt.time(23, 59, 59), tzinfo=tz)
    now = now or dt.datetime.now(tz)
    rng = f"{start.isoformat(timespec='seconds')}..{end.isoformat(timespec='seconds')}"
    in_window = lambda ts: bool(ts) and start <= parse_ts(ts) <= end  # noqa: E731

    scopes = [f" org:{o}" for o in orgs] + [f" repo:{r}" for r in repos] or [""]
    # Public data only unless the caller explicitly opted in. Two independent guards: the `is:public`
    # search qualifier, and a per-repo visibility check on every result.
    visible: dict[str, bool] = {}
    skipped_private = 0

    def search(base: str) -> list[dict]:
        nonlocal skipped_private
        seen, out = set(), []
        for scope in scopes:
            q = base + scope + ("" if include_private else " is:public")
            log(f"  search: {q}")
            for item in gh.search_issues(q):
                if item["html_url"] in seen or not in_scope(repo_of(item), orgs, repos):
                    continue
                if not include_private and not repo_is_public(gh, repo_of(item), visible):
                    skipped_private += 1
                    continue
                seen.add(item["html_url"])
                out.append(item)
        return out

    def ref(item: dict) -> dict:
        return {"repo": repo_of(item), "number": item["number"], "title": item["title"],
                "url": item["html_url"]}

    events: list[dict] = []

    def event(kind: str, ts: str, repo: str) -> None:
        events.append({"type": kind, "ts": ts, "repo": repo})

    # --- merged PRs ---
    merged = []
    for item in search(f"is:pr author:{user} merged:{rng}"):
        r = ref(item)
        pr = gh.get(f"/repos/{r['repo']}/pulls/{r['number']}") or {}
        body = pr.get("body") or ""
        closes = sorted({c if "/" in c else f"{r['repo']}{c}" for c in CLOSING_RE.findall(body)})
        created, merged_at = pr.get("created_at"), pr.get("merged_at")
        hours = None
        if created and merged_at:
            hours = round((parse_ts(merged_at) - parse_ts(created)).total_seconds() / 3600, 1)
        merged.append({**r, "additions": pr.get("additions", 0), "deletions": pr.get("deletions", 0),
                       "files": pr.get("changed_files", 0), "closes": closes,
                       "merged_at": merged_at, "hours_to_merge": hours,
                       "labels": [lb["name"] for lb in item.get("labels", [])],
                       "body": clip(body, BODY_LIMIT)})
        if merged_at:
            event("pr_merged", merged_at, r["repo"])

    # --- open PRs with activity ---
    in_progress = []
    for item in search(f"is:pr is:open author:{user} updated:{rng}"):
        in_progress.append({**ref(item), "draft": item.get("draft", False),
                            "created_at": item.get("created_at")})
        if in_window(item.get("created_at")):
            event("pr_opened", item["created_at"], repo_of(item))

    # --- reviews given (verified by timestamp) ---
    reviews = []
    for item in search(f"is:pr reviewed-by:{user} -author:{user} updated:{rng}"):
        r = ref(item)
        mine = [rv for rv in gh.paged(f"/repos/{r['repo']}/pulls/{r['number']}/reviews")
                if ((rv.get("user") or {}).get("login", "").lower() == user.lower()
                    and in_window(rv.get("submitted_at")))]
        if not mine:
            continue
        for rv in mine:
            event("review", rv["submitted_at"], r["repo"])
        reviews.append({**r, "author": (item.get("user") or {}).get("login", "unknown"),
                        "states": [rv.get("state", "COMMENTED") for rv in mine],
                        "excerpts": [clip(rv.get("body"), COMMENT_LIMIT) for rv in mine
                                     if (rv.get("body") or "").strip()][:EXCERPTS_PER_THREAD]})

    # --- comments (issue + PR conversation + inline review comments) ---
    threads = []
    since_iso = start.astimezone(dt.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    for item in search(f"commenter:{user} updated:{rng}"):
        r = ref(item)
        is_pr = "pull_request" in item
        conv = [c for c in gh.paged(f"/repos/{r['repo']}/issues/{r['number']}/comments",
                                    {"since": since_iso})
                if (c.get("user") or {}).get("login", "").lower() == user.lower()
                and in_window(c.get("created_at"))]
        inline = []
        if is_pr:
            inline = [c for c in gh.paged(f"/repos/{r['repo']}/pulls/{r['number']}/comments",
                                          {"since": since_iso})
                      if (c.get("user") or {}).get("login", "").lower() == user.lower()
                      and in_window(c.get("created_at"))]
        if not conv and not inline:
            continue
        for c in conv:
            event("comment", c["created_at"], r["repo"])
        for c in inline:
            event("review_comment", c["created_at"], r["repo"])
        author = (item.get("user") or {}).get("login", "unknown")
        threads.append({**r, "kind": "pr" if is_pr else "issue", "author": author,
                        "own_thread": author.lower() == user.lower(),
                        "state": item.get("state"), "comments": len(conv),
                        "review_comments": len(inline),
                        "excerpts": [clip(c.get("body"), COMMENT_LIMIT)
                                     for c in (conv + inline)[:EXCERPTS_PER_THREAD]]})

    # --- issues ---
    issues_opened = []
    for item in search(f"is:issue author:{user} created:{rng}"):
        issues_opened.append({**ref(item), "state": item.get("state"),
                              "body": clip(item.get("body"), 600)})
        event("issue_opened", item["created_at"], repo_of(item))
    issues_closed = []
    for item in search(f"is:issue assignee:{user} closed:{rng}"):
        issues_closed.append(ref(item))
        if item.get("closed_at"):
            event("issue_closed", item["closed_at"], repo_of(item))

    return {
        "schema": SCHEMA, "week": week, "user": user, "orgs": orgs, "repos": repos,
        "timezone": str(tz), "since": since.isoformat(), "until": until.isoformat(),
        "collected_at": now.isoformat(timespec="seconds"), "partial": now < end,
        "api_calls": gh.calls, "include_private": include_private,
        "private_items_dropped": skipped_private,
        "merged": merged, "in_progress": in_progress, "reviews": reviews,
        "comment_threads": threads, "issues_opened": issues_opened,
        "issues_closed": issues_closed, "events": sorted(events, key=lambda e: e["ts"]),
        "summary": None,
    }


# =========================================================================== #
# Metrics
# =========================================================================== #
CATEGORIES = [  # (key, label, event types) - order fixes the color slot
    ("merged", "PRs merged", {"pr_merged"}),
    ("reviews", "Reviews", {"review"}),
    ("comments", "Comments", {"comment", "review_comment"}),
    ("issues", "Issues", {"issue_opened", "issue_closed"}),
]


def week_metrics(d: dict, tz) -> dict:
    merged = d["merged"]
    threads = d.get("comment_threads", [])
    hours = [p["hours_to_merge"] for p in merged if p.get("hours_to_merge") is not None]
    people = {r["author"] for r in d["reviews"]} | {t["author"] for t in threads if not t["own_thread"]}
    repos = ({p["repo"] for p in merged} | {r["repo"] for r in d["reviews"]}
             | {t["repo"] for t in threads} | {p["repo"] for p in d["in_progress"]}
             | {i["repo"] for i in d["issues_opened"]})
    since = dt.date.fromisoformat(d["since"])
    daily = {k: [0] * 7 for k, _, _ in CATEGORIES}
    by_repo: dict[str, Counter] = defaultdict(Counter)
    for e in d.get("events", []):
        local = parse_ts(e["ts"]).astimezone(tz).date()
        idx = (local - since).days
        for key, _, types in CATEGORIES:
            if e["type"] in types:
                if 0 <= idx < 7:
                    daily[key][idx] += 1
                by_repo[e["repo"]][key] += 1
    return {
        "prs_merged": len(merged),
        "additions": sum(p["additions"] for p in merged),
        "deletions": sum(p["deletions"] for p in merged),
        "median_hours_to_merge": round(statistics.median(hours), 1) if hours else None,
        "reviews": sum(len(r["states"]) for r in d["reviews"]),
        "prs_reviewed": len(d["reviews"]),
        "comments": sum(t["comments"] + t["review_comments"] for t in threads),
        "threads": len(threads),
        "threads_others": sum(1 for t in threads if not t["own_thread"]),
        "issues_opened": len(d["issues_opened"]),
        "issues_closed": len(d["issues_closed"]),
        "in_progress": len(d["in_progress"]),
        "repos": len(repos),
        "people": len(people),
        "daily": daily,
        "by_repo": {r: dict(c) for r, c in by_repo.items()},
    }


def sum_metrics(ms: list[dict]) -> dict:
    keys = ["prs_merged", "additions", "deletions", "reviews", "prs_reviewed", "comments",
            "threads", "threads_others", "issues_opened", "issues_closed"]
    out = {k: sum(m[k] for m in ms) for k in keys}
    by_repo: dict[str, Counter] = defaultdict(Counter)
    for m in ms:
        for r, c in m["by_repo"].items():
            by_repo[r].update(c)
    out["by_repo"] = {r: dict(c) for r, c in by_repo.items()}
    out["repos"] = len(by_repo)
    return out


# =========================================================================== #
# Digests (compact text an LLM reads to write summaries)
# =========================================================================== #
def digest_week(j: Journal, week: str, full: bool = True) -> str:
    d = j.load_week(week)
    if not d:
        return f"WEEK {week}: not collected\n"
    m = week_metrics(d, j.tz)
    since, until = dt.date.fromisoformat(d["since"]), dt.date.fromisoformat(d["until"])
    L = [f"WEEK {week} ({fmt_range(since, until)}) user={d['user']} "
         f"orgs={','.join(d['orgs']) or 'all'}{' PARTIAL' if d.get('partial') else ''} "
         f"visibility={'INCLUDES-PRIVATE' if d.get('include_private') else 'public-only' if d.get('include_private') is False else 'unverified'}",
         f"TOTALS: {m['prs_merged']} PRs merged (+{m['additions']}/-{m['deletions']}), "
         f"{m['reviews']} reviews on {m['prs_reviewed']} PRs, {m['comments']} comments in "
         f"{m['threads']} threads ({m['threads_others']} started by others), "
         f"{m['issues_opened']} issues opened, {m['issues_closed']} closed, "
         f"{m['repos']} repos, {m['people']} people supported"]
    if not full:
        return "\n".join(L) + "\n"
    L.append("MERGED PRS:")
    for p in d["merged"]:
        L.append(f"- [{p['repo']}#{p['number']}] {p['title']} | +{p['additions']}/-{p['deletions']}"
                 f" | {p['files']} files | merged in {p['hours_to_merge']}h"
                 + (f" | closes {', '.join(p['closes'])}" if p["closes"] else "")
                 + f" | url={p['url']}")
        if p.get("body"):
            L.append("  description: " + p["body"].replace("\n", " ")[:800])
    L.append("IN PROGRESS:")
    L += [f"- [{p['repo']}#{p['number']}] {p['title']}{' (draft)' if p['draft'] else ''}"
          for p in d["in_progress"]]
    L.append("REVIEWS GIVEN:")
    for r in d["reviews"]:
        L.append(f"- [{r['repo']}#{r['number']}] {r['title']} by {r['author']}: "
                 + ", ".join(s.lower() for s in r["states"]))
        L += [f"  said: {x.replace(chr(10), ' ')[:300]}" for x in r.get("excerpts", [])]
    L.append("COMMENT THREADS:")
    for t in sorted(d.get("comment_threads", []), key=lambda t: -(t["comments"] + t["review_comments"])):
        L.append(f"- [{t['repo']}#{t['number']} {t['kind']} by {t['author']}] {t['title']}: "
                 f"{t['comments']} comments, {t['review_comments']} inline")
        L += [f"  said: {x.replace(chr(10), ' ')[:300]}" for x in t.get("excerpts", [])]
    L.append("ISSUES OPENED:")
    L += [f"- [{i['repo']}#{i['number']}] {i['title']} ({i['state']})" for i in d["issues_opened"]]
    L.append("ISSUES CLOSED (assigned):")
    L += [f"- [{i['repo']}#{i['number']}] {i['title']}" for i in d["issues_closed"]]
    return "\n".join(L) + "\n"


def digest_period(j: Journal, weeks: list[str], label: str, extra: list[str] | None = None) -> str:
    datas = [(w, j.load_week(w)) for w in weeks]
    have = [(w, d) for w, d in datas if d]
    ms = [week_metrics(d, j.tz) for _, d in have]
    tot = sum_metrics(ms) if ms else None
    L = [f"PERIOD {label}: {len(have)}/{len(weeks)} weeks collected"]
    missing = [w for w, d in datas if not d]
    if missing:
        L.append("MISSING WEEKS: " + ", ".join(missing))
    if tot:
        L.append(f"TOTALS: {tot['prs_merged']} PRs merged (+{tot['additions']}/-{tot['deletions']}), "
                 f"{tot['reviews']} reviews on {tot['prs_reviewed']} PRs, {tot['comments']} comments "
                 f"in {tot['threads']} threads, {tot['issues_opened']} issues opened, "
                 f"{tot['issues_closed']} closed, {tot['repos']} repos")
        top = sorted(tot["by_repo"].items(), key=lambda kv: -sum(kv[1].values()))[:10]
        L.append("TOP REPOS: " + "; ".join(f"{r} ({sum(c.values())} actions)" for r, c in top))
    L += extra or []
    L.append("WEEK BY WEEK:")
    for w, d in datas:
        if not d:
            L.append(f"- {w}: not collected")
            continue
        m = week_metrics(d, j.tz)
        s = d.get("summary") or {}
        L.append(f"- {w}: merged {m['prs_merged']}, reviews {m['reviews']}, comments {m['comments']}, "
                 f"issues {m['issues_opened']}+{m['issues_closed']}"
                 f" | headline: {s.get('headline', '(no summary yet)')}")
        for h in s.get("highlights", []):
            L.append(f"    * {h}")
    L.append("ALL MERGED PRS (biggest first):")
    prs = [p for _, d in have for p in d["merged"]]
    for p in sorted(prs, key=lambda p: -(p["additions"] + p["deletions"])):
        L.append(f"- [{p['repo']}#{p['number']}] {p['title']} (+{p['additions']}/-{p['deletions']})")
    L.append("BUSIEST DISCUSSION THREADS:")
    ths = [t for _, d in have for t in d.get("comment_threads", [])]
    for t in sorted(ths, key=lambda t: -(t["comments"] + t["review_comments"]))[:15]:
        L.append(f"- [{t['repo']}#{t['number']} {t['kind']} by {t['author']}] {t['title']}: "
                 f"{t['comments'] + t['review_comments']} comments")
    return "\n".join(L) + "\n"


def digest_year(j: Journal, year: int) -> str:
    extra = ["QUARTER SUMMARIES:"]
    for n in range(1, 5):
        q = f"{year}-Q{n}"
        p = j.quarter_data(q)
        s = (json.loads(p.read_text()).get("summary") if p.exists() else None) or {}
        extra.append(f"- {q}: {s.get('headline', '(no quarterly summary yet)')}")
        if s.get("narrative"):
            extra.append(f"    {s['narrative']}")
    return digest_period(j, weeks_in_year(year), str(year), extra)


# =========================================================================== #
# Summaries
# =========================================================================== #
SUMMARY_SPEC = {
    "week": {"required": {"headline": str, "highlights": list},
             "optional": {"impact": dict, "engagement": str, "themes": list, "next_week": list}},
    "quarter": {"required": {"headline": str, "narrative": str, "accomplishments": list},
                "optional": {"themes": list, "engagement": str, "growth": list}},
    "year": {"required": {"headline": str, "narrative": str, "accomplishments": list},
             "optional": {"themes": list, "engagement": str, "growth": list, "quarters": dict}},
}


def validate_summary(kind: str, s: dict, week_data: dict | None = None) -> list[str]:
    spec, errs = SUMMARY_SPEC[kind], []
    if not isinstance(s, dict):
        return ["summary must be a JSON object"]
    for k, t in spec["required"].items():
        if not isinstance(s.get(k), t) or not s.get(k):
            errs.append(f"'{k}' is required and must be a non-empty {t.__name__}")
    for k, t in spec["optional"].items():
        if k in s and not isinstance(s[k], t):
            errs.append(f"'{k}' must be a {t.__name__}")
    unknown = set(s) - set(spec["required"]) - set(spec["optional"])
    if unknown:
        errs.append(f"unknown keys: {', '.join(sorted(unknown))}")
    if kind in ("quarter", "year"):
        for i, a in enumerate(s.get("accomplishments", [])):
            if not isinstance(a, dict) or not a.get("title"):
                errs.append(f"accomplishments[{i}] needs at least a 'title'")
    if kind == "week" and week_data is not None and isinstance(s.get("impact"), dict):
        urls = {p["url"] for p in week_data["merged"]}
        for u in s["impact"]:
            if u not in urls:
                errs.append(f"impact key {u} is not a merged PR URL from this week")
    return errs


# =========================================================================== #
# HTML rendering
# =========================================================================== #
def esc(x) -> str:
    return html.escape(str(x), quote=True)


def link(url: str, text: str) -> str:
    return f'<a href="{esc(url)}">{esc(text)}</a>'


def num(n) -> str:
    return f"{n:,}" if isinstance(n, int) else ("–" if n is None else esc(n))


def rel(from_file: Path, to_file: Path) -> str:
    return os.path.relpath(to_file, from_file.parent).replace(os.sep, "/")


CSS = r"""
:root{color-scheme:light;--page:#f6f6f4;--surface:#ffffff;--ink:#191919;--ink-2:#666666;
--grid:#e7e7e7;--axis:#c2c2c2;--ring:rgba(11,11,11,.10);--accent:#257de0;--good:#006c10;--bad:#b42324;
--s1:#257de0;--s2:#f47230;--s3:#00b894;--s4:#f2a600;--div-up:#257de0;--div-down:#ec4647;
--seq0:#f1f6fd;--seq1:#cce3fd;--seq2:#84b9f3;--seq3:#338ced;--seq4:#1b64be;--seq5:#0e3d7e}
@media (prefers-color-scheme:dark){:root:where(:not([data-theme=light])){color-scheme:dark;--page:#0b0b0b;
--surface:#191919;--ink:#efefef;--ink-2:#9c9c9c;--grid:#303030;--axis:#474747;--ring:rgba(255,255,255,.10);
--accent:#338ced;--good:#53c556;--bad:#eb6263;--s1:#338ced;--s2:#e76624;--s3:#00a888;--s4:#d28e05;
--div-up:#338ced;--div-down:#eb6263;--seq0:#202833;--seq1:#0e3d7e;--seq2:#1757ac;--seq3:#2370cd;--seq4:#519ced;--seq5:#b6d5f8}}
:root[data-theme=dark]{color-scheme:dark;--page:#0b0b0b;--surface:#191919;--ink:#efefef;--ink-2:#9c9c9c;
--grid:#303030;--axis:#474747;--ring:rgba(255,255,255,.10);--accent:#338ced;--good:#53c556;--bad:#eb6263;
--s1:#338ced;--s2:#e76624;--s3:#00a888;--s4:#d28e05;--div-up:#338ced;--div-down:#eb6263;
--seq0:#202833;--seq1:#0e3d7e;--seq2:#1757ac;--seq3:#2370cd;--seq4:#519ced;--seq5:#b6d5f8}
*{box-sizing:border-box}
body{margin:0;background:var(--page);color:var(--ink);font:15px/1.55 system-ui,-apple-system,"Segoe UI",sans-serif}
a{color:var(--accent);text-decoration:none}a:hover{text-decoration:underline}
.wrap{max-width:1080px;margin:0 auto;padding:28px 20px 64px}
nav.top{display:flex;gap:16px;flex-wrap:wrap;align-items:center;font-size:13px;color:var(--ink-2);margin-bottom:22px}
nav.top .sp{flex:1}
.theme{border:1px solid var(--ring);background:var(--surface);color:var(--ink);border-radius:8px;padding:4px 10px;font:inherit;cursor:pointer}
.eyebrow{font-size:13px;color:var(--ink-2);text-transform:uppercase;letter-spacing:.06em;margin:0 0 4px}
h1{font-size:30px;line-height:1.2;margin:0 0 6px;letter-spacing:-.01em}
.sub{color:var(--ink-2);margin:0 0 22px}
h2{font-size:18px;margin:0 0 12px}
h3{font-size:14px;margin:18px 0 6px;color:var(--ink-2);font-weight:600}
.card{background:var(--surface);border:1px solid var(--ring);border-radius:14px;padding:20px 22px;margin:0 0 18px}
.hero{border-left:4px solid var(--accent)}
.hero .headline{font-size:19px;font-weight:600;margin:0 0 10px;line-height:1.4}
.hero p{margin:0 0 10px}
.muted{color:var(--ink-2)}
.pending{color:var(--ink-2);font-style:italic}
ul.clean{margin:6px 0 0;padding-left:20px}ul.clean li{margin:4px 0}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px;margin:0 0 18px}
.tile{background:var(--surface);border:1px solid var(--ring);border-radius:12px;padding:14px 16px}
.tile .v{font-size:28px;font-weight:650;line-height:1.1}
.tile .l{font-size:13px;color:var(--ink-2);margin-top:4px}
.tile .d{font-size:12px;margin-top:4px;color:var(--ink-2)}
.tile .d.up{color:var(--good)}.tile .d.down{color:var(--bad)}
.grid2{display:grid;grid-template-columns:1fr 1fr;gap:18px}
@media (max-width:820px){.grid2{grid-template-columns:1fr}}
.grid2{margin-bottom:18px}.grid2 .card{margin:0}
.chart{width:100%;height:300px}
.chart.tall{height:380px}
details{margin-top:10px;font-size:13px}summary{cursor:pointer;color:var(--ink-2)}
table{border-collapse:collapse;width:100%;font-size:13px;margin-top:8px}
th,td{text-align:left;padding:6px 8px;border-bottom:1px solid var(--grid);vertical-align:top}
th{color:var(--ink-2);font-weight:600}
td.n,th.n{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}
.item{padding:10px 0;border-bottom:1px solid var(--grid)}.item:last-child{border-bottom:0}
.item .t{font-weight:550}
.item .m{font-size:13px;color:var(--ink-2)}
.item .why{margin-top:4px}
.chip{display:inline-block;font-size:12px;border:1px solid var(--ring);border-radius:999px;padding:1px 8px;margin:2px 4px 2px 0;color:var(--ink-2)}
.add{color:var(--good)}.del{color:var(--bad)}
.qgrid{display:grid;grid-template-columns:repeat(auto-fit,minmax(230px,1fr));gap:12px}
.qgrid .card{margin:0}
.made-with{display:inline-flex;align-items:center;gap:6px;color:var(--ink-2)}
.made-with:hover{color:var(--accent)}
.made-with svg{flex:none}
.about-link{display:inline-flex;align-items:center;gap:6px;font-weight:600}
.about-link .q{display:inline-flex;align-items:center;justify-content:center;width:18px;height:18px;border-radius:50%;
border:1.5px solid var(--accent);font-size:12px;line-height:1}
.about dt{font-weight:600;margin-top:14px}.about dd{margin:2px 0 0}
footer{margin-top:34px;font-size:12px;color:var(--ink-2)}
@media print{nav.top .theme{display:none}.card,.tile{break-inside:avoid}}
"""

JS = r"""
(function(){
const R = JSON.parse(document.getElementById('report-data').textContent);
const v = n => getComputedStyle(document.documentElement).getPropertyValue(n).trim();
const slots = ['--s1','--s2','--s3','--s4'];
function base(extra){
  const l = {paper_bgcolor:v('--surface'), plot_bgcolor:v('--surface'),
    font:{family:v('--font-body')||'system-ui,-apple-system,"Segoe UI",sans-serif', color:v('--ink-2'), size:12},
    margin:{l:44,r:12,t:36,b:36}, bargap:0.35, barcornerradius:4,
    hoverlabel:{bgcolor:v('--surface'), bordercolor:v('--axis'), font:{color:v('--ink')}},
    legend:{orientation:'h', x:0, y:1.02, yanchor:'bottom', traceorder:'normal', font:{color:v('--ink-2'), size:11}},
    xaxis:{showgrid:false, linecolor:v('--axis'), tickcolor:v('--axis'), zeroline:false, fixedrange:true},
    yaxis:{gridcolor:v('--grid'), zeroline:false, rangemode:'tozero', fixedrange:true, separatethousands:true}};
  return Object.assign(l, extra||{});
}
const cfg = {displayModeBar:false, responsive:true};
function stackMax(series, n){let m=0; for(let i=0;i<n;i++){m=Math.max(m, series.reduce((a,s)=>a+(s.values[i]||0),0));} return m;}
function intAxis(ax, max){ if(max<=6){ax.dtick=1; ax.tick0=0;} ax.tickformat=',d'; return ax; }
function stacked(c){
  const traces = c.series.map((s,i)=>({type:'bar', name:s.name, x:c.x, y:s.values,
    marker:{color:v(slots[s.slot]), line:{color:v('--surface'), width:2}},
    hovertemplate:'%{y:,} '+s.name.toLowerCase()+'<extra></extra>', customdata:c.hover}));
  Plotly.react(c.id, traces, base({barmode:'stack', hovermode:'x unified',
    yaxis:intAxis(base().yaxis, stackMax(c.series, c.x.length)),
    xaxis:Object.assign(base().xaxis,{type:'category', tickangle:c.x.length>20?-45:0, tickfont:{size:c.x.length>20?10:12}})}), cfg);
  hookClicks(c);
}
function hbar(c){
  const traces = c.series.map(s=>({type:'bar', orientation:'h', name:s.name, y:c.y, x:s.values,
    marker:{color:v(slots[s.slot]), line:{color:v('--surface'), width:2}},
    hovertemplate:'%{y}: %{x:,} '+s.name.toLowerCase()+'<extra></extra>'}));
  Plotly.react(c.id, traces, base({barmode:'stack', margin:{l:Math.min(260, 8+7*Math.max(...c.y.map(s=>s.length))), r:12, t:36, b:30},
    yaxis:{autorange:'reversed', showgrid:false, linecolor:v('--axis'), fixedrange:true, automargin:false},
    xaxis:intAxis({gridcolor:v('--grid'), zeroline:false, fixedrange:true, separatethousands:true}, stackMax(c.series, c.y.length))}), cfg);
}
function diverging(c){
  const traces = [
    {type:'bar', name:'Lines added', x:c.x, y:c.add, marker:{color:v('--div-up')}, hovertemplate:'+%{y:,} lines<extra></extra>'},
    {type:'bar', name:'Lines removed', x:c.x, y:c.del.map(d=>-d), marker:{color:v('--div-down')}, hovertemplate:'%{y:,} lines<extra></extra>'}];
  Plotly.react(c.id, traces, base({barmode:'relative', hovermode:'x unified',
    yaxis:Object.assign(base().yaxis,{rangemode:'normal', zeroline:true, zerolinecolor:v('--axis')}),
    xaxis:Object.assign(base().xaxis,{type:'category', tickangle:c.x.length>20?-45:0, tickfont:{size:c.x.length>20?10:12}})}), cfg);
  hookClicks(c);
}
function heat(c){
  const scale = ['--seq0','--seq1','--seq2','--seq3','--seq4','--seq5'].map((n,i,a)=>[i/(a.length-1), v(n)]);
  Plotly.react(c.id, [{type:'heatmap', z:c.z, x:c.x, y:c.y, text:c.text, colorscale:scale, xgap:3, ygap:3,
    hovertemplate:'%{text}<extra></extra>', colorbar:{thickness:10, outlinewidth:0, tickfont:{color:v('--ink-2')}, title:{text:'actions', side:'right', font:{color:v('--ink-2')}}}}],
    base({margin:{l:40,r:12,t:12,b:36}, yaxis:{autorange:'reversed', showgrid:false, fixedrange:true, linecolor:'rgba(0,0,0,0)'},
      xaxis:{showgrid:false, fixedrange:true, type:'category', tickangle:-45, tickfont:{size:10}, linecolor:'rgba(0,0,0,0)'}}), cfg);
  hookClicks(c);
}
function hookClicks(c){
  if(!c.links) return;
  const el = document.getElementById(c.id);
  el.on && el.on('plotly_click', ev => {const p = ev.points[0]; const href = c.links[p.x]; if(href) location.href = href;});
}
const kinds = {stacked, hbar, diverging, heat};
function draw(){ if(!window.Plotly){document.querySelectorAll('.chart').forEach(e=>e.innerHTML='<p class=muted>Charts need plotly.js, which could not be loaded.</p>');return;}
  R.charts.forEach(c => { if(document.getElementById(c.id)) kinds[c.kind](c); }); }
draw();
const mq = matchMedia('(prefers-color-scheme: dark)'); mq.addEventListener && mq.addEventListener('change', draw);
const btn = document.getElementById('theme');
if(btn){ btn.addEventListener('click', ()=>{ const root=document.documentElement;
  const dark = root.dataset.theme ? root.dataset.theme==='dark' : mq.matches;
  root.dataset.theme = dark ? 'light' : 'dark'; try{localStorage.setItem('ghj-theme', root.dataset.theme);}catch(e){} draw(); }); }
})();
"""

PAGE = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>__TITLE__</title>
<script>try{const t=localStorage.getItem('ghj-theme');if(t)document.documentElement.dataset.theme=t;}catch(e){}</script>
<style>__CSS__</style>
<script src="__PLOTLY__"></script>
</head><body><div class="wrap">
<nav class="top">__NAV__<span class="sp"></span><a class="made-with" href="__PROJECT__" title="How these reports are generated">__ICON__Made with github-work-journal</a><button class="theme" id="theme" type="button">Light / dark</button></nav>
__BODY__
<footer>Generated __GENERATED__ by ghjournal from GitHub activity. Counts cover GitHub activity visible to the token used__SCOPE__.__ABOUT__</footer>
</div>
<script type="application/json" id="report-data">__DATA__</script>
<script>__JS__</script>
</body></html>
"""


def load_custom_css(data_dir: Path, config: dict) -> str:
    """CSS from the file named by `custom_css` in config.json, or "" for the built-in look.

    The file is inlined after the built-in styles in every page, so it can override the colour
    variables (--page, --surface, --ink, --accent, --s1..--s4, ...), fonts and spacing, and a single
    report file keeps its styling when sent on its own. A relative path is resolved against the data
    directory; a profile may set its own `custom_css`.
    """
    name = config.get("custom_css")
    if not name:
        return ""
    path = Path(name).expanduser()
    if not path.is_absolute():
        path = data_dir / path
    if not path.is_file():
        raise SystemExit(f"custom_css file not found: {path}")
    return "\n" + path.read_text()


def page(title: str, nav: str, body: str, charts: list[dict], plotly_src: str, scope: str,
         extra_css: str = "", about: str = "") -> str:
    """`about` is the relative URL of the About page; when given, the nav and footer link to it."""
    if about:
        nav = (nav + " · " if nav else "") + (
            f'<a class="about-link" href="{esc(about)}"><span class="q">?</span>How this is calculated</a>')
    data =json.dumps({"charts": charts}, ensure_ascii=False).replace("</", "<\\/")
    gen = dt.datetime.now().strftime("%d %b %Y %H:%M")
    return (PAGE.replace("__TITLE__", esc(title)).replace("__CSS__", CSS + extra_css)
            .replace("__PLOTLY__", esc(plotly_src)).replace("__NAV__", nav)
            .replace("__PROJECT__", PROJECT_URL).replace("__ICON__", GITHUB_ICON)
            .replace("__BODY__", body).replace("__GENERATED__", gen)
            .replace("__ABOUT__", f' <a href="{esc(about)}">How these numbers are calculated</a>.' if about else "")
            .replace("__SCOPE__", esc(scope)).replace("__DATA__", data).replace("__JS__", JS))


def tile(value, label, delta=None) -> str:
    d = ""
    if delta is not None:
        cls = "up" if delta > 0 else "down" if delta < 0 else ""
        sign = "+" if delta > 0 else ""
        d = f'<div class="d {cls}">{sign}{delta:,} vs previous</div>'
    return f'<div class="tile"><div class="v">{value}</div><div class="l">{esc(label)}</div>{d}</div>'


def data_table(headers: list[str], rows: list[list], numeric_from: int = 1) -> str:
    th = "".join(f'<th class="{"n" if i >= numeric_from else ""}">{esc(h)}</th>' for i, h in enumerate(headers))
    trs = "".join("<tr>" + "".join(
        f'<td class="{"n" if i >= numeric_from else ""}">{c if isinstance(c, Markup) else esc(c)}</td>'
        for i, c in enumerate(r)) + "</tr>" for r in rows)
    return f"<details><summary>Data table</summary><table><tr>{th}</tr>{trs}</table></details>"


class Markup(str):
    """String that is already HTML."""


def scope_text(orgs, repos, private: bool = False) -> str:
    parts = list(orgs) + list(repos)
    text = f", limited to {', '.join(parts)}" if parts else ""
    return text + (". INCLUDES PRIVATE ACTIVITY: do not share" if private else ", public activity only")


def summary_block(s: dict | None, kind: str) -> str:
    if not s:
        return ('<section class="card hero"><p class="pending">No written summary yet. '
                f'Run the {kind} summary step to add a headline and highlights.</p></section>')
    out = [f'<section class="card hero"><p class="headline">{esc(s["headline"])}</p>']
    if s.get("narrative"):
        out += [f"<p>{esc(p)}</p>" for p in s["narrative"].split("\n\n") if p.strip()]
    if s.get("highlights"):
        out.append('<ul class="clean">' + "".join(f"<li>{esc(h)}</li>" for h in s["highlights"]) + "</ul>")
    if s.get("themes"):
        out.append('<p style="margin-top:12px">' + "".join(f'<span class="chip">{esc(t)}</span>' for t in s["themes"]) + "</p>")
    out.append("</section>")
    return "".join(out)


def render_week(j: Journal, week: str) -> Path:
    d = j.load_week(week)
    if not d:
        raise SystemExit(f"{week} has not been collected yet")
    out = j.week_report(week)
    m = week_metrics(d, j.tz)
    s = d.get("summary") or {}
    since, until = dt.date.fromisoformat(d["since"]), dt.date.fromisoformat(d["until"])
    q = quarter_of_week(week)
    prev_w, next_w = shift_week(week, -1), shift_week(week, 1)
    nav = [link(rel(out, j.index_page), "All reports"),
           link(rel(out, j.quarter_report(q)), q)]
    if j.week_data(prev_w).exists():
        nav.append(link(rel(out, j.week_report(prev_w)), f"← {prev_w}"))
    if j.week_data(next_w).exists():
        nav.append(link(rel(out, j.week_report(next_w)), f"{next_w} →"))

    days = [(since + dt.timedelta(days=i)).strftime("%a %d") for i in range(7)]
    charts = [{"id": "c-daily", "kind": "stacked", "x": days,
               "series": [{"name": label, "values": m["daily"][k], "slot": i}
                          for i, (k, label, _) in enumerate(CATEGORIES)]}]
    top = sorted(m["by_repo"].items(), key=lambda kv: -sum(kv[1].values()))[:10]
    if top:
        charts.append({"id": "c-repos", "kind": "hbar", "y": [r for r, _ in top],
                       "series": [{"name": label, "values": [c.get(k, 0) for _, c in top], "slot": i}
                                  for i, (k, label, _) in enumerate(CATEGORIES)]})

    B = [f'<p class="eyebrow">{esc(j.title)} · Weekly report · {esc(week)}{" · in progress" if d.get("partial") else ""}</p>',
         f"<h1>{esc(d['user'])}: {esc(fmt_range(since, until))}</h1>",
         f'<p class="sub">{esc(", ".join(d["orgs"] + d["repos"]) or "All public activity")}</p>',
         summary_block(s, "weekly"),
         '<div class="tiles">',
         tile(num(m["prs_merged"]), "PRs merged"),
         tile(f'<span class="add">+{m["additions"]:,}</span> <span class="del">−{m["deletions"]:,}</span>', "Lines changed"),
         tile(num(m["reviews"]), f"Reviews on {m['prs_reviewed']} PRs"),
         tile(num(m["comments"]), f"Comments in {m['threads']} threads"),
         tile(num(m["people"]), "People supported"),
         tile(num(m["repos"]), "Repos touched"),
         "</div>",
         '<div class="grid2">',
         '<section class="card"><h2>Activity by day</h2><div id="c-daily" class="chart"></div>'
         + data_table(["Day"] + [c[1] for c in CATEGORIES],
                      [[days[i]] + [m["daily"][k][i] for k, _, _ in CATEGORIES] for i in range(7)])
         + "</section>",
         '<section class="card"><h2>Where the work went</h2>'
         + ('<div id="c-repos" class="chart"></div>' + data_table(
             ["Repo"] + [c[1] for c in CATEGORIES],
             [[r] + [c.get(k, 0) for k, _, _ in CATEGORIES] for r, c in top]) if top
            else '<p class="muted">No activity recorded.</p>')
         + "</section>", "</div>"]

    impact = s.get("impact") or {}
    B.append('<section class="card"><h2>Shipped</h2>')
    if not d["merged"]:
        B.append('<p class="muted">Nothing merged this week.</p>')
    for p in d["merged"]:
        meta = [f'<span class="add">+{p["additions"]:,}</span> <span class="del">−{p["deletions"]:,}</span>',
                f'{p["files"]} files']
        if p.get("hours_to_merge") is not None:
            meta.append(f'merged in {_dur(p["hours_to_merge"])}')
        if p["closes"]:
            meta.append("closes " + ", ".join(esc(c) for c in p["closes"]))
        why = impact.get(p["url"])
        B.append(f'<div class="item"><div class="t">{link(p["url"], p["title"])}</div>'
                 f'<div class="m">{esc(p["repo"])}#{p["number"]} · {" · ".join(meta)}</div>'
                 + (f'<div class="why">{esc(why)}</div>' if why else "") + "</div>")
    B.append("</section>")

    threads = sorted(d.get("comment_threads", []), key=lambda t: -(t["comments"] + t["review_comments"]))
    B.append('<section class="card"><h2>Engagement</h2>')
    if s.get("engagement"):
        B.append(f"<p>{esc(s['engagement'])}</p>")
    if d["reviews"]:
        B.append("<h3>Reviews given</h3>")
        for r in d["reviews"]:
            B.append(f'<div class="item"><div class="t">{link(r["url"], r["title"])}</div>'
                     f'<div class="m">{esc(r["repo"])}#{r["number"]} · by {esc(r["author"])} · '
                     f'{esc(_states(r["states"]))}</div></div>')
    if threads:
        B.append("<h3>Discussions</h3><table><tr><th>Thread</th><th>Started by</th>"
                 '<th class="n">Comments</th><th class="n">Inline</th></tr>')
        for t in threads:
            B.append(f'<tr><td>{link(t["url"], t["title"])}<br><span class="muted">{esc(t["repo"])}#{t["number"]} · {t["kind"]}</span></td>'
                     f'<td>{"you" if t["own_thread"] else esc(t["author"])}</td>'
                     f'<td class="n">{t["comments"]}</td><td class="n">{t["review_comments"]}</td></tr>')
        B.append("</table>")
    if not d["reviews"] and not threads:
        B.append('<p class="muted">No reviews or comments recorded.</p>')
    B.append("</section>")

    if d["in_progress"] or d["issues_opened"] or d["issues_closed"] or s.get("next_week"):
        B.append('<div class="grid2">')
        B.append('<section class="card"><h2>In progress & next</h2>')
        B += [f'<div class="item"><div class="t">{link(p["url"], p["title"])}</div><div class="m">'
              f'{esc(p["repo"])}#{p["number"]}{" · draft" if p["draft"] else ""}</div></div>' for p in d["in_progress"]]
        if s.get("next_week"):
            B.append('<h3>Next week</h3><ul class="clean">' + "".join(f"<li>{esc(x)}</li>" for x in s["next_week"]) + "</ul>")
        if not d["in_progress"] and not s.get("next_week"):
            B.append('<p class="muted">Nothing open.</p>')
        B.append("</section><section class=\"card\"><h2>Issues</h2>")
        B += [f'<div class="item"><div class="t">{link(i["url"], i["title"])}</div><div class="m">Closed · {esc(i["repo"])}#{i["number"]}</div></div>' for i in d["issues_closed"]]
        B += [f'<div class="item"><div class="t">{link(i["url"], i["title"])}</div><div class="m">Opened · {esc(i["repo"])}#{i["number"]}</div></div>' for i in d["issues_opened"]]
        if not d["issues_opened"] and not d["issues_closed"]:
            B.append('<p class="muted">No issues this week.</p>')
        B.append("</section></div>")

    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(page(f"{week} · {j.title}", " · ".join(nav), "\n".join(B), charts,
                        j.plotly_src, scope_text(d["orgs"], d["repos"], bool(d.get("include_private"))), j.custom_css,
                        about=rel(out, j.about_page)))
    return out


def _dur(hours: float) -> str:
    return f"{hours:.0f}h" if hours < 48 else f"{hours / 24:.1f} days"


def _states(states: list[str]) -> str:
    labels = {"APPROVED": "approved", "CHANGES_REQUESTED": "requested changes",
              "COMMENTED": "commented", "DISMISSED": "dismissed"}
    c = Counter(labels.get(s, s.lower()) for s in states)
    return ", ".join(f"{k} ×{n}" if n > 1 else k for k, n in c.items())


def render_period(j: Journal, kind: str, label: str, weeks: list[str]) -> Path:
    """Quarter (kind='quarter', label='2026-Q4') or year (kind='year', label='2026')."""
    out = j.quarter_report(label) if kind == "quarter" else j.year_report(int(label))
    sp = j.quarter_data(label) if kind == "quarter" else j.year_data(int(label))
    s = (json.loads(sp.read_text()).get("summary") if sp.exists() else None)
    datas = [(w, j.load_week(w)) for w in weeks]
    have = [(w, d, week_metrics(d, j.tz)) for w, d in datas if d]
    if not have:
        raise SystemExit(f"no collected weeks for {label}")
    tot = sum_metrics([m for _, _, m in have])
    people = set()
    for _, d, _ in have:
        people |= {r["author"] for r in d["reviews"]}
        people |= {t["author"] for t in d.get("comment_threads", []) if not t["own_thread"]}

    # comparison with previous quarter, when it exists
    deltas = {}
    if kind == "quarter":
        pq = prev_quarter(label)
        prev = [j.load_week(w) for w in weeks_in_quarter(pq)]
        prev = [p for p in prev if p]
        if prev:
            pt = sum_metrics([week_metrics(p, j.tz) for p in prev])
            deltas = {k: tot[k] - pt[k] for k in ("prs_merged", "reviews", "comments", "threads")}

    xs = [w.split("-")[1] for w, _ in datas]
    present = {w: m for w, _, m in have}
    hover_links = {w.split("-")[1]: rel(out, j.week_report(w)) for w, _, _ in have if j.week_report(w).exists()}
    charts = [{"id": "c-weekly", "kind": "stacked", "x": xs, "links": hover_links,
               "series": [{"name": lbl, "slot": i,
                           "values": [sum(present[w]["daily"][k]) if w in present else 0 for w, _ in datas]}
                          for i, (k, lbl, _) in enumerate(CATEGORIES)]},
              {"id": "c-lines", "kind": "diverging", "x": xs, "links": hover_links,
               "add": [present[w]["additions"] if w in present else 0 for w, _ in datas],
               "del": [present[w]["deletions"] if w in present else 0 for w, _ in datas]}]
    top = sorted(tot["by_repo"].items(), key=lambda kv: -sum(kv[1].values()))[:12]
    charts.append({"id": "c-repos", "kind": "hbar", "y": [r for r, _ in top],
                   "series": [{"name": lbl, "values": [c.get(k, 0) for _, c in top], "slot": i}
                              for i, (k, lbl, _) in enumerate(CATEGORIES)]})

    if kind == "year":
        # day-of-week x week heatmap of all actions
        z = [[None] * len(weeks) for _ in range(7)]
        text = [[""] * len(weeks) for _ in range(7)]
        for wi, (w, d) in enumerate(datas):
            mon = week_bounds(w)[0]
            for di in range(7):
                day = mon + dt.timedelta(days=di)
                if d:
                    m = present[w]
                    n = sum(m["daily"][k][di] for k, _, _ in CATEGORIES)
                    z[di][wi] = n
                    text[di][wi] = f"{day:%a %d %b %Y}: {n} actions"
                else:
                    text[di][wi] = f"{day:%a %d %b %Y}: not collected"
        charts.append({"id": "c-heat", "kind": "heat", "z": z, "x": xs, "text": text, "links": hover_links,
                       "y": ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]})

    first, last = week_bounds(weeks[0])[0], week_bounds(weeks[-1])[1]
    user = have[0][1]["user"]
    orgs, repos = have[0][1]["orgs"], have[0][1]["repos"]
    nav = [link(rel(out, j.index_page), "All reports")]
    if kind == "quarter":
        nav.append(link(rel(out, j.year_report(int(label[:4]))), f"{label[:4]} in review"))
        pq, nq = prev_quarter(label), (f"{label[:4]}-Q{int(label[-1]) + 1}" if label[-1] != "4" else f"{int(label[:4]) + 1}-Q1")
        if j.quarter_report(pq).exists():
            nav.append(link(rel(out, j.quarter_report(pq)), f"← {pq}"))
        if j.quarter_report(nq).exists():
            nav.append(link(rel(out, j.quarter_report(nq)), f"{nq} →"))

    title_word = "Quarterly review" if kind == "quarter" else "Year in review"
    B = [f'<p class="eyebrow">{esc(j.title)} · {title_word} · {esc(label)}</p>',
         f"<h1>{esc(user)}: {esc(label.replace('-', ' ') if kind == 'quarter' else label + ' in review')}</h1>",
         f'<p class="sub">{esc(fmt_range(first, last))} · {len(have)} of {len(weeks)} weeks collected'
         f' · {esc(", ".join(orgs + repos) or "all public activity")}</p>',
         summary_block(s, "quarterly" if kind == "quarter" else "year-in-review"),
         '<div class="tiles">',
         tile(num(tot["prs_merged"]), "PRs merged", deltas.get("prs_merged")),
         tile(f'<span class="add">+{tot["additions"]:,}</span><br><span class="del">−{tot["deletions"]:,}</span>', "Lines changed"),
         tile(num(tot["reviews"]), f"Reviews on {tot['prs_reviewed']:,} PRs", deltas.get("reviews")),
         tile(num(tot["comments"]), f"Comments in {tot['threads']:,} threads", deltas.get("comments")),
         tile(num(len(people)), "People supported"),
         tile(num(tot["repos"]), "Repos touched"),
         "</div>"]

    if s and s.get("accomplishments"):
        B.append('<section class="card"><h2>Top accomplishments</h2>')
        for a in s["accomplishments"]:
            links_html = " ".join(link(u, "link") for u in a.get("links", []) if isinstance(u, str))
            B.append(f'<div class="item"><div class="t">{esc(a["title"])}</div>'
                     + (f'<div class="why">{esc(a.get("detail", ""))}</div>' if a.get("detail") else "")
                     + (f'<div class="m">{links_html}</div>' if links_html else "") + "</div>")
        B.append("</section>")

    if kind == "year":
        B.append('<section class="card"><h2>Quarter by quarter</h2><div class="qgrid">')
        y = int(label)
        for n in range(1, 5):
            q = f"{y}-Q{n}"
            qws = [(w, present[w]) for w in weeks_in_quarter(q) if w in present]
            qs_path = j.quarter_data(q)
            qs = (json.loads(qs_path.read_text()).get("summary") if qs_path.exists() else None) or {}
            one = (s or {}).get("quarters", {}).get(f"Q{n}") or qs.get("headline")
            qt = sum_metrics([m for _, m in qws]) if qws else None
            body = (f'<p>{esc(one)}</p>' if one else "") + (
                f'<p class="muted">{qt["prs_merged"]} PRs · {qt["reviews"]} reviews · {qt["comments"]} comments</p>'
                if qt else '<p class="muted">No data collected.</p>')
            head = link(rel(out, j.quarter_report(q)), q) if j.quarter_report(q).exists() else esc(q)
            B.append(f'<div class="card"><h2>{head}</h2>{body}</div>')
        B.append("</div></section>")
        B.append('<section class="card"><h2>Activity calendar</h2>'
                 '<p class="muted" style="margin-top:-6px">All actions per day. Click a column to open that week.</p>'
                 '<div id="c-heat" class="chart" style="height:260px"></div></section>')

    weekly_rows = []
    for w, d in datas:
        mon, sun = week_bounds(w)
        if not d:
            weekly_rows.append([w, f"{mon:%d %b}–{sun:%d %b}", Markup('<span class="muted">not collected</span>'), "", "", "", ""])
            continue
        m = present[w]
        hl = (d.get("summary") or {}).get("headline", "")
        name = Markup(link(rel(out, j.week_report(w)), w)) if j.week_report(w).exists() else w
        weekly_rows.append([name, f"{mon:%d %b}–{sun:%d %b}", hl, m["prs_merged"], m["reviews"],
                            m["comments"], m["issues_opened"] + m["issues_closed"]])

    B += ['<section class="card"><h2>Week by week</h2>'
          '<p class="muted" style="margin-top:-6px">Click a bar to open that week.</p>'
          '<div id="c-weekly" class="chart tall"></div></section>',
          '<div class="grid2">',
          '<section class="card"><h2>Lines added and removed</h2><div id="c-lines" class="chart"></div></section>',
          '<section class="card"><h2>Where the work went</h2><div id="c-repos" class="chart"></div>'
          + data_table(["Repo"] + [c[1] for c in CATEGORIES],
                       [[r] + [c.get(k, 0) for k, _, _ in CATEGORIES] for r, c in top]) + "</section>",
          "</div>"]
    th = "".join(f'<th class="{"n" if i >= 3 else ""}">{h}</th>' for i, h in
                 enumerate(["Week", "Dates", "Headline", "PRs", "Reviews", "Comments", "Issues"]))
    rows = "".join("<tr>" + "".join(f'<td class="{"n" if i >= 3 else ""}">{c if isinstance(c, Markup) else esc(c)}</td>'
                                    for i, c in enumerate(r)) + "</tr>" for r in weekly_rows)
    B.append(f'<section class="card"><h2>Weekly breakdown</h2><table><tr>{th}</tr>{rows}</table></section>')

    if s and (s.get("engagement") or s.get("growth")):
        B.append('<section class="card"><h2>Engagement and growth</h2>')
        if s.get("engagement"):
            B.append(f"<p>{esc(s['engagement'])}</p>")
        if s.get("growth"):
            B.append('<ul class="clean">' + "".join(f"<li>{esc(g)}</li>" for g in s["growth"]) + "</ul>")
        B.append("</section>")

    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(page(f"{label} · {j.title}", " · ".join(nav), "\n".join(B), charts,
                        j.plotly_src, scope_text(orgs, repos, any(d.get('include_private') for _, d in datas if d)), j.custom_css,
                        about=rel(out, j.about_page)))
    return out


RECENT_WEEKS = 5

INDEX_CSS = r"""
.years-wrap{margin:0}
h2.section{margin:24px 0 10px}
td.hl{max-width:520px}
.years{display:grid;grid-template-columns:repeat(auto-fill,minmax(340px,1fr));gap:16px}
.years .card{margin:0}
.years h2{font-size:24px;margin:0 0 6px}
.years .lead{margin:0 0 12px}
.tiles.small{grid-template-columns:repeat(4,1fr);gap:8px;margin:0 0 12px}
.tiles.small .tile{padding:8px 10px}
.tiles.small .v{font-size:20px}
.tiles.small .l{font-size:12px}
.years .chips{margin:0 0 10px;display:flex;flex-wrap:wrap;gap:6px}
.years .open{margin:0;font-weight:600}
"""


def _summary_of(path: Path) -> dict:
    try:
        return json.loads(path.read_text()).get("summary") or {}
    except (OSError, ValueError):
        return {}


def _totals_line(m: dict) -> str:
    return (f'{m["prs_merged"]:,} merged · {m["reviews"]:,} reviews on {m["prs_reviewed"]:,} PRs · '
            f'{m["comments"]:,} comments')


def render_index(j: Journal) -> Path:
    """Write reports/index.html: an overview of each year, with a chart and a link into the year."""
    out = j.index_page
    wdir = j.root / "reports"
    weekly = sorted(p.stem for p in (wdir / "weekly").glob("*.html"))
    quarters = sorted(p.stem for p in (wdir / "quarterly").glob("*.html"))
    years = sorted(p.stem for p in (wdir / "yearly").glob("*.html"))
    metrics: dict[str, dict] = {}
    headline: dict[str, str] = {}
    partial: set[str] = set()
    any_private = False
    for w in weekly:
        d = j.load_week(w)
        if d:
            any_private = any_private or bool(d.get("include_private"))
            metrics[w] = week_metrics(d, j.tz)
            headline[w] = (d.get("summary") or {}).get("headline", "")
            if d.get("partial"):
                partial.add(w)

    def qsum(q: str, k: str) -> int:
        return sum(sum(metrics[w]["daily"][k]) for w in metrics if quarter_of_week(w) == q)

    all_years = sorted({w[:4] for w in weekly + quarters} | set(years))
    qlabels = sorted({quarter_of_week(w) for w in metrics})
    nav = link(rel(out, j.root_index), "All profiles")
    B = [f'<p class="eyebrow">Work journal · {esc(j.user or "GitHub")}</p><h1>{esc(j.title)} reports</h1>',
         f'<p class="sub">{len(years)} year{"s" if len(years) != 1 else ""} in review'
         f'{(" · " + esc(", ".join(j.orgs + j.repos))) if j.orgs or j.repos else ""}</p>']
    charts = []
    if qlabels:
        xs = [q.replace("-", " ") for q in qlabels]
        links = {q.replace("-", " "): f"yearly/{q[:4]}.html" for q in qlabels if q[:4] in years}
        charts.append({"id": "c-overview", "kind": "stacked", "x": xs, "links": links,
                       "series": [{"name": lbl, "slot": i, "values": [qsum(q, k) for q in qlabels]}
                                  for i, (k, lbl, _) in enumerate(CATEGORIES)]})
        B.append('<section class="card"><h2>Activity by quarter</h2>'
                 '<div id="c-overview" class="chart"></div>'
                 '<p class="muted">Click a bar to open that year.</p></section>')
    recent = sorted(metrics)[-RECENT_WEEKS:][::-1]
    if recent:
        rows = []
        for w in recent:
            m = metrics[w]
            since, until = week_bounds(w)
            name = link(f"weekly/{w}.html", w) + (' <span class="chip">partial</span>' if w in partial else "")
            hl = esc(headline.get(w) or "") or '<span class="muted">No summary yet</span>'
            nums = "".join(f'<td class="n">{num(m[k])}</td>' for k in ("prs_merged", "reviews", "comments"))
            rows.append(f'<tr><td>{name}</td><td class="muted">{since:%d %b} – {until:%d %b}</td>'
                        f'<td class="hl">{hl}</td>{nums}</tr>')
        B.append(f'<section class="card"><h2>Recent weeks</h2><table><tr><th>Week</th><th>Dates</th>'
                 f'<th>Headline</th><th class="n">Merged</th><th class="n">Reviews</th><th class="n">Comments</th></tr>'
                 + "".join(rows) + "</table></section>")
    B.append('<h2 class="section">Years</h2><div class="years">')
    for y in reversed(all_years):
        ys = _summary_of(j.root / "data" / "yearly" / f"{y}.json")
        ym = [metrics[w] for w in metrics if w.startswith(y)]
        t = sum_metrics(ym) if ym else None
        head = link(f"yearly/{y}.html", y) if y in years else esc(y)
        card = [f'<section class="card year"><h2>{head}</h2>']
        if ys.get("headline"):
            card.append(f'<p class="lead">{esc(ys["headline"])}</p>')
        if t:
            card.append('<div class="tiles small">' + "".join([
                tile(f'{t["prs_merged"]:,}', "PRs merged"), tile(f'{t["reviews"]:,}', "reviews"),
                tile(f'{t["comments"]:,}', "comments"),
                tile(f'{t["issues_opened"]:,}', "issues opened")]) + "</div>")
        if ys.get("themes"):
            card.append('<p class="chips">' + "".join(f'<span class="chip">{esc(x)}</span>' for x in ys["themes"]) + "</p>")
        if y in years:
            card.append(f'<p class="open">{link(f"yearly/{y}.html", f"Open {y} in review →")}</p>')
        B.append("".join(card) + "</section>")
    B.append("</div>")
    B.append(f"<style>{INDEX_CSS}</style>")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(page(f"{j.title} · reports", nav, "\n".join(B), charts, j.plotly_src,
                        scope_text(j.orgs, j.repos, any_private), j.custom_css,
                        about=rel(out, j.about_page)))
    return out


def render_root_index(store: Store) -> Path:
    """Write <data dir>/index.html, which lists every profile and links to its reports."""
    cfg = store.config
    out = store.root / "index.html"
    names = list(store.profiles)
    B = [f'<p class="eyebrow">Work journal</p><h1>{esc(cfg.get("user") or "GitHub")} reports</h1>',
         f'<p class="sub">{len(names)} profile{"s" if len(names) != 1 else ""}</p>']
    if not names:
        B.append('<section class="card"><p class="muted">No profiles yet. Add one with '
                 '<code>ghjournal profile add NAME --org ORG</code>.</p></section>')
    for name in names:
        j = store.journal(name)
        rdir = j.root / "reports"
        count = lambda sub: len(list((rdir / sub).glob("*.html")))
        years = sorted(p.stem for p in (rdir / "yearly").glob("*.html"))
        scope = ", ".join(j.orgs + j.repos) or "all public activity"
        card = [f'<section class="card"><h2>{link(f"{name}/reports/index.html", j.title)}</h2>',
                f'<p class="muted">{esc(scope)}</p>',
                f'<p class="totals">{len(years)} yearly · {count("quarterly")} quarterly · {count("weekly")} weekly reports</p>']
        if years:
            y = years[-1]
            h = _summary_of(j.year_data(int(y))).get("headline")
            card.append(f'<p>{link(f"{name}/reports/yearly/{y}.html", f"{y} in review")}'
                        + (f": {esc(h)}" if h else "") + "</p>")
        B.append("".join(card) + "</section>")
    store.root.mkdir(parents=True, exist_ok=True)
    out.write_text(page("Work journal", "", "\n".join(B), [], cfg.get("plotly_src", DEFAULT_PLOTLY), "",
                        load_custom_css(store.root, cfg), about="about.html"))
    return out


# =========================================================================== #
# About page: how every number is calculated
# =========================================================================== #
ABOUT_METRICS = [
    ("PRs merged", "Pull requests you authored that were merged during the week (GitHub search "
     "<code>is:pr author:YOU merged:WEEK</code>). Each counts in the week it was merged, whenever it was opened."),
    ("Lines changed", "Additions and deletions summed over those merged PRs, as GitHub reports them for the PR "
     "(generated or vendored files are included)."),
    ("Median time to merge", "For each merged PR, the hours from when it was opened to when it was merged; the "
     "median of those. Not shown when nothing merged."),
    ("Reviews", "Reviews you submitted on other people's PRs, in the week each review was submitted. Approvals, "
     "change requests and review-only comments each count once per submitted review. Reviews of your own PRs "
     "are excluded."),
    ("PRs reviewed", "The number of distinct PRs those reviews were on. The tile reads “Reviews on N PRs”."),
    ("Comments", "Every comment you wrote, counted one by one, in the week it was written. This includes "
     "conversation comments on issues and PRs (including your own) and inline review comments on PR code. The text "
     "of a review summary is part of the review, not a separate comment."),
    ("Threads", "The number of issues and PRs those comments were on. The tile reads “Comments in N "
     "threads”."),
    ("People supported", "Distinct other people whose PRs you reviewed or whose issues and PRs you commented on. "
     "You are never counted. On quarter and year pages this is the number of distinct people across all weeks, "
     "not the sum of the weekly figures."),
    ("Repos touched", "Distinct repositories with a merged PR, a review, a comment, or an issue you opened or "
     "closed. Weekly pages also count repos where you only had an open PR, so a week's number can be slightly "
     "higher than the same repos counted on a quarter or year page."),
    ("Issues", "Issues you opened that week, plus issues assigned to you that were closed that week."),
    ("In progress", "Your open PRs that had any activity during the week. They are listed but are not part of "
     "the charts or totals."),
]

ABOUT_CHARTS = [
    ("Activity by day", "Merged PRs, reviews, comments and issues (opened and closed) per day. Each action is "
     "placed on the day of its own timestamp in the profile's timezone."),
    ("Where the work went", "The same actions grouped by repository, for the ten busiest repos on a week "
     "(twelve on a quarter or year)."),
    ("Week by week and the activity calendar", "Quarter and year pages stack each week's actions. Weeks that "
     "were never collected show as empty and are labelled “not collected”, so a gap in a chart may be a "
     "gap in the data. The year calendar shows all actions per day."),
    ("Change vs previous", "A quarter page compares its totals with the previous quarter when that quarter has "
     "been collected."),
]

ABOUT_LIMITS = [
    "Counts are raw activity, not a measure of quality, effort or impact. A one-line comment counts the same as a "
    "long design discussion, and a tiny PR counts the same as a large one.",
    "Only what the collection token could see is counted. By default that means public repositories only; "
    "private activity is excluded unless the owner chose to include it, and pages that include it say so.",
    "Only the profile's orgs and repos are counted. Activity elsewhere on GitHub does not appear.",
    "Not counted: GitHub Discussions, commit comments, reactions, pushes without a PR, and review requests that "
    "were never answered.",
    "Threads are found through GitHub search, which returns at most 1,000 results per query. The collection log "
    "warns when a week reaches that limit.",
    "Bots are not treated specially, but only comments written by your own account are counted.",
    "A week still in progress is marked “partial” and its numbers can change when it is collected again.",
]


def _about_dl(rows: list[tuple[str, str]]) -> str:
    return "<dl>" + "".join(f"<dt>{esc(t)}</dt><dd>{d}</dd>" for t, d in rows) + "</dl>"


def about_body(j: Journal | None = None) -> list[str]:
    """The About page content. With a profile, it also states that profile's scope, timezone and visibility."""
    B = ['<p class="eyebrow">' + (f"{esc(j.title)} · " if j else "") + "About these reports</p>",
         "<h1>How this report is calculated</h1>",
         '<p class="sub">Every number is a count of GitHub activity, computed by code from the GitHub API. '
         "The written headlines and highlights are the only parts a person or an AI wrote.</p>"]
    if j:
        scope = ", ".join(j.orgs + j.repos) or "all public activity"
        B.append('<section class="card"><h2>This profile</h2>' + _about_dl([
            ("Account", esc(j.user or "not set")),
            ("Scope", f"{esc(scope)}. Nothing outside it is counted."),
            ("Timezone", f"{esc(str(j.tz))}. Days and weeks start and end at midnight in this zone."),
            ("Visibility", "Public activity only, unless a page says <strong>INCLUDES PRIVATE ACTIVITY</strong> "
                           "in its footer."),
        ]) + "</section>")
    B.append('<section class="card"><h2>Where the data comes from</h2>'
             "<p>For each week the collector asks GitHub which pull requests, reviews, comments and issues belong "
             "to your account, then checks each review and comment against its own timestamp. Search results are "
             "only a way to find candidates: a review or comment counts in the week it was actually written, even "
             "if its thread was active in other weeks. The results are saved as JSON next to the reports and every "
             "page is rendered from that saved data, so re-rendering never changes a number.</p></section>")
    B.append('<section class="card"><h2>Weeks, quarters and years</h2>'
             "<p>Weeks are ISO weeks, Monday to Sunday. A week belongs to the quarter and year that contain its "
             "Thursday, so a week straddling New Year sits in whichever year holds most of its days. Quarter and "
             "year figures are sums of the weekly figures, except people and repos, which are distinct counts.</p>"
             "</section>")
    B.append('<section class="card"><h2>What each number means</h2>' + _about_dl(ABOUT_METRICS) + "</section>")
    B.append('<section class="card"><h2>Charts and tables</h2>' + _about_dl(ABOUT_CHARTS) + "</section>")
    B.append('<section class="card"><h2>Written summaries</h2>'
             "<p>Headlines, highlights, impact notes and the quarter and year narratives are written from a text "
             "digest of the collected data, usually by Claude. They are interpretation, not measurement. If a "
             "sentence and a number disagree, trust the number and the linked PRs.</p></section>")
    B.append('<section class="card"><h2>What these numbers do not tell you</h2><ul class="clean">'
             + "".join(f"<li>{x}</li>" for x in ABOUT_LIMITS) + "</ul></section>")
    return B


def render_about(j: Journal) -> Path:
    out = j.about_page
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(page(f"About · {j.title}", link(rel(out, j.index_page), "All reports"),
                        '<div class="about">' + "\n".join(about_body(j)) + "</div>", [], j.plotly_src,
                        scope_text(j.orgs, j.repos), j.custom_css))
    return out


def render_root_about(store: Store) -> Path:
    cfg = store.config
    out = store.root / "about.html"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(page("About these reports", link("index.html", "All profiles"),
                        '<div class="about">' + "\n".join(about_body()) + "</div>", [],
                        cfg.get("plotly_src", DEFAULT_PLOTLY), "", load_custom_css(store.root, cfg)))
    return out


# =========================================================================== #
# CLI
# =========================================================================== #
def resolve_weeks(args, j: Journal) -> list[str]:
    if getattr(args, "week", None):
        return parse_week_range(args.week)
    if getattr(args, "quarter", None):
        return weeks_in_quarter(args.quarter)
    if getattr(args, "year", None):
        return weeks_in_year(args.year)
    # default: the most recent completed week
    return [shift_week(week_id(dt.datetime.now(j.tz).date()), -1)]


def resolve_data_dir(args) -> Path:
    return Path(getattr(args, "data_dir", None) or default_data_dir())


def select_journals(args, store: Store, many: bool = True) -> list[Journal]:
    """Profiles chosen by --profile / --all-profiles / $GHJOURNAL_PROFILE, or the only profile."""
    names = list(getattr(args, "profile", None) or [])
    if getattr(args, "all_profiles", False):
        names = list(store.profiles)
    if not names and os.environ.get("GHJOURNAL_PROFILE"):
        names = [os.environ["GHJOURNAL_PROFILE"]]
    if not names:
        if not store.profiles:
            raise SystemExit("no profiles yet: add one with  ghjournal profile add NAME --org ORG [--repo OWNER/REPO]")
        if len(store.profiles) > 1:
            raise SystemExit(f"several profiles exist ({', '.join(store.profiles)}): choose one with --profile NAME"
                             + (" or use --all-profiles" if many else ""))
        names = list(store.profiles)
    if len(names) > 1 and not many:
        raise SystemExit("this command works on one profile at a time; pass a single --profile NAME")
    return [store.journal(n) for n in names]


def _add_profile(store: Store, name: str, orgs: list[str], repos: list[str], title: str | None, force: bool) -> None:
    if not PROFILE_RE.match(name):
        raise SystemExit(f"bad profile name {name!r}: use letters, digits, '.', '_' or '-' (it becomes a folder name)")
    if name in store.profiles and not force:
        raise SystemExit(f"profile {name!r} already exists (use --force to replace its settings)")
    entry: dict = {"orgs": orgs, "repos": repos}
    if title:
        entry["title"] = title
    store.profiles[name] = entry
    (store.root / name).mkdir(parents=True, exist_ok=True)


def cmd_init(args) -> int:
    store = Store(resolve_data_dir(args))
    if store.config_path.exists():
        raise SystemExit(f"{store.config_path} already exists; edit it, or add profiles with `ghjournal profile add`")
    store.config = {"user": args.user, "timezone": args.timezone,
                    "plotly_src": DEFAULT_PLOTLY, "profiles": {}}
    if args.profile:
        _add_profile(store, args.profile, args.org, args.repo, args.title, False)
    store.save()
    log(f"wrote {store.config_path}")
    return 0


def cmd_profile(args) -> int:
    store = Store(resolve_data_dir(args)).require()
    if args.pcmd == "add":
        _add_profile(store, args.name, args.org, args.repo, args.title, args.force)
        store.save()
        log(f"profile {args.name!r} saved in {store.config_path}")
    elif args.pcmd == "remove":
        if args.name not in store.profiles:
            raise SystemExit(f"unknown profile {args.name!r}")
        del store.profiles[args.name]
        store.save()
        log(f"profile {args.name!r} removed from the config; its folder {store.root / args.name} was kept")
    else:
        print(f"data directory: {store.root}")
        for name in store.profiles:
            j = store.journal(name)
            weeks = len(list((j.root / "data" / "weekly").glob("*.json")))
            print(f"{name:20} orgs: {', '.join(j.orgs) or '-':30} repos: {', '.join(j.repos) or '-':30} weeks: {weeks}")
        if not store.profiles:
            print("(no profiles yet)")
    return 0


PRIVATE_WARNING = (
    "This will include activity from PRIVATE repositories (titles, comments, repo names). Reports and "
    "summaries built from it can leak private information if shared.")


def confirm_private(args) -> None:
    """Including private data needs an explicit yes: --confirm-private, or typing yes at a terminal."""
    if getattr(args, "confirm_private", False):
        return
    if sys.stdin.isatty():
        log(PRIVATE_WARNING)
        if input("Type 'yes' to include private activity: ").strip().lower() == "yes":
            return
        raise SystemExit("cancelled: private activity not included")
    raise SystemExit(PRIVATE_WARNING + "\nRefusing without confirmation. Ask the user, and only if they say "
                     "yes, add --confirm-private.")


def visibility_gate(j: "Journal", weeks: list[str], args) -> None:
    """Stop digest/render from touching weeks that include private (or unverified) activity unless confirmed."""
    private, unknown = [], []
    for w in weeks:
        d = j.load_week(w)
        if not d:
            continue
        v = d.get("include_private")
        (private if v is True else unknown if v is None else []).append(w)
    if not (private or unknown):
        return
    if private and not getattr(args, "include_private", False):
        raise SystemExit(f"{len(private)} week(s) include private activity ({', '.join(private[:4])}"
                         f"{', ...' if len(private) > 4 else ''}). Re-collect them public-only with --force, "
                         "or, if the user explicitly wants private content, rerun with --include-private.")
    if unknown and not getattr(args, "include_private", False):
        raise SystemExit(f"{len(unknown)} week(s) were collected before visibility checks existed "
                         f"({', '.join(unknown[:4])}{', ...' if len(unknown) > 4 else ''}) and may include private "
                         "activity. Run `check-visibility --stamp` to verify them, or re-collect with --force.")
    confirm_private(args)


def cmd_check_visibility(args) -> int:
    """Look up every repo in the collected weeks. With --stamp, mark weeks that only touch public repos."""
    gh = GitHub(find_token(), args.transport)
    cache: dict[str, bool] = {}
    for j in select_journals(args, Store(resolve_data_dir(args)).require()):
        weeks = [w for w in resolve_weeks(args, j) if j.week_data(w).exists()]
        stamped = unclear = 0
        private_repos: set[str] = set()
        for w in weeks:
            d = j.load_week(w)
            repos = {e["repo"] for e in d.get("events", [])}
            for key in ("merged", "in_progress", "reviews", "comment_threads", "issues_opened", "issues_closed"):
                repos |= {i["repo"] for i in d.get(key, []) if i.get("repo")}
            bad = {r for r in repos if not repo_is_public(gh, r, cache)}
            private_repos |= bad
            if bad:
                unclear += 1
                log(f"{w}: touches non-public repos: {', '.join(sorted(bad))}")
            elif d.get("include_private") is not False and args.stamp:
                d["include_private"] = False
                j.save_json(j.week_data(w), d)
                stamped += 1
        log(f"{j.name}: checked {len(weeks)} week(s), {len(cache)} repo(s); {len(private_repos)} non-public; "
            f"{unclear} week(s) need re-collecting public-only (--force); {stamped} stamped public-only")
    return 0


def cmd_collect(args) -> int:
    store = Store(resolve_data_dir(args)).require()
    token = find_token()
    gh = GitHub(token, args.transport)
    if args.include_private:
        confirm_private(args)
    if gh.transport == "https" and not token:
        log("warning: no token and no gh CLI; anonymous search is limited to 10 requests/minute")
    for j in select_journals(args, store):
        user = args.user or j.user
        if not user:
            raise SystemExit("no user: set 'user' in config.json or pass --user")
        if len(store.profiles) > 1:
            log(f"profile {j.name}: {', '.join(j.orgs + j.repos) or 'all public activity'}")
        now = dt.datetime.now(j.tz)
        done = 0
        for w in resolve_weeks(args, j):
            since, _ = week_bounds(w)
            if dt.datetime.combine(since, dt.time.min, tzinfo=j.tz) > now:
                log(f"{w}: in the future, skipped")
                continue
            existing = j.load_week(w)
            if existing and not existing.get("partial") and not args.force:
                note = ""
                if existing.get("include_private") is None:
                    note = " [no visibility record: may include private activity, see check-visibility]"
                elif existing.get("include_private") and not args.include_private:
                    note = " [includes private activity; use --force to refetch public-only]"
                log(f"{w}: already collected, skipped (use --force to refetch){note}")
                continue
            log(f"{w}: collecting ...")
            gh.calls = 0
            data = collect_week(gh, user, w, j.orgs, j.repos, j.tz, now, include_private=args.include_private)
            if existing and existing.get("summary") and not args.force:
                data["summary"] = existing["summary"]  # keep a summary written for a partial week
            j.save_json(j.week_data(w), data)
            m = week_metrics(data, j.tz)
            log(f"{w}: {m['prs_merged']} merged, {m['reviews']} reviews, {m['comments']} comments "
                f"({data['api_calls']} API calls){' [partial week]' if data['partial'] else ''}"
                f"{' [includes private]' if args.include_private else ''}")
            done += 1
        log(f"collected {done} week(s)")
    return 0


def cmd_status(args) -> int:
    store = Store(resolve_data_dir(args)).require()
    for j in select_journals(args, store):
        if len(store.profiles) > 1:
            print(f"== profile {j.name} ==")
        print(f"{'week':10} {'dates':15} {'quarter':8} {'data':8} {'summary':8} {'html':5} {'visibility'}")
        for w in resolve_weeks(args, j):
            d = j.load_week(w)
            mon, sun = week_bounds(w)
            data = "partial" if d and d.get("partial") else "yes" if d else "-"
            summ = "yes" if d and d.get("summary") else "-"
            html_ok = "yes" if j.week_report(w).exists() else "-"
            vis = "-" if not d else {True: "INCLUDES PRIVATE", False: "public"}.get(d.get("include_private"), "unverified")
            print(f"{w:10} {mon:%d %b}–{sun:%d %b}  {quarter_of_week(w):8} {data:8} {summ:8} {html_ok:5} {vis}")
        if args.year or args.quarter:
            qs = [args.quarter] if args.quarter else [f"{args.year}-Q{n}" for n in range(1, 5)]
            for q in qs:
                print(f"{q}: summary {'yes' if j.quarter_data(q).exists() else '-'}, "
                      f"html {'yes' if j.quarter_report(q).exists() else '-'}")
            if args.year:
                print(f"{args.year}: summary {'yes' if j.year_data(args.year).exists() else '-'}, "
                      f"html {'yes' if j.year_report(args.year).exists() else '-'}")
    return 0


def cmd_digest(args) -> int:
    j = select_journals(args, Store(resolve_data_dir(args)).require(), many=False)[0]
    visibility_gate(j, weeks_in_year(args.year) if args.year else weeks_in_quarter(args.quarter) if args.quarter
                    else resolve_weeks(args, j), args)
    if args.year:
        sys.stdout.write(digest_year(j, args.year))
    elif args.quarter:
        sys.stdout.write(digest_period(j, weeks_in_quarter(args.quarter), args.quarter))
    else:
        for w in resolve_weeks(args, j):
            sys.stdout.write(digest_week(j, w, full=not args.brief))
            sys.stdout.write("\n")
    return 0


def fix_newlines(o):
    """Turn a literal backslash-n (a common escaping slip when writing JSON by hand) into a real newline."""
    if isinstance(o, str):
        return o.replace("\\r\\n", "\n").replace("\\n", "\n")
    if isinstance(o, list):
        return [fix_newlines(x) for x in o]
    if isinstance(o, dict):
        return {k: fix_newlines(v) for k, v in o.items()}
    return o


def cmd_set_summary(args) -> int:
    j = select_journals(args, Store(resolve_data_dir(args)).require(), many=False)[0]
    s = fix_newlines(json.loads(Path(args.file).read_text() if args.file != "-" else sys.stdin.read()))
    if args.week:
        d = j.load_week(args.week)
        if not d:
            raise SystemExit(f"{args.week} has not been collected")
        errs = validate_summary("week", s, d)
        if errs:
            raise SystemExit("summary rejected:\n- " + "\n- ".join(errs))
        d["summary"] = s
        j.save_json(j.week_data(args.week), d)
        log(f"summary saved to {j.week_data(args.week)}")
    else:
        kind, label = ("quarter", args.quarter) if args.quarter else ("year", args.year)
        errs = validate_summary(kind, s)
        if errs:
            raise SystemExit("summary rejected:\n- " + "\n- ".join(errs))
        path = j.quarter_data(label) if kind == "quarter" else j.year_data(label)
        j.save_json(path, {"schema": SCHEMA, kind: str(label), "summary": s,
                           "written_at": dt.datetime.now(j.tz).isoformat(timespec="seconds")})
        log(f"summary saved to {path}")
    return 0


def render_profile(j: Journal, args) -> list[Path]:
    if args.plotly_src:
        j.config["plotly_src"] = args.plotly_src
    written = []
    visibility_gate(j, weeks_in_year(args.all) if args.all else weeks_in_year(args.year) if args.year
                    else weeks_in_quarter(args.quarter) if args.quarter else resolve_weeks(args, j), args)
    if args.all:
        y = args.all
        weeks = [w for w in weeks_in_year(y) if j.week_data(w).exists()]
        written += [render_week(j, w) for w in weeks]
        for n in range(1, 5):
            q = f"{y}-Q{n}"
            if any(j.week_data(w).exists() for w in weeks_in_quarter(q)):
                written.append(render_period(j, "quarter", q, weeks_in_quarter(q)))
        written.append(render_period(j, "year", str(y), weeks_in_year(y)))
        # re-render weeks so their navigation links to the quarter pages now present
        written += [render_week(j, w) for w in weeks]
    elif args.year:
        written.append(render_period(j, "year", str(args.year), weeks_in_year(args.year)))
    elif args.quarter:
        written.append(render_period(j, "quarter", args.quarter, weeks_in_quarter(args.quarter)))
    else:
        written += [render_week(j, w) for w in resolve_weeks(args, j) if j.week_data(w).exists()]
    written.append(render_index(j))
    written.append(render_about(j))
    return written


def cmd_render(args) -> int:
    store = Store(resolve_data_dir(args)).require()
    if args.plotly_src:
        store.config["plotly_src"] = args.plotly_src
    written = []
    for j in select_journals(args, store):
        written += render_profile(j, args)
    written.append(render_root_index(store))
    written.append(render_root_about(store))
    for p in dict.fromkeys(written):
        log(f"wrote {p}")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)

    data_opt = argparse.ArgumentParser(add_help=False)
    data_opt.add_argument("--data-dir", "-d", metavar="DIR",
                          help=f"data directory (default: $GHJOURNAL_DATA_DIR, else ./{DEFAULT_DATA_DIRNAME} "
                               "in the current git repository)")
    common = argparse.ArgumentParser(add_help=False, parents=[data_opt])
    common.add_argument("--profile", "-p", action="append", metavar="NAME",
                        help="profile to use (repeatable; default: the only profile, or $GHJOURNAL_PROFILE)")
    common.add_argument("--all-profiles", action="store_true", help="use every profile")

    def periods(sp, week=True, quarter=True, year=True):
        g = sp.add_mutually_exclusive_group()
        if week:
            g.add_argument("--week", help="ISO week (2026-W51) or range (2026-W01..2026-W13)")
        if quarter:
            g.add_argument("--quarter", help="quarter, e.g. 2026-Q4")
        if year:
            g.add_argument("--year", type=int, help="ISO year, e.g. 2026")

    def scope(sp):
        sp.add_argument("--org", action="append", default=[], help="GitHub org to include (repeatable)")
        sp.add_argument("--repo", action="append", default=[], help="OWNER/REPO to include (repeatable)")
        sp.add_argument("--title", help="display name for the profile (default: its name)")

    def private_opts(sp, text):
        sp.add_argument("--include-private", action="store_true", help=text)
        sp.add_argument("--confirm-private", action="store_true",
                        help="the user has explicitly confirmed including private activity (never add this on your own)")

    sp = sub.add_parser("init", parents=[data_opt], help="create the data directory and config.json")
    sp.add_argument("--user", required=True, help="your GitHub login")
    sp.add_argument("--timezone", default="UTC", help="IANA timezone for week boundaries, e.g. Europe/Berlin")
    sp.add_argument("--profile", metavar="NAME", help="also create a first profile with this name")
    scope(sp)
    sp.set_defaults(fn=cmd_init)

    sp = sub.add_parser("profile", help="add, list or remove profiles")
    psub = sp.add_subparsers(dest="pcmd", required=True)
    pa = psub.add_parser("add", parents=[data_opt], help="add a profile (a named set of orgs and repos)")
    pa.add_argument("name")
    scope(pa)
    pa.add_argument("--force", action="store_true", help="replace the settings of an existing profile")
    pl = psub.add_parser("list", parents=[data_opt], help="list profiles")
    pr = psub.add_parser("remove", parents=[data_opt], help="remove a profile from the config (keeps its folder)")
    pr.add_argument("name")
    sp.set_defaults(fn=cmd_profile)

    sp = sub.add_parser("collect", parents=[common], help="fetch activity from GitHub")
    periods(sp)
    sp.add_argument("--user", help="override the GitHub login from config.json")
    sp.add_argument("--force", action="store_true", help="refetch weeks already collected")
    sp.add_argument("--transport", choices=["auto", "https", "gh"], default="auto")
    private_opts(sp, "include activity from PRIVATE repositories (default: public activity only)")
    sp.set_defaults(fn=cmd_collect)

    sp = sub.add_parser("check-visibility", parents=[common],
                        help="check which repos in collected weeks are public; --stamp marks public-only weeks")
    periods(sp)
    sp.add_argument("--stamp", action="store_true", help="record include_private=false on weeks that only touch public repos")
    sp.add_argument("--transport", choices=["auto", "https", "gh"], default="auto")
    sp.set_defaults(fn=cmd_check_visibility)

    sp = sub.add_parser("status", parents=[common], help="show coverage")
    periods(sp)
    sp.set_defaults(fn=cmd_status)

    sp = sub.add_parser("digest", parents=[common], help="print compact text for writing summaries")
    periods(sp)
    sp.add_argument("--brief", action="store_true", help="totals only (weeks)")
    private_opts(sp, "allow weeks that include private activity")
    sp.set_defaults(fn=cmd_digest)

    sp = sub.add_parser("set-summary", parents=[common], help="attach a summary JSON (validated)")
    g = sp.add_mutually_exclusive_group(required=True)
    g.add_argument("--week")
    g.add_argument("--quarter")
    g.add_argument("--year", type=int)
    sp.add_argument("--file", required=True, help="summary JSON file, or - for stdin")
    sp.set_defaults(fn=cmd_set_summary)

    sp = sub.add_parser("render", parents=[common], help="build HTML reports")
    periods(sp)
    sp.add_argument("--all", type=int, metavar="YEAR", help="every week, quarter and the year")
    sp.add_argument("--plotly-src", help="override the plotly.js URL or path for this run")
    private_opts(sp, "allow weeks that include private activity")
    sp.set_defaults(fn=cmd_render)

    args = p.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
