"""Pull new .deb packages from source repos' GitHub Releases.

Secretless pull-based ingest: each source repo listed in
tools/package_sources.toml publishes every green `main` build's `.deb` as an
asset on a GitHub Release in its own repo: one release per build
(`build-<version>`), or the rolling release of the current series tag
(`v0.0`, `v0.1`, ...). Either way a repo accumulates releases. This script
pulls every `<package>_*.deb` asset across *all* of a source repo's releases
-- it never needs write access to, or a token for, the source repos.

An entry in package_sources.toml is a package name, or a prefix ending in
`*` for a family of packages whose names can't be listed ahead of time (see
provides()).

Every entry in package_sources.toml must be provided by its repo: if a
registered package has no matching `.deb` asset on any release, the run
fails. Otherwise a repo that publishes only to its own apt archive -- or a
package name that never matched anything -- sits here indefinitely while
the job stays green and the package never appears in the archive.

A release is collected whole. Source repos upload the files of a build one
after the other, some from two workflows, so a release whose newest file is
younger than SETTLE counts as still being uploaded: this script waits for it,
and takes none of its files and fails the run if the uploads go on until the
run has waited WAIT_LIMIT. Otherwise the archive offers half a build until
the next run. Only files that are registered here count. A file added later
than SETTLE after the one before it is not waited for.

Public release assets download anonymously; GITHUB_TOKEN (if set) is only
used to raise the GitHub API rate limit for the release-listing calls.

Consumed by `.github/workflows/pull-debs.yml`. Invoke as:

    uv run --python 3.12 python tools/pull_debs.py [--repo-root .] [--dry-run]

The script has no third-party dependencies; everything is stdlib.
"""

from __future__ import annotations

import argparse
import datetime
import json
import logging
import os
import pathlib
import re
import sys
import tempfile
import time
import tomllib
import urllib.error
import urllib.request
from typing import Callable

LOG = logging.getLogger("pull_debs")

API_BASE = "https://api.github.com"
USER_AGENT = "fpgas-online-apt"

# package_arch-agnostic-version_arch.deb, e.g. fpgas-online-tt_0.1.0.post3_all.deb
ASSET_NAME_RE = re.compile(
    r"^[a-z0-9.+-]+_[A-Za-z0-9.+~:-]+_(all|amd64|arm64|armhf)\.deb$"
)

# The longest pause between two files of one build was 10.5 minutes, between
# the uploads of two workflows (the 100 newest releases of
# fpgas.online-test-designs on 12 December 2026).
SETTLE = datetime.timedelta(minutes=15)
# How long one run waits altogether, for all source repos.
WAIT_LIMIT = datetime.timedelta(minutes=45)

_LINK_NEXT_RE = re.compile(r'<([^>]+)>\s*;\s*rel="next"')


class SizeMismatchError(Exception):
    """Raised when a downloaded asset's byte count doesn't match the size
    reported by the GitHub API."""


def load_package_sources(path: pathlib.Path) -> dict[str, str]:
    with path.open("rb") as f:
        data = tomllib.load(f)
    return data.get("packages", {})


def is_valid_asset_name(name: str) -> bool:
    """Reject path traversal and anything not matching the expected
    `<package>_<version>_<arch>.deb` shape."""
    if "/" in name or "\\" in name:
        return False
    return bool(ASSET_NAME_RE.match(name))


def provides(entry: str, asset_name: str) -> bool:
    """Whether a package_sources.toml entry names the package `asset_name`
    (`<package>_<version>_<arch>.deb`) is a build of.

    An entry is a package name, or a prefix ending in `*` for a family whose
    members can't be listed ahead of time: one package per kernel
    (`fpgas-online-acorn-litepcie-modules-*`), where a new kernel upstream
    means a new package name. The `*` stands for the rest of the package
    name only, never for a `_`: the name ends at the first `_`."""
    package = asset_name.split("_", 1)[0]
    if entry.endswith("*"):
        return package.startswith(entry[:-1]) and package != entry[:-1]
    return package == entry


def _parse_link_header(header: str | None) -> str | None:
    """Extract the rel="next" URL from a GitHub `Link` response header, or
    None if there isn't one."""
    if not header:
        return None
    match = _LINK_NEXT_RE.search(header)
    return match.group(1) if match else None


def fetch_page(url: str, token: str | None) -> tuple[list | dict | None, str | None]:
    """Default GitHub API page fetcher. Returns (parsed_json_body,
    next_page_url). Returns (None, None) if the API returned 404 (e.g. the
    repo has no releases at all -- some GitHub API versions 404 rather than
    returning an empty list)."""
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": USER_AGENT,
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            body = json.loads(resp.read().decode("utf-8"))
            next_url = _parse_link_header(resp.headers.get("Link"))
            return body, next_url
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None, None
        raise


