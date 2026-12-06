"""Is there a newer SpecStrike? Asks GitHub Releases of the public repo, at most every few hours.

The repo is `RELEASES_REPO`; the SPECSTRIKE_RELEASES_REPO environment variable overrides it with
`owner/name`. Nothing is downloaded or installed; the app only shows a link to the release.
"""
from __future__ import annotations

import json
import os
import re
import time
import urllib.request

from atg import __version__

RELEASES_REPO: str | None = "dimaybo/SpecStrike"
CHECK_EVERY_SECONDS = 6 * 3600
_cache: dict = {}


def repo() -> str | None:
    return os.environ.get("SPECSTRIKE_RELEASES_REPO") or RELEASES_REPO


def version_key(version: str) -> tuple:
    """`0.1.0`, `v0.1.0-alpha.2` and `0.1.0a2` all compare correctly; a pre-release sorts before its release."""
    match = re.match(r"v?(\d+)\.(\d+)\.(\d+)(?:[-.]?(a|alpha|b|beta|rc)\.?(\d+))?", version.strip())
    if not match:
        return (0, 0, 0, 0, 0)
    major, minor, patch, stage, number = match.groups()
    rank = {"a": 0, "alpha": 0, "b": 1, "beta": 1, "rc": 2}.get(stage or "", 3)
    return int(major), int(minor), int(patch), rank, int(number or 0)


def check(fetch=None, now: float | None = None) -> dict:
    """{current, latest, url, newer}; `latest` is None when the check is off or GitHub cannot be reached."""
    now = time.time() if now is None else now
    result = {"current": __version__, "latest": None, "url": None, "newer": False, "repo": repo()}
    if not repo():
        return result
    if _cache.get("repo") == repo() and now - _cache.get("at", 0) < CHECK_EVERY_SECONDS:
        return {**result, **_cache["found"]}
    try:
        raw = (fetch or _fetch)(f"https://api.github.com/repos/{repo()}/releases?per_page=10")
        releases = [r for r in json.loads(raw) if not r.get("draft")]
    except (OSError, ValueError):
        return result  # offline: say nothing, try again next time
    best = max(releases, key=lambda r: version_key(r.get("tag_name", "")), default=None)
    found = {}
    if best:
        found = {"latest": best["tag_name"], "url": best.get("html_url"),
                 "newer": version_key(best["tag_name"]) > version_key(__version__)}
    _cache.update(repo=repo(), at=now, found=found)
    return {**result, **found}


def _fetch(url: str) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": "SpecStrike", "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(request, timeout=10) as response:
        return response.read()
