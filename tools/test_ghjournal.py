"""
Offline end-to-end test for ghjournal.py.

A fake GitHub API holds a synthetic year of activity for user "me" across
three orgs. The test collects every week of 2026 through the real collector,
checks the numbers, writes summaries, and renders every report.

    python test_ghjournal.py [output_dir]
"""
import datetime as dt
import json
import os
import random
import re
import shutil
import sys
import tempfile
from pathlib import Path
from zoneinfo import ZoneInfo

import ghjournal as gj

TZ = ZoneInfo("Europe/Berlin")
USER = "me"
REPOS = ["acme/payments", "acme/web", "acme/infra", "acme-labs/ml-tools", "opensrc/parser", "other/unrelated"]
PEOPLE = ["dana", "lee", "sam", "priya", "jo", "kim"]
TITLES = ["Fix retry storm in payment client", "Add dry-run flag to CLI", "Cache CI dependencies",
          "Migrate auth to new SDK", "Speed up search indexing", "Remove deprecated endpoints",
          "Add metrics for queue depth", "Harden input validation", "Upgrade to Python 3.13",
          "Document release process", "Fix flaky checkout test", "Add pagination to API"]


def iso(t: dt.datetime) -> str:
    return t.astimezone(dt.timezone.utc).isoformat().replace("+00:00", "Z")


