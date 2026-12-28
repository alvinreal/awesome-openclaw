#!/usr/bin/env python3
"""Gate listing pull requests on a repository star before automated review.

Checks whether a listing PR author (PR touching README.md) has starred
alvinreal/awesome-openclaw using the author's public starred list (newest
first), which scales to repositories of any star count.

- Not starred: applies `missing-star` and posts one idempotent comment.
- Starred (`watch` event, PR update, or sweep): removes `missing-star` and
  updates the bot comment to a thank-you so automated review picks up the PR.
- Maintainers can always bypass by adding `maintainer-override` or merging
  directly; `missing-star` is not a required status check.

Usage:
    python3 scripts/star_check.py                   # handle GitHub Actions event
    python3 scripts/star_check.py --starred LOGIN   # exit 0 if LOGIN starred
    python3 scripts/star_check.py --dry-run         # print planned actions only
"""

from __future__ import annotations

import argparse
import functools
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

REPO = os.environ.get("GITHUB_REPOSITORY", "alvinreal/awesome-openclaw")
API_BASE = "https://api.github.com"
LABEL = "missing-star"
MARKER = "<!-- awesome-openclaw:star-check -->"
BOT_LOGINS = {"github-actions[bot]"}
EXEMPT_AUTHORS = {"alvinreal", "alvinunreal", "tonyzedginidze"}
SKIP_LABELS = {
    "maintainer-override",
    "skip-star-check",
    "agent:rejected",
    "stale",
}
REQUIRED_FILE = "README.md"
MAX_STAR_PAGES = 15
SMALL_REPO_STAR_LIMIT = 1500
RECENT_SWEEP_HOURS = 48

LOGIN_RE = re.compile(r"^[A-Za-z0-9](?:-?[A-Za-z0-9]){0,38}$")


def seg(value: object) -> str:
    return urllib.parse.quote(str(value), safe="")


def api(
    method: str,
    path: str,
    payload: dict[str, Any] | None = None,
    *,
    allow_404: bool = False,
) -> tuple[Any, str | None]:
    token = os.environ.get("GITHUB_TOKEN", "")
    url = f"{API_BASE}/{path.lstrip('/')}"
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": f"{REPO}-star-check",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"

    attempts = 3 if method == "GET" else 2
    for attempt in range(attempts):
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                raw = resp.read().decode("utf-8")
                return (json.loads(raw) if raw else None), None
        except urllib.error.HTTPError as exc:
            if allow_404 and exc.code == 404:
                return None, None
            body = exc.read().decode("utf-8", errors="replace")[:300]
            transient = exc.code in {429, 500, 502, 503, 504}
            if transient and attempt + 1 < attempts:
                time.sleep(2 ** (attempt + 1))
                continue
            return None, f"HTTP {exc.code}: {body}"
        except (urllib.error.URLError, TimeoutError) as exc:
            if attempt + 1 < attempts:
                time.sleep(2 ** (attempt + 1))
                continue
            return None, str(exc)
    return None, "request failed"


@functools.cache
def repo_meta() -> dict[str, Any] | None:
    data, err = api("GET", f"repos/{REPO}")
    if err or not isinstance(data, dict):
        print(f"warning: could not read repo metadata for {REPO} ({err})", file=sys.stderr)
        return None
    return data


def repo_id() -> int | None:
    meta = repo_meta()
    return meta.get("id") if meta else None


