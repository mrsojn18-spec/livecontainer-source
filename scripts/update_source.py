#!/usr/bin/env python3
"""Update apps.json from the latest GitHub Releases.

Only stable, published releases with an IPA asset are considered.
The script preserves source metadata, icons, bundle IDs, and minimum OS versions.
"""

from __future__ import annotations

import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
APPS_JSON = ROOT / "apps.json"
API_BASE = "https://api.github.com"

# repo, app name, bundle id, minimum OS version
TRACKED_APPS = [
    {
        "repo": "pxx917144686/APP",
        "name": "APP",
        "bundleIdentifier": "com.pxx917144686.App",
        "minOSVersion": "17.0",
    },
    {
        "repo": "Lakr233/Asspp",
        "name": "Asspp",
        "bundleIdentifier": "wiki.qaq.Asspp",
        "minOSVersion": "17.0",
    },
    {
        "repo": "XIaodou0416/Beans-Music",
        "name": "Beans Music",
        "bundleIdentifier": "com.beans.app",
        "minOSVersion": "16.0",
    },
]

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
        raise RuntimeError(f"GitHub API {exc.code} for {path}: {body}") from exc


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

    # Prefer larger files when multiple IPAs are present; the current assets are
    # usually the full application rather than a tiny helper package.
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
    # LiveContainer displays Markdown text; keep it compact and valid.
    text = re.sub(r"\r\n?", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text[:6000]


def find_existing_app(source: dict[str, Any], app: dict[str, str]) -> dict[str, Any] | None:
    for item in source.get("apps", []):
        if item.get("bundleIdentifier") == app["bundleIdentifier"]:
            return item
    for item in source.get("apps", []):
        if item.get("name") == app["name"]:
            return item
    return None


def update_app(source: dict[str, Any], spec: dict[str, str]) -> tuple[bool, str]:
    releases = github_request(f"/repos/{spec['repo']}/releases?per_page=20")
    if not isinstance(releases, list):
        raise RuntimeError(f"Unexpected releases response for {spec['repo']}")

    release = next((item for item in releases if release_is_usable(item)), None)
    if release is None:
        raise RuntimeError(f"No stable release found for {spec['repo']}")

    asset = choose_asset(release)
    version = str(release.get("tag_name") or release.get("name") or "").lstrip("v")
    if not version:
        raise RuntimeError(f"Release without version for {spec['repo']}")

    existing = find_existing_app(source, spec)
    old_version = None
    if existing and existing.get("versions"):
        old_version = existing["versions"][0].get("version")

    version_entry = {
        "version": version,
        "date": release.get("published_at") or release.get("created_at"),
        "localizedDescription": normalize_description(release.get("body")),
        "downloadURL": asset["browser_download_url"],
        "size": int(asset.get("size", 0)),
        "minOSVersion": spec["minOSVersion"],
    }

    if existing is None:
        existing = {
            "name": spec["name"],
            "bundleIdentifier": spec["bundleIdentifier"],
            "developerName": spec["repo"].split("/")[0],
            "subtitle": "",
            "localizedDescription": "",
            "category": "utilities",
            "versions": [version_entry],
        }
        source.setdefault("apps", []).append(existing)
    else:
        # Preserve hand-maintained metadata, but replace the latest version.
        existing["versions"] = [version_entry]

    changed = old_version != version or (
        existing.get("versions", [{}])[0].get("downloadURL") != version_entry["downloadURL"]
    )
    return changed, f"{spec['name']}: {old_version} -> {version}"


def main() -> int:
    if not APPS_JSON.exists():
        print(f"Missing {APPS_JSON}", file=sys.stderr)
        return 1

    source = json.loads(APPS_JSON.read_text(encoding="utf-8"))
    changes: list[str] = []

    for spec in TRACKED_APPS:
        changed, message = update_app(source, spec)
        print(message)
        if changed:
            changes.append(message)

    if changes:
        APPS_JSON.write_text(
            json.dumps(source, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        print("Updated apps.json:")
        for item in changes:
            print(f"- {item}")
    else:
        print("No version changes.")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