class FakeGitHub:
    def __init__(self, seed=7):
        rnd = random.Random(seed)
        self.calls = 0
        self.private: set[str] = set()   # repos that are private
        self.leaky = False               # True: the is:public qualifier is ignored (tests the second guard)
        self.prs, self.issues, self.reviews, self.comments, self.inline = {}, {}, {}, {}, {}
        start = dt.datetime(2025, 12, 29, tzinfo=TZ)
        n = 0
        for day in range(0, 360):
            base = start + dt.timedelta(days=day)
            weekday = base.weekday()
            busy = 0.25 if weekday >= 5 else 1.0
            season = 0.6 if 200 <= day <= 225 else 1.0  # a summer holiday dip
            for _ in range(rnd.choices([0, 1, 2], [0.45, 0.4, 0.15])[0] if rnd.random() < busy * season else 0):
                n += 1
                repo = rnd.choice(REPOS)
                t0 = base + dt.timedelta(hours=rnd.randint(8, 18))
                key = (repo, n)
                mine = rnd.random() < 0.45
                author = USER if mine else rnd.choice(PEOPLE)
                merged = t0 + dt.timedelta(hours=rnd.randint(2, 96))
                self.prs[key] = {"repo": repo, "number": n, "title": rnd.choice(TITLES), "author": author,
                                 "created": t0, "merged": merged if rnd.random() < 0.85 else None,
                                 "additions": rnd.randint(5, 900), "deletions": rnd.randint(0, 400),
                                 "files": rnd.randint(1, 20),
                                 "body": f"<!-- tmpl -->\nThis change improves {repo.split('/')[1]} reliability.\n\nFixes #{n + 1000}"}
                if not mine and rnd.random() < 0.7:
                    self.reviews[key] = [{"user": {"login": USER}, "state": rnd.choice(["APPROVED", "COMMENTED", "CHANGES_REQUESTED"]),
                                          "submitted_at": iso(t0 + dt.timedelta(hours=rnd.randint(1, 30))), "body": "Looks good, one nit."}]
                    self.reviews[key].append({"user": {"login": author}, "state": "COMMENTED", "submitted_at": iso(t0), "body": ""})
                if rnd.random() < 0.6:
                    self.comments[key] = [{"user": {"login": rnd.choice([USER, USER, author])},
                                           "created_at": iso(t0 + dt.timedelta(hours=rnd.randint(1, 60))),
                                           "body": "Thanks! I think we should also handle the timeout case."}
                                          for _ in range(rnd.randint(1, 5))]
                if not mine and rnd.random() < 0.4:
                    self.inline[key] = [{"user": {"login": USER}, "created_at": iso(t0 + dt.timedelta(hours=rnd.randint(1, 30))),
                                         "body": "Could this be a constant?"} for _ in range(rnd.randint(1, 4))]
            if rnd.random() < 0.3 * busy:
                n += 1
                repo = rnd.choice(REPOS)
                t0 = base + dt.timedelta(hours=rnd.randint(8, 18))
                key = (repo, n)
                self.issues[key] = {"repo": repo, "number": n, "title": "Flaky test in " + repo.split("/")[1],
                                    "author": rnd.choice([USER, *PEOPLE]), "created": t0,
                                    "assignee": USER if rnd.random() < 0.5 else None,
                                    "closed": t0 + dt.timedelta(days=rnd.randint(1, 10)) if rnd.random() < 0.6 else None}
                if rnd.random() < 0.7:
                    self.comments[key] = [{"user": {"login": USER}, "created_at": iso(t0 + dt.timedelta(hours=rnd.randint(1, 48))),
                                           "body": "I can reproduce this locally; looking into it."}]

    # --- API surface used by the collector ---
    def search_issues(self, q):
        self.calls += 1
        m = re.search(r"(merged|updated|created|closed):(\S+)\.\.(\S+)", q)
        field, a, b = m[1], gj.parse_ts(m[2]), gj.parse_ts(m[3])
        scope = re.search(r"(org|repo):(\S+)", q)
        within = lambda t: t is not None and a <= t <= b  # noqa: E731

        def scoped(repo):
            if not scope:
                return True
            return repo.split("/")[0] == scope[2] if scope[1] == "org" else repo == scope[2]

        out = []
        if q.startswith("is:pr author:me merged:"):
            out = [self._item(k, p, True) for k, p in self.prs.items() if p["author"] == USER and within(p["merged"])]
        elif q.startswith("is:pr is:open author:me"):
            out = [self._item(k, p, True) for k, p in self.prs.items() if p["author"] == USER and p["merged"] is None
                   and p["created"] <= b and p["created"] >= a - dt.timedelta(days=21)]
        elif q.startswith("is:pr reviewed-by:me"):
            out = [self._item(k, p, True) for k, p in self.prs.items() if k in self.reviews
                   and any(within(gj.parse_ts(r["submitted_at"])) for r in self.reviews[k])]
        elif q.startswith("commenter:me"):
            for k in set(self.comments) | set(self.inline):
                ts = [gj.parse_ts(c["created_at"]) for c in self.comments.get(k, []) + self.inline.get(k, [])
                      if c["user"]["login"] == USER]
                if any(within(t) for t in ts):
                    out.append(self._item(k, self.prs[k], True) if k in self.prs else self._item(k, self.issues[k], False))
        elif q.startswith("is:issue author:me created:"):
            out = [self._item(k, i, False) for k, i in self.issues.items() if i["author"] == USER and within(i["created"])]
        elif q.startswith("is:issue assignee:me closed:"):
            out = [self._item(k, i, False) for k, i in self.issues.items() if i["assignee"] == USER and within(i["closed"])]
        else:
            raise AssertionError(q)
        hide = "is:public" in q and not self.leaky
        return [o for o in out if scoped(o["_repo"]) and not (hide and o["_repo"] in self.private)]

    def _item(self, key, p, is_pr):
        repo, n = key
        kind = "pull" if is_pr else "issues"
        item = {"_repo": repo, "number": n, "title": p["title"], "html_url": f"https://github.com/{repo}/{kind}/{n}",
                "repository_url": f"https://api.github.com/repos/{repo}", "user": {"login": p["author"]},
                "created_at": iso(p["created"]), "state": "open", "labels": [], "body": "Steps to reproduce..."}
        if is_pr:
            item["pull_request"] = {}
            item["draft"] = False
        elif p.get("closed"):
            item["closed_at"] = iso(p["closed"])
            item["state"] = "closed"
        return item

    def get(self, path, params=None):
        self.calls += 1
        r = re.match(r"/repos/([^/]+/[^/]+)$", path)
        if r:
            return {"private": r[1] in self.private, "visibility": "private" if r[1] in self.private else "public"}
        m = re.match(r"/repos/([^/]+/[^/]+)/pulls/(\d+)$", path)
        p = self.prs[(m[1], int(m[2]))]
        return {"additions": p["additions"], "deletions": p["deletions"], "changed_files": p["files"],
                "body": p["body"], "created_at": iso(p["created"]), "merged_at": iso(p["merged"]) if p["merged"] else None}

    def paged(self, path, params=None):
        self.calls += 1
        m = re.match(r"/repos/([^/]+/[^/]+)/(pulls|issues)/(\d+)/(reviews|comments)$", path)
        key = (m[1], int(m[3]))
        if m[4] == "reviews":
            return self.reviews.get(key, [])
        return (self.inline if m[2] == "pulls" else self.comments).get(key, [])