def list_releases(
    repo: str,
    token: str | None,
    fetch_page_fn: Callable[[str, str | None], tuple[list | dict | None, str | None]] = fetch_page,
) -> list[dict]:
    """Enumerate every release of `repo`, following `Link: rel="next"`
    pagination. A repo with no releases at all (empty list, or a 404 from
    some API versions) returns []. Drafts and pre-releases are both
    returned here; callers filter drafts (pre-releases are wanted -- the
    rolling per-series release is itself a pre-release)."""
    url = f"{API_BASE}/repos/{repo}/releases?per_page=100"
    releases: list[dict] = []
    while url:
        body, next_url = fetch_page_fn(url, token)
        if body is None:
            return []  # 404: no releases
        releases.extend(body)
        url = next_url
    return releases


def uploading_for(assets: list[dict], now: datetime.datetime) -> datetime.timedelta:
    """How much longer a release with these files counts as still being
    uploaded; zero when they are settled."""
    ages = [now - datetime.datetime.fromisoformat(a["updated_at"]) for a in assets]
    return max([SETTLE - age for age in ages] + [datetime.timedelta(0)])


def list_settled(
    repo: str,
    ours: Callable[[dict], list[dict]],
    list_fn: Callable[[], list[dict]],
    deadline: datetime.datetime,
    now_fn: Callable[[], datetime.datetime],
    sleep_fn: Callable[[float], None],
) -> tuple[list[dict], set[str]]:
    """The releases of `repo`, listed again until none that has something new
    for us is still being uploaded. `ours` gives a release's files that are
    registered here, or none if we have them all. Returns the releases with
    the tags of those that were still being uploaded at `deadline`."""
    while True:
        releases = list_fn()
        now = now_fn()
        busy = {
            r["tag_name"]: left
            for r in releases
            if not r.get("draft") and (left := uploading_for(ours(r), now)) > datetime.timedelta(0)
        }
        if not busy or now >= deadline:
            return releases, set(busy)
        # A second more than needed: GitHub's times have whole seconds.
        wait = min(max(busy.values()), deadline - now).total_seconds() + 1
        LOG.info("%s: %s still being uploaded, looking again in %d s", repo, ", ".join(sorted(busy)), wait)
        sleep_fn(wait)


def download(url: str, dest: pathlib.Path, expected_size: int | None = None) -> int:
    """Download `url` (a public release asset URL) to `dest`, streaming to a
    temp file in the same directory. If `expected_size` is given, the byte
    count is verified BEFORE the temp file is renamed into place; on
    mismatch the temp file is deleted and SizeMismatchError is raised, so a
    partial/corrupt file is never left at `dest`. Returns the number of
    bytes written. No auth is sent -- release assets on public repos
    download anonymously."""
    headers = {"User-Agent": USER_AGENT}
    req = urllib.request.Request(url, headers=headers)
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(dest.parent), prefix=f".{dest.name}.", suffix=".part"
    )
    tmp_path = pathlib.Path(tmp_name)
    size = 0
    try:
        with os.fdopen(fd, "wb") as tmp_f:
            with urllib.request.urlopen(req, timeout=120) as resp:
                while True:
                    chunk = resp.read(1 << 16)
                    if not chunk:
                        break
                    tmp_f.write(chunk)
                    size += len(chunk)
        if expected_size is not None and size != expected_size:
            raise SizeMismatchError(
                f"size mismatch downloading {dest.name}: "
                f"expected {expected_size} bytes, got {size}"
            )
        tmp_path.rename(dest)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    return size


