#!/usr/bin/env python3
"""Update apps.json from the latest GitHub Releases.

The repository list is derived from existing download URLs. Only stable,
published releases with a suitable IPA asset are considered. Hand-maintained
metadata such as icons, screenshots, categories, and descriptions is preserved.
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from collections import defaultdict
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent.parent
APPS_JSON = ROOT / "apps.json"
API_BASE = "https://api.github.com"

# Apps whose latest release may not contain a directly usable IPA asset.
# Keep the existing entry instead of failing the whole workflow.
SKIP_REPOS = {
    # Example: "owner/repo",
}

# These projects publish a newer prerelease/nightly build, but AltGallery's
# curated entry intentionally tracks the stable release. Do not replace it
# with a prerelease merely because it appears first in the API response.
PREFER_STABLE_REPOS = {
    "LiveContainer/LiveContainer",
    "SideStore/SideStore",
}

EXCLUDE_PATTERNS = [
    r"(^|[-_])mac([-_]|$)",
    r"macos",
    r"darwin",
    r"\.zip$",
    r"\.dmg$",
    r"\.pkg$",
    r"\.tar\.gz$",
    r"source code",
    r"lc[-_]?(signed)?",
    # 只排除已签名/重签产物；unsigned 是原始未签名 IPA，需要保留。
    r"(?<!un)signed",
]

PREFERRED_PATTERNS = [
    r"unsigned",
    r"ipa",
    r"ios",
]


def github_request(path: str) -> Any:
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "livecontainer-source-updater",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"

    req = urllib.request.Request(API_BASE + path, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=30) as response:
            return json.load(response)
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")[:500]
        if exc.code in {403, 429}:
            reset = exc.headers.get("X-RateLimit-Reset")
            raise RuntimeError(
                f"GitHub API rate limited for {path}; reset={reset}; {body}"
            ) from exc
        raise RuntimeError(f"GitHub API {exc.code} for {path}: {body}") from exc


def repo_from_download_url(url: str) -> str | None:
    parsed = urlparse(url)
    parts = [part for part in parsed.path.split("/") if part]
    # /owner/repo/releases/download/tag/asset
    if len(parts) >= 5 and parts[2] == "releases" and parts[3] == "download":
        return f"{parts[0]}/{parts[1]}"
    return None


def release_is_usable(release: dict[str, Any]) -> bool:
    return not release.get("draft") and not release.get("prerelease")


def score_asset(asset: dict[str, Any]) -> int | None:
    name = str(asset.get("name", "")).lower()
    if not name.endswith(".ipa"):
        return None

    for pattern in EXCLUDE_PATTERNS:
        if re.search(pattern, name, re.IGNORECASE):
            return None

    score = 0
    for index, pattern in enumerate(PREFERRED_PATTERNS):
        if re.search(pattern, name, re.IGNORECASE):
            score += max(1, 10 - index)

    # Prefer larger files when multiple IPAs are present.
    score += min(5, int(asset.get("size", 0) / (20 * 1024 * 1024)))
    return score


def choose_asset(release: dict[str, Any]) -> dict[str, Any]:
    candidates: list[tuple[int, dict[str, Any]]] = []
    for asset in release.get("assets", []):
        score = score_asset(asset)
        if score is not None:
            candidates.append((score, asset))

    if not candidates:
        raise RuntimeError(
            f"No usable IPA asset found in {release.get('full_name')} "
            f"release {release.get('tag_name')}"
        )

    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[0][1]


def normalize_description(body: str | None) -> str:
    text = (body or "").strip()
    if not text:
        return "查看原项目 Release 页面获取更新说明。"
    text = re.sub(r"\r\n?", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text[:6000]


def min_os_from_existing(existing: dict[str, Any] | None) -> str | None:
    if not existing or not existing.get("versions"):
        return None
    return existing["versions"][0].get("minOSVersion")


def build_version_entry(
    release: dict[str, Any], asset: dict[str, Any], min_os: str | None
) -> dict[str, Any]:
    version = str(release.get("tag_name") or release.get("name") or "").lstrip("v")
    if not version:
        raise RuntimeError("Release without version")

    entry = {
        "version": version,
        "date": release.get("published_at") or release.get("created_at"),
        "localizedDescription": normalize_description(release.get("body")),
        "downloadURL": asset["browser_download_url"],
        "size": int(asset.get("size", 0)),
    }
    if min_os:
        entry["minOSVersion"] = min_os
    return entry


def collect_repo_apps(source: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for app in source.get("apps", []):
        versions = app.get("versions") or []
        if not versions:
            continue
        url = versions[0].get("downloadURL", "")
        repo = repo_from_download_url(url)
        if repo:
            grouped[repo].append(app)
    return grouped


def update_repo(
    repo: str, apps: list[dict[str, Any]]
) -> tuple[list[str], list[str]]:
    changes: list[str] = []
    errors: list[str] = []

    try:
        releases = github_request(f"/repos/{repo}/releases?per_page=10")
        if not isinstance(releases, list):
            raise RuntimeError("Unexpected releases response")

        candidates = [item for item in releases if release_is_usable(item)]
        if repo in PREFER_STABLE_REPOS:
            stable = [item for item in candidates if not item.get("prerelease")]
            release = stable[0] if stable else None
        else:
            release = candidates[0] if candidates else None
        if release is None:
            raise RuntimeError("No stable release")

        asset = choose_asset(release)
        version_entry = build_version_entry(
            release, asset, min_os_from_existing(apps[0])
        )
    except Exception as exc:
        errors.append(f"{repo}: {exc}")
        return changes, errors

    for app in apps:
        old_version = None
        old_url = None
        if app.get("versions"):
            old_version = app["versions"][0].get("version")
            old_url = app["versions"][0].get("downloadURL")

        app["versions"] = [version_entry]
        if old_version != version_entry["version"] or old_url != version_entry["downloadURL"]:
            changes.append(
                f"{app.get('name', app.get('bundleIdentifier', repo))}: "
                f"{old_version} -> {version_entry['version']}"
            )

    return changes, errors


def main() -> int:
    if not APPS_JSON.exists():
        print(f"Missing {APPS_JSON}", file=sys.stderr)
        return 1

    source = json.loads(APPS_JSON.read_text(encoding="utf-8"))
    grouped = collect_repo_apps(source)
    all_changes: list[str] = []
    all_errors: list[str] = []

    for index, repo in enumerate(sorted(grouped), start=1):
        if repo in SKIP_REPOS:
            print(f"SKIP {repo}")
            continue

        changes, errors = update_repo(repo, grouped[repo])
        all_changes.extend(changes)
        all_errors.extend(errors)

        for message in changes:
            print(f"UPDATED {message}")
        for message in errors:
            print(f"ERROR {message}", file=sys.stderr)

        # Gentle pacing for unauthenticated local runs and GitHub Actions.
        if index < len(grouped):
            time.sleep(0.25)

    if all_changes:
        APPS_JSON.write_text(
            json.dumps(source, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        print(f"Updated {len(all_changes)} app entries.")
    else:
        print("No version changes.")

    if all_errors:
        print(f"{len(all_errors)} repositories failed; existing entries were preserved.")
        # Do not fail the workflow for a single unavailable repository.
        return 0

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