def main():
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(tempfile.mkdtemp())
    if out.exists():
        shutil.rmtree(out)
    gj.main(["init", "-d", str(out), "--user", USER, "--timezone", "Europe/Berlin", "--profile", "acme",
             "--org", "acme", "--org", "acme-labs", "--org", "opensrc"])
    store = gj.Store(out)
    j = store.journal("acme")
    pj = out / "acme"  # the profile's folder inside the data directory
    assert j.orgs == ["acme", "acme-labs", "opensrc"] and j.user == USER and j.root == pj.resolve()
    # data directory resolution and a missing data directory
    os.environ["GHJOURNAL_DATA_DIR"] = str(out)
    assert gj.default_data_dir() == out
    del os.environ["GHJOURNAL_DATA_DIR"]
    try:
        gj.main(["status", "-d", str(out / "nope")])
        raise AssertionError("status on a missing data directory must fail")
    except SystemExit as e:
        assert "no ghjournal data directory" in str(e)

    # calendar rules
    assert len(gj.weeks_in_year(2026)) == 53
    assert gj.week_bounds("2026-W01")[0] == dt.date(2025, 12, 29)
    assert gj.quarter_of_week("2026-W53") == "2026-Q4"
    assert gj.quarter_of_week("2026-W14") == "2026-Q2"  # Thu 2 Apr
    assert sum(len(gj.weeks_in_quarter(f"2026-Q{n}")) for n in range(1, 5)) == 53

    fake = FakeGitHub()
    now = dt.datetime(2026, 12, 21, 9, 40, tzinfo=TZ)  # Monday of W52
    for w in gj.weeks_in_year(2026):
        if dt.datetime.combine(gj.week_bounds(w)[0], dt.time.min, tzinfo=TZ) > now:
            continue
        d = gj.collect_week(fake, USER, w, j.orgs, j.repos, j.tz, now)
        j.save_json(j.week_data(w), d)

    w51 = j.load_week("2026-W51")
    assert not w51["partial"] and j.load_week("2026-W52")["partial"]
    all_weeks = [j.load_week(w) for w in gj.weeks_in_year(2026) if j.week_data(w).exists()]
    repos_seen = {x["repo"] for d in all_weeks for k in ("merged", "reviews", "comment_threads") for x in d[k]}
    assert "other/unrelated" not in repos_seen, "repos outside the configured orgs must be excluded"
    assert {"acme/payments", "acme-labs/ml-tools", "opensrc/parser"} <= repos_seen

    # every recorded comment/review is by the user and inside its week
    for d in all_weeks:
        a = dt.datetime.combine(dt.date.fromisoformat(d["since"]), dt.time.min, tzinfo=TZ)
        b = dt.datetime.combine(dt.date.fromisoformat(d["until"]), dt.time(23, 59, 59), tzinfo=TZ)
        for e in d["events"]:
            assert a <= gj.parse_ts(e["ts"]) <= b, (d["week"], e)
    tot = gj.sum_metrics([gj.week_metrics(d, TZ) for d in all_weeks])
    assert tot["comments"] > 50 and tot["reviews"] > 50 and tot["prs_merged"] > 50, tot

    # closing refs are fully qualified
    some = next(p for d in all_weeks for p in d["merged"] if p["closes"])
    assert all("/" in c for c in some["closes"])

    # summaries: validation rejects bad input
    bad = {"headline": "x", "highlights": [], "impact": {"https://example.com/nope": "x"}}
    errs = gj.validate_summary("week", bad, w51)
    assert any("highlights" in e for e in errs) and any("not a merged PR" in e for e in errs)

    # write summaries for every collected week, the quarters and the year
    for d in all_weeks:
        m = gj.week_metrics(d, TZ)
        s = {"headline": f"Shipped {m['prs_merged']} PRs and stayed active in {m['threads']} discussions",
             "highlights": [f"Merged “{p['title']}” in {p['repo']}" for p in d["merged"][:3]] or ["Focused on reviews and support"],
             "impact": {p["url"]: "Reduces failed payments during partner outages." for p in d["merged"][:2]},
             "engagement": f"Reviewed {m['prs_reviewed']} PRs for {m['people']} colleagues and commented in {m['threads']} threads.",
             "themes": ["reliability", "developer experience"]}
        assert not gj.validate_summary("week", s, d), gj.validate_summary("week", s, d)
        d["summary"] = s
        j.save_json(j.week_data(d["week"]), d)
    for n in range(1, 5):
        q = f"2026-Q{n}"
        s = {"headline": f"Q{n}: reliability work across payments and infra",
             "narrative": "A steady quarter focused on making payments resilient.\n\nReview load grew as the team expanded.",
             "accomplishments": [{"title": "Cut payment retry failures", "detail": "Retries now back off with jitter.",
                                  "links": ["https://github.com/acme/payments/pull/1"]}],
             "themes": ["reliability"], "engagement": "Most active reviewer on acme/payments.",
             "growth": ["Took on design reviews for the auth migration"]}
        assert not gj.validate_summary("quarter", s)
        Path(out / "q.json").write_text(json.dumps(s))
        gj.main(["set-summary", "-d", str(out), "-p", "acme", "--quarter", q, "--file", str(out / "q.json")])
    ys = {"headline": "2026: from fixing outages to preventing them",
          "narrative": "Over 2026 the focus shifted from firefighting to prevention.",
          "accomplishments": [{"title": "Payments reliability program", "detail": "Retry, timeout and alerting work."}],
          "quarters": {"Q1": "Stabilised payments", "Q2": "Auth migration", "Q3": "Holiday dip, infra cleanup", "Q4": "Scaling reviews"},
          "themes": ["reliability", "mentoring"]}
    Path(out / "y.json").write_text(json.dumps(ys))
    gj.main(["set-summary", "-d", str(out), "-p", "acme", "--year", "2026", "--file", str(out / "y.json")])
    (out / "q.json").unlink()
    (out / "y.json").unlink()

    # digests are compact and complete
    dq = gj.digest_period(j, gj.weeks_in_quarter("2026-Q4"), "2026-Q4")
    assert "WEEK BY WEEK" in dq and "2026-W51" in dq and "headline: Shipped" in dq
    dw = gj.digest_week(j, "2026-W51")
    assert "COMMENT THREADS" in dw and "said:" in dw

    plotly = sys.argv[2] if len(sys.argv) > 2 else None
    args = ["render", "-d", str(out), "--all", "2026"] + (["--plotly-src", plotly] if plotly else [])
    gj.main(args)  # one profile: chosen automatically
    html_files = list(pj.rglob("*.html"))
    assert len(html_files) == 52 + 4 + 1 + 1 + 1, len(html_files)  # weeks W01-W52, 4 quarters, year, reports/index.html, reports/about.html
    idx = (pj / "reports/index.html").read_text()
    assert "2026 in review" in idx and 'href="yearly/2026.html"' in idx and "c-overview" in idx
    assert "Recent weeks" in idx and idx.count('href="weekly/2026-W') == 5 and 'href="weekly/2026-W51.html"' in idx
    assert 'href="weekly/2026-W47.html"' not in idx and "quarterly/2026-Q4.html" not in idx
    assert idx.count("<table") == 1 and 'id="filter"' not in idx  # only the recent weeks table
    assert gj.fix_newlines({"a": ["x\\ny", "p\\n\\nq"]}) == {"a": ["x\ny", "p\n\nq"]}
    assert 'href="../index.html"' in (pj / "reports/weekly/2026-W51.html").read_text()  # "All reports"
    assert 'href="../../index.html"' in idx  # "All profiles" -> <data dir>/index.html
    # every page links to the About page, and the About page exists in the right place
    assert (pj / "reports/about.html").exists() and (out / "about.html").exists()
    for rel_, href in (("reports/index.html", "about.html"), ("reports/weekly/2026-W51.html", "../about.html"),
                       ("reports/quarterly/2026-Q4.html", "../about.html"), ("reports/yearly/2026.html", "../about.html"),
                       ("../index.html", "about.html")):
        assert f'href="{href}"' in (pj / rel_).read_text(), rel_
    assert "How this report is calculated" in (pj / "reports/about.html").read_text()
    assert "Made with github-work-journal" in (pj / "reports/index.html").read_text()  # header credit link
    page = (pj / "reports/weekly/2026-W51.html").read_text()
    assert "Reduces failed payments" in page and "@" not in re.sub(r"<(script|style).*?</\1>", "", page, flags=re.S)
    assert "acme · Weekly report" in page
    root = (out / "index.html").read_text()
    assert "acme/reports/index.html" in root and "2026 in review" in root
    assert not (out / "data").exists() and not (out / "reports").exists(), "data must live inside profile folders"

    # a second profile has its own scope, data and reports; choosing is explicit
    gj.main(["profile", "add", "side", "-d", str(out), "--repo", "opensrc/parser", "--title", "Side project"])
    side = gj.Store(out).journal("side")
    assert side.repos == ["opensrc/parser"] and side.orgs == [] and side.title == "Side project"
    for w in ("2026-W50", "2026-W51"):
        side.save_json(side.week_data(w), gj.collect_week(fake, USER, w, side.orgs, side.repos, side.tz, now))
    for cmd in (["status"], ["render", "--week", "2026-W51"]):
        try:
            gj.main(cmd + ["-d", str(out)])
            raise AssertionError("must ask which profile to use")
        except SystemExit as e:
            assert "several profiles" in str(e), e
    gj.main(["render", "-d", str(out), "--all-profiles", "--week", "2026-W50..2026-W51"])
    assert (out / "side/reports/weekly/2026-W51.html").exists() and (out / "side/reports/index.html").exists()
    side_repos = {x["repo"] for w in ("2026-W50", "2026-W51") for k in ("merged", "reviews", "comment_threads")
                  for x in side.load_week(w)[k]}
    assert side_repos <= {"opensrc/parser"}, side_repos
    assert not (out / "acme/reports/weekly/2026-W50.html").read_text() == (out / "side/reports/weekly/2026-W50.html").read_text()
    root = (out / "index.html").read_text()
    assert "acme/reports/index.html" in root and "side/reports/index.html" in root and "Side project" in root
    assert "Side project" in (out / "side/reports/index.html").read_text()
    gj.main(["profile", "remove", "side", "-d", str(out)])
    assert "side" not in gj.Store(out).profiles and (out / "side").exists()
    gj.main(["render", "-d", str(out), "--week", "2026-W51"])  # back to one profile

    # built-in look by default; `custom_css` inlines a user file (relative to the data directory)
    assert "--brand-test" not in page
    cfg = json.loads((out / "config.json").read_text())
    (out / "themes").mkdir()
    (out / "themes" / "mine.css").write_text(":root{--accent:#123456;--brand-test:1}\n")
    (out / "config.json").write_text(json.dumps({**cfg, "custom_css": "themes/mine.css"}))
    gj.main(["render", "-d", str(out), "--week", "2026-W51"])
    styled = (pj / "reports/weekly/2026-W51.html").read_text()
    assert "--brand-test:1" in styled and styled.index("--brand-test") > styled.index("--accent:#257de0")
    assert "--brand-test:1" in (out / "index.html").read_text()  # root index is styled too
    (out / "config.json").write_text(json.dumps({**cfg, "custom_css": "themes/missing.css"}))
    try:
        gj.main(["render", "-d", str(out), "--week", "2026-W51"])
        raise AssertionError("a missing custom_css file must be reported")
    except SystemExit as e:
        assert "custom_css file not found" in str(e)
    (out / "config.json").write_text(json.dumps(cfg))

    # --- privacy: public-only by default, private only with an explicit confirmation ---
    import io
    has_payments = lambda d: any(i["repo"] == "acme/payments" for k in ("merged", "reviews", "comment_threads") for i in d[k])  # noqa: E731
    wk = next(d["week"] for d in all_weeks if has_payments(d))
    orig = j.load_week(wk)
    assert orig["include_private"] is False and "is:public" not in json.dumps(orig)
    fake.private = {"acme/payments"}
    repos_of = lambda d: {i["repo"] for k in ("merged", "in_progress", "reviews", "comment_threads", "issues_opened", "issues_closed") for i in d[k]}  # noqa: E731
    pub = gj.collect_week(fake, USER, wk, j.orgs, j.repos, j.tz, now)
    assert "acme/payments" not in repos_of(pub) and pub["include_private"] is False
    fake.leaky = True  # the search qualifier is ignored: the per-repo check must still drop private items
    leaked = gj.collect_week(fake, USER, wk, j.orgs, j.repos, j.tz, now)
    assert "acme/payments" not in repos_of(leaked) and leaked["private_items_dropped"] > 0
    fake.leaky = False
    both = gj.collect_week(fake, USER, wk, j.orgs, j.repos, j.tz, now, include_private=True)
    assert "acme/payments" in repos_of(both) and both["include_private"] is True

    # digest and render refuse private weeks without --include-private, and that flag needs a confirmation
    j.save_json(j.week_data(wk), both)
    for cmd in (["digest", "--week", wk], ["render", "--week", wk]):
        try:
            gj.main(cmd + ["-d", str(out)])
            raise AssertionError("private week must be refused")
        except SystemExit as e:
            assert "include private activity" in str(e), e
    old_stdin, gj.sys.stdin = gj.sys.stdin, io.StringIO("")
    try:
        gj.main(["digest", "--week", wk, "-d", str(out), "--include-private"])
        raise AssertionError("--include-private alone must not be enough without a terminal")
    except SystemExit as e:
        assert "Refusing without confirmation" in str(e), e
    finally:
        gj.sys.stdin = old_stdin
    gj.main(["render", "--week", wk, "-d", str(out), "--include-private", "--confirm-private"])
    assert "INCLUDES PRIVATE ACTIVITY" in (pj / f"reports/weekly/{wk}.html").read_text()
    assert "INCLUDES PRIVATE ACTIVITY" in (pj / "reports/index.html").read_text()
    # status shows it; collecting with --include-private also needs the confirmation
    try:
        old_stdin, gj.sys.stdin = gj.sys.stdin, io.StringIO("")
        gj.main(["collect", "--week", wk, "-d", str(out), "--include-private"])
        raise AssertionError("collect --include-private must need confirmation")
    except SystemExit as e:
        assert "Refusing without confirmation" in str(e), e
    finally:
        gj.sys.stdin = old_stdin

    # weeks with no visibility record are blocked until verified; check-visibility finds the private repo
    unknown = {k: v for k, v in orig.items() if k != "include_private"}
    j.save_json(j.week_data(wk), unknown)
    try:
        gj.main(["digest", "--week", wk, "-d", str(out)])
        raise AssertionError("unverified week must be refused")
    except SystemExit as e:
        assert "check-visibility" in str(e), e
    real_github, gj.GitHub = gj.GitHub, lambda *a, **k: fake
    try:
        gj.main(["check-visibility", "--week", wk, "-d", str(out), "--stamp"])
        assert j.load_week(wk).get("include_private") is None, "a week touching a private repo must not be stamped"
        fake.private = set()
        gj.main(["check-visibility", "--week", wk, "-d", str(out), "--stamp"])
    finally:
        gj.GitHub = real_github
    assert j.load_week(wk)["include_private"] is False
    gj.main(["digest", "--week", wk, "-d", str(out), "--brief"])
    j.save_json(j.week_data(wk), orig)
    gj.main(["render", "--week", wk, "-d", str(out)])
    print(f"ALL TESTS PASSED  ({len(all_weeks)} weeks, {fake.calls} fake API calls) -> {out}")


if __name__ == "__main__":
    main()