def pull_all(
    repo_root: pathlib.Path,
    dry_run: bool = False,
    list_releases_fn: Callable[[str, str | None], list[dict]] = list_releases,
    download_fn: Callable[[str, pathlib.Path, int | None], int] = download,
    token: str | None = None,
    now_fn: Callable[[], datetime.datetime] = lambda: datetime.datetime.now(datetime.timezone.utc),
    sleep_fn: Callable[[float], None] = time.sleep,
) -> int:
    """Pull every new .deb asset -- across every release -- for every
    package in tools/package_sources.toml into pool/main/. Always prints a
    final 'NEW: n' line, counting the packages that succeeded even if
    others failed. Returns 0 on success, 2 if any package's release-listing
    or asset download failed, if a release was still being uploaded when the
    run had waited WAIT_LIMIT, or if any registered package's source repo offers no matching
    .deb at all.

    That last case is an error, not a skip: registering a package here is a
    claim that the repo publishes it, and a claim nothing checks is a claim
    that silently rots. Failing is deferred to the end of the run so one
    dead source never stops the healthy ones from being pulled."""
    sources_path = repo_root / "tools" / "package_sources.toml"
    sources = load_package_sources(sources_path)

    pool_dir = repo_root / "pool" / "main"
    pool_dir.mkdir(parents=True, exist_ok=True)
    existing = {p.name for p in pool_dir.glob("*.deb")}

    new_files: list[str] = []
    had_error = False

    # One listing per source repo, however many packages it provides: a repo
    # with a release per build has many pages of them, and each page is an
    # API call. A failed listing is remembered too (None), so it is reported
    # for each of the repo's packages without being retried for each.
    listings: dict[str, list[dict] | None] = {}
    unfinished: dict[str, set[str]] = {}
    deadline = now_fn() + WAIT_LIMIT

    def ours(repo: str, release: dict) -> list[dict]:
        entries = [entry for entry, r in sources.items() if r == repo]
        assets = [
            asset
            for asset in release.get("assets", [])
            if is_valid_asset_name(asset["name"]) and any(provides(entry, asset["name"]) for entry in entries)
        ]
        return assets if any(asset["name"] not in existing for asset in assets) else []

    for package, repo in sources.items():
        if repo not in listings:
            try:
                listings[repo], unfinished[repo] = list_settled(
                    repo,
                    lambda release: ours(repo, release),
                    lambda: list_releases_fn(repo, token),
                    deadline,
                    now_fn,
                    sleep_fn,
                )
            except Exception:
                LOG.exception("failed to list releases for %s", repo)
                listings[repo] = None
            for tag in sorted(unfinished.get(repo, ())):
                LOG.error(
                    "%s: release %s was still being uploaded when this run had waited %s in all; "
                    "none of its files were taken",
                    repo,
                    tag,
                    WAIT_LIMIT,
                )
                had_error = True
        releases = listings[repo]
        if releases is None:
            LOG.error("%s (%s) was not checked: its releases could not be listed", package, repo)
            had_error = True
            continue

        # Every registered package must be offered by its source repo. Counted
        # across all releases, before the "already in pool/" check: an asset we
        # pulled on an earlier run still means the repo provides the package.
        offered = 0

        for release in releases:
            if release.get("draft"):
                continue
            for asset in release.get("assets", []):
                name = asset.get("name", "")
                if not name.endswith(".deb") or not provides(package, name):
                    continue  # not one of ours
                if not is_valid_asset_name(name):
                    LOG.warning("rejecting asset with unexpected name: %s", name)
                    continue
                offered += 1
                if name in existing or release["tag_name"] in unfinished[repo]:
                    continue

                dest = pool_dir / name
                if dry_run:
                    LOG.info("[dry-run] would download %s (from %s)", name, repo)
                    existing.add(name)
                    new_files.append(name)
                    continue

                download_url = asset.get("browser_download_url")
                expected_size = asset.get("size")
                LOG.info("downloading %s from %s", name, repo)
                try:
                    download_fn(download_url, dest, expected_size)
                except Exception:
                    LOG.exception("failed to download %s", name)
                    had_error = True
                    continue

                existing.add(name)
                new_files.append(name)

        if offered == 0:
            # A registered package that nothing publishes is a silent hole: the
            # archive stays green forever while consumers get "no installation
            # candidate". Distinguish the two causes -- they have different fixes.
            if not releases:
                LOG.error(
                    "%s (%s) provides nothing: that repo has no releases at all. "
                    "Its deb workflow must publish %s_<version>_<arch>.deb as an "
                    "asset on its vX.Y series release (see fpgas.online-cam's "
                    "build-deb.yml). If the package is gone, drop it from "
                    "tools/package_sources.toml.",
                    package,
                    repo,
                    package,
                )
            else:
                LOG.error(
                    "%s (%s) provides nothing: %d release(s) exist but none carries "
                    "a %s_<version>_<arch>.deb asset. Check the package name here "
                    "matches what that repo actually builds.",
                    package,
                    repo,
                    len(releases),
                    package,
                )
            had_error = True

    print(f"NEW: {len(new_files)}")
    return 2 if had_error else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Pull new .deb packages from source repos' GitHub Releases."
    )
    parser.add_argument("--repo-root", default=".", type=pathlib.Path)
    parser.add_argument(
        "--dry-run", action="store_true", help="Print what would be fetched; download nothing."
    )
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")

    token = os.environ.get("GITHUB_TOKEN")
    return pull_all(repo_root=args.repo_root.resolve(), dry_run=args.dry_run, token=token)


if __name__ == "__main__":
    sys.exit(main())