@functools.cache
def small_repo_stargazers() -> frozenset[str] | None:
    """Fetch all stargazers in one cached pass when repo has <= SMALL_REPO_STAR_LIMIT stars."""
    meta = repo_meta()
    if not meta:
        return None
    count = meta.get("stargazers_count")
    if not isinstance(count, int) or count > SMALL_REPO_STAR_LIMIT:
        return None
    names: set[str] = set()
    max_pages = (SMALL_REPO_STAR_LIMIT // 100) + 2
    for page in range(1, max_pages + 1):
        batch, err = api("GET", f"repos/{REPO}/stargazers?per_page=100&page={page}")
        if err or not isinstance(batch, list):
            print(f"warning: could not read repo stargazers ({err}); falling back to per-user stars", file=sys.stderr)
            return None
        for user in batch:
            if isinstance(user, dict) and user.get("login"):
                names.add(user["login"].lower())
        if len(batch) < 100:
            return frozenset(names)
    return None


@functools.cache
def has_starred(login: str) -> bool | None:
    """Return True if login starred REPO, False if not found, None on API error.

    Uses the cached repo stargazer set for small repos (<= 1,500 stars) and
    falls back to the user's public starred list newest-first for larger repos.
    """
    if not LOGIN_RE.fullmatch(login):
        print(f"warning: ignoring invalid GitHub login {login!r}", file=sys.stderr)
        return None
    stargazers = small_repo_stargazers()
    if stargazers is not None:
        return login.lower() in stargazers
    target_id = repo_id()
    target_name = REPO.lower()
    for page in range(1, MAX_STAR_PAGES + 1):
        starred, err = api(
            "GET",
            f"users/{seg(login)}/starred?sort=created&direction=desc&per_page=100&page={page}",
        )
        if err or not isinstance(starred, list):
            print(f"warning: could not read stars for @{login} ({err})", file=sys.stderr)
            return None
        for repo in starred:
            if not isinstance(repo, dict):
                continue
            if target_id is not None and repo.get("id") == target_id:
                return True
            if (repo.get("full_name") or "").lower() == target_name:
                return True
        if len(starred) < 100:
            return False
    return False


def labels_of(pr: dict[str, Any]) -> set[str]:
    return {
        label["name"]
        for label in (pr.get("labels") or [])
        if isinstance(label, dict) and label.get("name")
    }


def is_exempt_author(pr: dict[str, Any]) -> bool:
    user = pr.get("user") or {}
    login = (user.get("login") or "").lower()
    if not login or login in EXEMPT_AUTHORS or login.endswith("[bot]"):
        return True
    if user.get("type") == "Bot":
        return True
    return False


def touches_required_file(number: int) -> bool | None:
    page = 1
    while True:
        files, err = api("GET", f"repos/{REPO}/pulls/{seg(number)}/files?per_page=100&page={page}")
        if err or not isinstance(files, list):
            print(f"warning: #{number}: could not list PR files ({err})", file=sys.stderr)
            return None
        if any(f.get("filename") == REQUIRED_FILE for f in files if isinstance(f, dict)):
            return True
        if len(files) < 100:
            return False
        page += 1


def ask_body(login: str, *, approved: bool = False) -> str:
    if approved:
        gate = "Starring is a lightweight gate before an approved listing PR is merged"
        next_step = "your PR will be ready to merge."
    else:
        gate = "Starring is a lightweight gate for listing PRs to enter our automated review queue"
        next_step = "your PR will continue through review."
    return "\n".join(
        [
            MARKER,
            f"Thanks for the submission, @{login}!",
            "",
            f"It looks like you haven't starred this repository yet. {gate} — "
            "inclusion itself is always judged strictly on merit and the "
            "curation rules in `CONTRIBUTING.md`, and stars help more people "
            "discover the list (and the projects on it).",
            "",
            f"You can star it at the top of https://github.com/{REPO}, or from a terminal:",
            "",
            "```bash",
            f"gh api -X PUT /user/starred/{REPO}",
            "```",
            "",
            f"Once you do, the `{LABEL}` label will be removed automatically "
            f"and {next_step} If you already starred and this bot missed it — "
            "or if you'd prefer manual maintainer review without starring — "
            "leave a comment and a maintainer will sort it out.",
        ]
    )


def thanks_body(login: str, *, approved: bool = False) -> str:
    ready = "your PR is ready to merge." if approved else "your PR is ready for review."
    return "\n".join(
        [
            MARKER,
            f"Thank you for the star, @{login}! The `{LABEL}` label has been "
            f"removed and {ready}",
        ]
    )


def find_our_comment(number: int) -> dict[str, Any] | None:
    page = 1
    while True:
        comments, err = api(
            "GET",
            f"repos/{REPO}/issues/{seg(number)}/comments?per_page=100&page={page}",
        )
        if err or not isinstance(comments, list):
            print(f"warning: #{number}: could not read comments ({err})", file=sys.stderr)
            return None
        for comment in comments:
            if not isinstance(comment, dict):
                continue
            author = ((comment.get("user") or {}).get("login") or "").lower()
            body = comment.get("body") or ""
            if author in BOT_LOGINS and MARKER in body:
                return comment
        if len(comments) < 100:
            return None
        page += 1


def upsert_comment(number: int, body: str, *, create: bool, dry_run: bool) -> None:
    existing = find_our_comment(number)
    if existing:
        if existing.get("body") == body:
            return
        print(f"  #{number}: updating comment {existing['id']}")
        if not dry_run:
            _, err = api(
                "PATCH",
                f"repos/{REPO}/issues/comments/{seg(existing['id'])}",
                {"body": body},
            )
            if err:
                print(f"warning: #{number}: failed to update comment ({err})", file=sys.stderr)
            else:
                time.sleep(1.0)
    elif create:
        print(f"  #{number}: posting star-check comment")
        if not dry_run:
            _, err = api(
                "POST",
                f"repos/{REPO}/issues/{seg(number)}/comments",
                {"body": body},
            )
            if err:
                print(f"warning: #{number}: failed to post comment ({err})", file=sys.stderr)
            else:
                time.sleep(1.0)


def flag_pr(pr: dict[str, Any], *, dry_run: bool) -> None:
    number = pr["number"]
    login = pr["user"]["login"]
    existing_labels = labels_of(pr)
    approved = "agent:approved" in existing_labels
    if LABEL not in existing_labels:
        print(f"  #{number}: @{login} has not starred; adding label `{LABEL}`")
        if not dry_run:
            _, err = api("POST", f"repos/{REPO}/issues/{seg(number)}/labels", {"labels": [LABEL]})
            if err:
                print(f"warning: #{number}: failed to add label ({err})", file=sys.stderr)
    else:
        print(f"  #{number}: @{login} still missing star (`{LABEL}` already set)")
    upsert_comment(number, ask_body(login, approved=approved), create=True, dry_run=dry_run)


def clear_pr(pr: dict[str, Any], *, dry_run: bool) -> None:
    number = pr["number"]
    login = pr["user"]["login"]
    existing_labels = labels_of(pr)
    approved = "agent:approved" in existing_labels
    if LABEL in existing_labels:
        print(f"  #{number}: @{login} has starred; removing label `{LABEL}`")
        if not dry_run:
            _, err = api(
                "DELETE",
                f"repos/{REPO}/issues/{seg(number)}/labels/{seg(LABEL)}",
                allow_404=True,
            )
            if err:
                print(f"warning: #{number}: failed to remove label ({err})", file=sys.stderr)
    upsert_comment(number, thanks_body(login, approved=approved), create=False, dry_run=dry_run)


def open_prs() -> list[dict[str, Any]]:
    prs: list[dict[str, Any]] = []
    page = 1
    while True:
        batch, err = api("GET", f"repos/{REPO}/pulls?state=open&per_page=100&page={page}")
        if err or not isinstance(batch, list):
            print(f"warning: could not list open PRs ({err})", file=sys.stderr)
            return prs
        prs.extend(batch)
        if len(batch) < 100:
            return prs
        page += 1


def is_recent(pr: dict[str, Any], hours: int) -> bool:
    created = pr.get("created_at")
    if not created:
        return False
    try:
        dt = datetime.fromisoformat(created.replace("Z", "+00:00"))
    except ValueError:
        return False
    return datetime.now(timezone.utc) - dt <= timedelta(hours=hours)


def check_pr(pr: dict[str, Any], *, dry_run: bool) -> None:
    number = pr["number"]
    if pr.get("state") != "open":
        return
    if pr.get("draft"):
        print(f"  #{number}: draft PR, skipping")
        return
    if is_exempt_author(pr):
        print(f"  #{number}: exempt author, skipping")
        return

    login = pr["user"]["login"]
    existing_labels = labels_of(pr)

    if LABEL in existing_labels:
        if "maintainer-override" in existing_labels or "skip-star-check" in existing_labels:
            print(f"  #{number}: override label present, leaving alone")
            return
        starred = has_starred(login)
        if starred is True:
            clear_pr(pr, dry_run=dry_run)
        elif starred is False:
            flag_pr(pr, dry_run=dry_run)
        else:
            print(f"  #{number}: star status unknown due to API error, skipping")
        return

    if existing_labels & SKIP_LABELS:
        print(f"  #{number}: skip label present ({sorted(existing_labels & SKIP_LABELS)}), skipping")
        return

    touches = touches_required_file(number)
    if touches is not True:
        print(f"  #{number}: does not touch {REQUIRED_FILE} (or file lookup failed), skipping")
        return

    starred = has_starred(login)
    if starred is True:
        print(f"  #{number}: @{login} has starred")
        clear_pr(pr, dry_run=dry_run)
    elif starred is False:
        flag_pr(pr, dry_run=dry_run)
    else:
        print(f"  #{number}: star status unknown due to API error, skipping")


def on_star(login: str, *, dry_run: bool) -> None:
    if not login:
        return
    matching = [
        pr
        for pr in open_prs()
        if ((pr.get("user") or {}).get("login") or "").lower() == login.lower()
    ]
    if not matching:
        print(f"  @{login} starred; no open PRs authored by them")
        return
    for pr in matching:
        if LABEL in labels_of(pr) or find_our_comment(pr["number"]) is not None:
            clear_pr(pr, dry_run=dry_run)
        else:
            print(f"  #{pr['number']}: @{login} starred; PR was not flagged")


def sweep(*, check_all_open: bool, dry_run: bool) -> None:
    for pr in open_prs():
        existing_labels = labels_of(pr)
        if LABEL in existing_labels:
            check_pr(pr, dry_run=dry_run)
        elif check_all_open or is_recent(pr, RECENT_SWEEP_HOURS):
            check_pr(pr, dry_run=dry_run)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--starred", metavar="LOGIN", help="exit 0 if LOGIN has starred REPO")
    parser.add_argument("--dry-run", action="store_true", help="log actions without writing")
    parser.add_argument(
        "--check-all-open",
        action="store_true",
        help="when sweeping, also check open unreviewed PRs without missing-star",
    )
    args = parser.parse_args()

    if args.starred:
        return 0 if has_starred(args.starred) is True else 1

    event_name = os.environ.get("GITHUB_EVENT_NAME", "")
    event_path = os.environ.get("GITHUB_EVENT_PATH")
    event = (
        json.loads(Path(event_path).read_text(encoding="utf-8"))
        if event_path and Path(event_path).is_file()
        else {}
    )
    check_all = args.check_all_open or os.environ.get("CHECK_ALL_OPEN", "").lower() == "true"

    print(f"star_check: repo={REPO} event={event_name or 'manual'} dry_run={args.dry_run}")

    if event_name == "watch":
        sender = (event.get("sender") or {}).get("login") or ""
        on_star(sender, dry_run=args.dry_run)
    elif event_name == "pull_request_target":
        pr = event.get("pull_request")
        if isinstance(pr, dict):
            check_pr(pr, dry_run=args.dry_run)
    else:
        sweep(check_all_open=check_all, dry_run=args.dry_run)
    return 0


if __name__ == "__main__":
    sys.exit(main())
