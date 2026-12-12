"""Tests for tools/pull_debs.py.

Run with:  uv run --python 3.12 python -m unittest tools.test_pull_debs
or:        cd tools && uv run --python 3.12 python -m unittest test_pull_debs
"""

import contextlib
import datetime
import io
import pathlib
import sys
import tempfile
import unittest
import unittest.mock

# Allow running from repo root or from tools/.
_HERE = pathlib.Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import pull_debs  # noqa: E402


def _write_sources_toml(repo_root: pathlib.Path, packages: dict[str, str]) -> None:
    tools_dir = repo_root / "tools"
    tools_dir.mkdir(parents=True, exist_ok=True)
    lines = ["[packages]"]
    for name, repo in packages.items():
        lines.append(f'"{name}" = "{repo}"')
    (tools_dir / "package_sources.toml").write_text("\n".join(lines) + "\n")


def _release(assets: list[dict], tag: str = "v0.0", draft: bool = False) -> dict:
    return {"tag_name": tag, "draft": draft, "prerelease": True, "assets": assets}


def _asset(name: str, size: int, url: str | None = None) -> dict:
    return {
        "name": name,
        "size": size,
        "browser_download_url": url or f"https://example.invalid/{name}",
        "updated_at": "2026-01-01T00:00:00Z",
    }


class IsValidAssetNameTests(unittest.TestCase):
    def test_accepts_well_formed_name(self):
        self.assertTrue(
            pull_debs.is_valid_asset_name("fpgas-online-tt_0.1.0.post3_all.deb")
        )

    def test_rejects_path_traversal(self):
        self.assertFalse(pull_debs.is_valid_asset_name("../evil_1.0_all.deb"))
        self.assertFalse(pull_debs.is_valid_asset_name("foo/bar_1.0_all.deb"))

    def test_rejects_bad_arch(self):
        self.assertFalse(pull_debs.is_valid_asset_name("foo_1.0_sparc.deb"))

    def test_rejects_missing_underscore_segments(self):
        self.assertFalse(pull_debs.is_valid_asset_name("foo_all.deb"))
        self.assertFalse(pull_debs.is_valid_asset_name("foo.deb"))


class ProvidesTests(unittest.TestCase):
    MODULES = "fpgas-online-acorn-litepcie-modules-*"

    def test_exact_entry_matches_only_that_package(self):
        self.assertTrue(pull_debs.provides("foo", "foo_1.0_all.deb"))
        self.assertFalse(pull_debs.provides("foo", "foo-tools_1.0_all.deb"))
        self.assertFalse(pull_debs.provides("foo-tools", "foo_1.0_all.deb"))

    def test_prefix_entry_matches_every_package_of_the_family(self):
        for kver in ("6.12.109+rpt-rpi-v8", "6.12.47+rpt-rpi-2712"):
            name = f"fpgas-online-acorn-litepcie-modules-{kver}_0.0.post776.deb12_arm64.deb"
            self.assertTrue(pull_debs.provides(self.MODULES, name), name)
            self.assertTrue(pull_debs.is_valid_asset_name(name), name)

    def test_prefix_entry_does_not_match_its_siblings(self):
        # -common, -dkms and -utils have entries of their own; the family is
        # only the packages whose name goes on after the prefix.
        for name in (
            "fpgas-online-acorn-litepcie-common_0.0.post776.deb12_all.deb",
            "fpgas-online-acorn-litepcie_0.0.post776_all.deb",
            "fpgas-online-acorn-litepcie-modules-_0.0.post776_arm64.deb",
        ):
            self.assertFalse(pull_debs.provides(self.MODULES, name), name)

    def test_the_star_never_reaches_into_the_version(self):
        self.assertFalse(pull_debs.provides("foo-*", "foo_1.0-x_all.deb"))


class ParseLinkHeaderTests(unittest.TestCase):
    def test_extracts_next_url(self):
        header = (
            '<https://api.github.com/repos/org/foo/releases?per_page=100&page=2>; rel="next", '
            '<https://api.github.com/repos/org/foo/releases?per_page=100&page=3>; rel="last"'
        )
        self.assertEqual(
            pull_debs._parse_link_header(header),
            "https://api.github.com/repos/org/foo/releases?per_page=100&page=2",
        )

    def test_returns_none_without_next(self):
        header = '<https://api.github.com/repos/org/foo/releases?page=3>; rel="last"'
        self.assertIsNone(pull_debs._parse_link_header(header))

    def test_returns_none_for_empty_header(self):
        self.assertIsNone(pull_debs._parse_link_header(None))
        self.assertIsNone(pull_debs._parse_link_header(""))


class ListReleasesTests(unittest.TestCase):
    def test_follows_pagination_and_concatenates(self):
        page1_url = "https://api.github.com/repos/org/foo/releases?per_page=100"
        page2_url = "https://api.github.com/repos/org/foo/releases?per_page=100&page=2"
        pages = {
            page1_url: ([_release([], tag="v0.1")], page2_url),
            page2_url: ([_release([], tag="v0.0")], None),
        }

        def fetch_page_fn(url, token):
            return pages[url]

        releases = pull_debs.list_releases("org/foo", None, fetch_page_fn=fetch_page_fn)
        self.assertEqual([r["tag_name"] for r in releases], ["v0.1", "v0.0"])

    def test_404_returns_empty_list(self):
        def fetch_page_fn(url, token):
            return None, None

        self.assertEqual(
            pull_debs.list_releases("org/foo", None, fetch_page_fn=fetch_page_fn), []
        )

    def test_empty_release_list_returns_empty(self):
        def fetch_page_fn(url, token):
            return [], None

        self.assertEqual(
            pull_debs.list_releases("org/foo", None, fetch_page_fn=fetch_page_fn), []
        )


class _FakeResponse:
    def __init__(self, data: bytes, headers: dict | None = None):
        self._data = data
        self._pos = 0
        self.headers = headers or {}

    def read(self, n=-1):
        if n is None or n < 0:
            chunk = self._data[self._pos:]
            self._pos = len(self._data)
            return chunk
        chunk = self._data[self._pos : self._pos + n]
        self._pos += len(chunk)
        return chunk

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False


class DownloadTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dest = pathlib.Path(self._tmp.name) / "pkg_1.0_all.deb"

    def _leftover_files(self):
        return [p for p in self.dest.parent.iterdir() if p != self.dest]

    def test_success_renames_temp_file_into_place(self):
        data = b"hello world"
        with unittest.mock.patch.object(
            pull_debs.urllib.request, "urlopen", return_value=_FakeResponse(data)
        ):
            size = pull_debs.download("https://example.invalid/x", self.dest, len(data))
        self.assertEqual(size, len(data))
        self.assertEqual(self.dest.read_bytes(), data)
        self.assertEqual(self._leftover_files(), [])

    def test_size_mismatch_raises_and_leaves_no_file_at_dest(self):
        data = b"short"
        with unittest.mock.patch.object(
            pull_debs.urllib.request, "urlopen", return_value=_FakeResponse(data)
        ):
            with self.assertRaises(pull_debs.SizeMismatchError):
                pull_debs.download("https://example.invalid/x", self.dest, 99999)
        self.assertFalse(self.dest.exists())
        self.assertEqual(self._leftover_files(), [])


class PullAllTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.repo_root = pathlib.Path(self._tmp.name)
        (self.repo_root / "pool" / "main").mkdir(parents=True)

    def pool_dir(self) -> pathlib.Path:
        return self.repo_root / "pool" / "main"

    def run_pull(self, list_releases_fn, download_fn=None, dry_run=False):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = pull_debs.pull_all(
                repo_root=self.repo_root,
                dry_run=dry_run,
                list_releases_fn=list_releases_fn,
                download_fn=download_fn or self._unexpected_download,
                token=None,
            )
        return rc, buf.getvalue()

    def _unexpected_download(self, url, dest, expected_size):
        raise AssertionError(f"download() should not have been called for {url}")

    def test_no_releases_is_an_error(self):
        # A registered repo that publishes no releases at all -- the state
        # mithro/rp1-jtag was in: it publishes only to its own Pages apt
        # archive, so nothing here would ever have been pulled.
        _write_sources_toml(self.repo_root, {"foo": "org/foo"})

        def list_releases_fn(repo, token):
            return []  # 404 or genuinely empty

        with self.assertLogs(pull_debs.LOG, level="ERROR") as logs:
            rc, out = self.run_pull(list_releases_fn)
        self.assertEqual(rc, 2)
        self.assertIn("NEW: 0", out)
        self.assertEqual(list(self.pool_dir().glob("*.deb")), [])
        self.assertIn("provides nothing", "\n".join(logs.output))
        self.assertIn("no releases at all", "\n".join(logs.output))

    def test_releases_without_a_matching_asset_is_an_error(self):
        # Releases exist, but none carries an asset for this package name --
        # typically a typo in package_sources.toml, so the message differs.
        _write_sources_toml(self.repo_root, {"foo": "org/foo"})

        def list_releases_fn(repo, token):
            return [_release([_asset("otherpkg_1.0_all.deb", 4)])]

        with self.assertLogs(pull_debs.LOG, level="ERROR") as logs:
            rc, out = self.run_pull(list_releases_fn)
        self.assertEqual(rc, 2)
        self.assertIn("NEW: 0", out)
        self.assertIn("provides nothing", "\n".join(logs.output))
        self.assertIn("1 release(s) exist", "\n".join(logs.output))

    def test_asset_already_in_pool_still_counts_as_provided(self):
        # Steady state: nothing new to pull, but the repo does still offer the
        # package. That must stay green, or every quiet run would go red.
        _write_sources_toml(self.repo_root, {"foo": "org/foo"})
        (self.pool_dir() / "foo_1.0_all.deb").write_bytes(b"old")

        def list_releases_fn(repo, token):
            return [_release([_asset("foo_1.0_all.deb", 3)])]

        rc, out = self.run_pull(list_releases_fn)
        self.assertEqual(rc, 0)
        self.assertIn("NEW: 0", out)

    def test_only_badly_named_assets_counts_as_providing_nothing(self):
        # An asset that is rejected by the name check must not be credited as
        # provision, or a repo publishing only malformed names looks healthy.
        _write_sources_toml(self.repo_root, {"foo": "org/foo"})

        def list_releases_fn(repo, token):
            return [_release([_asset("foo_1.0_sparc.deb", 4)])]

        with self.assertLogs(pull_debs.LOG, level="ERROR") as logs:
            rc, _ = self.run_pull(list_releases_fn)
        self.assertEqual(rc, 2)
        self.assertIn("provides nothing", "\n".join(logs.output))

    def test_draft_only_release_counts_as_providing_nothing(self):
        _write_sources_toml(self.repo_root, {"foo": "org/foo"})

        def list_releases_fn(repo, token):
            return [_release([_asset("foo_1.0_all.deb", 4)], draft=True)]

        with self.assertLogs(pull_debs.LOG, level="ERROR") as logs:
            rc, _ = self.run_pull(list_releases_fn)
        self.assertEqual(rc, 2)
        self.assertIn("provides nothing", "\n".join(logs.output))

    def test_dead_source_still_reported_after_healthy_ones_are_pulled(self):
        # The failure is deferred to the end of the run: bar's deb must still
        # land in the pool even though foo provides nothing.
        _write_sources_toml(self.repo_root, {"foo": "org/foo", "bar": "org/bar"})

        def list_releases_fn(repo, token):
            if repo == "org/foo":
                return []
            return [_release([_asset("bar_1.0_all.deb", 4)])]

        def download_fn(url, dest, expected_size):
            dest.write_bytes(b"data")
            return 4

        with self.assertLogs(pull_debs.LOG, level="ERROR"):
            rc, out = self.run_pull(list_releases_fn, download_fn)
        self.assertEqual(rc, 2)
        self.assertIn("NEW: 1", out)
        self.assertTrue((self.pool_dir() / "bar_1.0_all.deb").exists())

    def test_prefix_entry_pulls_every_package_of_the_family(self):
        _write_sources_toml(self.repo_root, {"foo-modules-*": "org/foo"})
        names = ["foo-modules-6.12.1+rpi-v8_1.0.deb12_arm64.deb", "foo-modules-6.12.2+rpi-v8_1.0.deb12_arm64.deb"]

        def list_releases_fn(repo, token):
            return [_release([_asset(n, 4) for n in [*names, "foo_1.0_all.deb"]], tag="build-1.0")]

        def download_fn(url, dest, expected_size):
            dest.write_bytes(b"data")
            return 4

        rc, out = self.run_pull(list_releases_fn, download_fn)
        self.assertEqual(rc, 0)
        self.assertIn("NEW: 2", out)
        self.assertEqual(sorted(p.name for p in self.pool_dir().glob("*.deb")), names)

    def test_prefix_entry_with_no_package_at_all_is_an_error(self):
        _write_sources_toml(self.repo_root, {"foo-modules-*": "org/foo"})

        def list_releases_fn(repo, token):
            return [_release([_asset("foo_1.0_all.deb", 4)])]

        with self.assertLogs(pull_debs.LOG, level="ERROR") as logs:
            rc, _ = self.run_pull(list_releases_fn)
        self.assertEqual(rc, 2)
        self.assertIn("provides nothing", "\n".join(logs.output))

    def test_a_repo_is_listed_once_however_many_packages_it_provides(self):
        # A repo with a release per build has many pages of releases, and
        # each page is an API call against the hourly limit.
        _write_sources_toml(self.repo_root, {"foo": "org/foo", "foo-tools": "org/foo", "bar": "org/bar"})
        listed = []

        def list_releases_fn(repo, token):
            listed.append(repo)
            name = repo.split("/")[1]
            return [_release([_asset(f"{name}_1.0_all.deb", 4), _asset(f"{name}-tools_1.0_all.deb", 4)])]

        def download_fn(url, dest, expected_size):
            dest.write_bytes(b"data")
            return 4

        rc, out = self.run_pull(list_releases_fn, download_fn)
        self.assertEqual(rc, 0)
        self.assertIn("NEW: 3", out)
        self.assertEqual(sorted(listed), ["org/bar", "org/foo"])

    def test_a_repo_that_cannot_be_listed_fails_each_of_its_packages_once(self):
        _write_sources_toml(self.repo_root, {"foo": "org/foo", "foo-tools": "org/foo", "bar": "org/bar"})
        listed = []

        def list_releases_fn(repo, token):
            listed.append(repo)
            if repo == "org/foo":
                raise OSError("HTTP 502")
            return [_release([_asset("bar_1.0_all.deb", 4)])]

        def download_fn(url, dest, expected_size):
            dest.write_bytes(b"data")
            return 4

        with self.assertLogs(pull_debs.LOG, level="ERROR") as logs:
            rc, out = self.run_pull(list_releases_fn, download_fn)
        self.assertEqual(rc, 2)
        self.assertIn("NEW: 1", out)
        self.assertEqual(listed.count("org/foo"), 1)
        text = "\n".join(logs.output)
        self.assertIn("foo (org/foo) was not checked", text)
        self.assertIn("foo-tools (org/foo) was not checked", text)

    def test_new_asset_is_downloaded(self):
        _write_sources_toml(self.repo_root, {"foo": "org/foo"})
        name = "foo_1.0_all.deb"
        payload = b"debcontents"

        def list_releases_fn(repo, token):
            return [_release([_asset(name, len(payload))])]

        def download_fn(url, dest, expected_size):
            self.assertEqual(expected_size, len(payload))
            dest.write_bytes(payload)
            return len(payload)

        rc, out = self.run_pull(list_releases_fn, download_fn)
        self.assertEqual(rc, 0)
        self.assertIn("NEW: 1", out)
        self.assertEqual((self.pool_dir() / name).read_bytes(), payload)

    def test_assets_across_multiple_releases_are_all_considered(self):
        _write_sources_toml(self.repo_root, {"foo": "org/foo"})

        def list_releases_fn(repo, token):
            return [
                _release([_asset("foo_0.2_all.deb", 4)], tag="v0.2"),
                _release([_asset("foo_0.1_all.deb", 4)], tag="v0.1"),
                _release([_asset("foo_0.0_all.deb", 4)], tag="v0.0"),
            ]

        def download_fn(url, dest, expected_size):
            dest.write_bytes(b"data")
            return 4

        rc, out = self.run_pull(list_releases_fn, download_fn)
        self.assertEqual(rc, 0)
        self.assertIn("NEW: 3", out)
        for name in ("foo_0.2_all.deb", "foo_0.1_all.deb", "foo_0.0_all.deb"):
            self.assertTrue((self.pool_dir() / name).exists())

    def test_draft_release_is_skipped(self):
        # The published release keeps this repo "providing"; the point under
        # test is that the draft's asset is not among what gets downloaded.
        _write_sources_toml(self.repo_root, {"foo": "org/foo"})

        def list_releases_fn(repo, token):
            return [
                _release([_asset("foo_9.9_all.deb", 4)], tag="v9.9", draft=True),
                _release([_asset("foo_1.0_all.deb", 4)], tag="v1.0"),
            ]

        def download_fn(url, dest, expected_size):
            dest.write_bytes(b"data")
            return 4

        rc, out = self.run_pull(list_releases_fn, download_fn)
        self.assertEqual(rc, 0)
        self.assertIn("NEW: 1", out)
        self.assertFalse((self.pool_dir() / "foo_9.9_all.deb").exists())
        self.assertTrue((self.pool_dir() / "foo_1.0_all.deb").exists())

    def test_existing_asset_is_skipped(self):
        _write_sources_toml(self.repo_root, {"foo": "org/foo"})
        name = "foo_1.0_all.deb"
        (self.pool_dir() / name).write_bytes(b"already-here")

        def list_releases_fn(repo, token):
            return [_release([_asset(name, 999)])]

        rc, out = self.run_pull(list_releases_fn)  # unexpected_download would fail
        self.assertEqual(rc, 0)
        self.assertIn("NEW: 0", out)
        self.assertEqual((self.pool_dir() / name).read_bytes(), b"already-here")

    def test_size_mismatch_removes_file_and_fails(self):
        _write_sources_toml(self.repo_root, {"foo": "org/foo"})
        name = "foo_1.0_all.deb"

        def list_releases_fn(repo, token):
            return [_release([_asset(name, 12345)])]

        def download_fn(url, dest, expected_size):
            raise pull_debs.SizeMismatchError("simulated mismatch")

        rc, out = self.run_pull(list_releases_fn, download_fn)
        self.assertNotEqual(rc, 0)
        self.assertFalse((self.pool_dir() / name).exists())

    def test_bad_asset_name_is_rejected(self):
        _write_sources_toml(self.repo_root, {"foo": "org/foo"})

        def list_releases_fn(repo, token):
            return [
                _release(
                    [
                        _asset("foo_../../etc/passwd_all.deb", 10),
                        _asset("foo_1.0_sparc.deb", 10),
                        # A legitimate asset, so this exercises name rejection
                        # rather than the "provides nothing" check.
                        _asset("foo_1.0_all.deb", 4),
                    ]
                )
            ]

        def download_fn(url, dest, expected_size):
            dest.write_bytes(b"data")
            return 4

        rc, out = self.run_pull(list_releases_fn, download_fn)
        self.assertEqual(rc, 0)
        self.assertIn("NEW: 1", out)
        self.assertEqual(
            [p.name for p in self.pool_dir().glob("*.deb")], ["foo_1.0_all.deb"]
        )

    def test_dry_run_downloads_nothing(self):
        _write_sources_toml(self.repo_root, {"foo": "org/foo"})
        name = "foo_1.0_all.deb"

        def list_releases_fn(repo, token):
            return [_release([_asset(name, 10)])]

        rc, out = self.run_pull(list_releases_fn, dry_run=True)
        self.assertEqual(rc, 0)
        self.assertIn("NEW: 1", out)
        self.assertEqual(list(self.pool_dir().glob("*.deb")), [])

    def test_asset_belonging_to_other_package_is_ignored(self):
        # foo must also be provided here, otherwise this would trip the
        # "provides nothing" check and stop testing what it means to test.
        _write_sources_toml(self.repo_root, {"foo": "org/foo"})

        def list_releases_fn(repo, token):
            return [
                _release([_asset("bar_1.0_all.deb", 10), _asset("foo_1.0_all.deb", 4)])
            ]

        def download_fn(url, dest, expected_size):
            dest.write_bytes(b"data")
            return 4

        rc, out = self.run_pull(list_releases_fn, download_fn)
        self.assertEqual(rc, 0)
        self.assertIn("NEW: 1", out)
        self.assertTrue((self.pool_dir() / "foo_1.0_all.deb").exists())
        self.assertFalse((self.pool_dir() / "bar_1.0_all.deb").exists())

    def test_multiple_packages_each_queried(self):
        _write_sources_toml(self.repo_root, {"foo": "org/foo", "bar": "org/bar"})
        seen_repos = []

        def list_releases_fn(repo, token):
            seen_repos.append(repo)
            if repo == "org/foo":
                return [_release([_asset("foo_1.0_all.deb", 4)])]
            return [_release([_asset("bar_1.0_all.deb", 4)])]

        def download_fn(url, dest, expected_size):
            dest.write_bytes(b"data")
            return 4

        rc, out = self.run_pull(list_releases_fn, download_fn)
        self.assertEqual(rc, 0)
        self.assertIn("NEW: 2", out)
        self.assertEqual(sorted(seen_repos), ["org/bar", "org/foo"])

    def test_one_package_failing_does_not_stop_the_others(self):
        _write_sources_toml(self.repo_root, {"foo": "org/foo", "bar": "org/bar"})

        def list_releases_fn(repo, token):
            if repo == "org/foo":
                raise RuntimeError("simulated network error")
            return [_release([_asset("bar_1.0_all.deb", 4)])]

        def download_fn(url, dest, expected_size):
            dest.write_bytes(b"data")
            return 4

        rc, out = self.run_pull(list_releases_fn, download_fn)
        self.assertNotEqual(rc, 0)  # overall run is still flagged red
        self.assertIn("NEW: 1", out)  # but bar's deb still landed
        self.assertTrue((self.pool_dir() / "bar_1.0_all.deb").exists())


class WaitForUploadsTests(unittest.TestCase):
    """A release another workflow is still uploading to is collected whole or not at all (#26)."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.repo_root = pathlib.Path(self._tmp.name)
        self.pool = self.repo_root / "pool" / "main"
        _write_sources_toml(self.repo_root, {"foo": "org/foo", "foo-utils": "org/foo", "bar": "org/bar"})
        self.start = self.clock = datetime.datetime(2026, 12, 12, 6, 0, tzinfo=datetime.timezone.utc)

    def sleep(self, seconds):
        self.clock += datetime.timedelta(seconds=seconds)

    @property
    def waited(self):
        return (self.clock - self.start).total_seconds() / 60

    def uploaded(self, name, minute):
        """A file whose upload ended `minute` minutes after the run started."""
        at = self.start + datetime.timedelta(minutes=minute)
        return _asset(name, 4) | {"updated_at": f"{at:%Y-%m-%dT%H:%M:%SZ}"}

    def run_pull(self, foo, bar=()):
        """`foo` and `bar` list (tag, name, minute); a file is there from its minute on."""

        def list_releases_fn(repo, token):
            files = {"org/foo": foo, "org/bar": bar or [("v1", "bar_1_all.deb", -600)]}[repo]
            files = files() if callable(files) else files
            releases = {}
            for tag, name, minute in files:
                if minute <= self.waited:
                    releases.setdefault(tag, []).append(self.uploaded(name, minute))
            return [_release(assets, tag=tag) for tag, assets in releases.items()]

        def download_fn(url, dest, expected_size):
            dest.write_bytes(b"data")
            return 4

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = pull_debs.pull_all(
                self.repo_root,
                list_releases_fn=list_releases_fn,
                download_fn=download_fn,
                now_fn=lambda: self.clock,
                sleep_fn=self.sleep,
            )
        return rc

    def pooled(self):
        return sorted(f.name for f in self.pool.glob("*.deb"))

    def endless(self):
        """Uploads that never stop: the newest file is always a minute old."""
        return [("v1", "foo_1_all.deb", self.waited - 1), ("v1", "foo-utils_1_all.deb", -600)]

    def test_waits_for_the_rest_of_a_release_that_is_being_uploaded(self):
        rc = self.run_pull([("v1", "foo_1_all.deb", -1), ("v1", "foo-utils_1_all.deb", 4)])
        self.assertEqual(rc, 0)
        self.assertEqual(self.pooled(), ["bar_1_all.deb", "foo-utils_1_all.deb", "foo_1_all.deb"])

    def test_waits_through_the_longest_pause_seen_between_two_workflows(self):
        # fpgas.online-test-designs build-0.0.post1079: 628 s
        rc = self.run_pull([("v1", "foo_1_all.deb", -1), ("v1", "foo-utils_1_all.deb", -1 + 628 / 60)])
        self.assertEqual(rc, 0)
        self.assertIn("foo-utils_1_all.deb", self.pooled())

    def test_a_finished_release_is_not_waited_for(self):
        self.assertEqual(self.run_pull([("v1", "foo_1_all.deb", -16), ("v1", "foo-utils_1_all.deb", -16)]), 0)
        self.assertEqual(self.waited, 0)

    def test_fresh_files_we_already_have_are_not_waited_for(self):
        self.pool.mkdir(parents=True)
        for name in ("foo_1_all.deb", "foo-utils_1_all.deb"):
            (self.pool / name).write_bytes(b"data")
        self.assertEqual(self.run_pull([("v1", "foo_1_all.deb", -1), ("v1", "foo-utils_1_all.deb", -1)]), 0)
        self.assertEqual(self.waited, 0)

    def test_fresh_files_that_are_not_registered_are_not_waited_for(self):
        rc = self.run_pull(
            [("v1", "foo_1_all.deb", -60), ("v1", "foo-utils_1_all.deb", -60)]
            + [("v1", name, -1) for name in ("notes.txt", "other_1_all.deb", "foo_bad name_all.deb")]
        )
        self.assertEqual(rc, 0)
        self.assertEqual(self.waited, 0)

    def test_uploads_that_never_stop_fail_the_run_and_take_nothing_of_that_release(self):
        finished = [("v0", "foo_0_all.deb", -600), ("v0", "foo-utils_0_all.deb", -600)]
        with self.assertLogs("pull_debs", "ERROR") as log:
            rc = self.run_pull(lambda: self.endless() + finished)
        self.assertEqual(rc, 2)
        self.assertEqual(self.pooled(), ["bar_1_all.deb", "foo-utils_0_all.deb", "foo_0_all.deb"])
        self.assertIn("org/foo: release v1 was still being uploaded", "".join(log.output))
        self.assertLess(self.waited, 46)

    def test_all_repos_share_the_waiting_time(self):
        with self.assertLogs("pull_debs", "ERROR") as log:
            rc = self.run_pull(self.endless, lambda: [("v1", "bar_1_all.deb", self.waited - 1)])
        self.assertEqual(rc, 2)
        self.assertEqual(self.pooled(), [])
        self.assertIn("org/bar: release v1 was still being uploaded", "".join(log.output))
        self.assertLess(self.waited, 46)

    def test_a_listing_that_fails_during_the_wait_takes_nothing_and_fails(self):
        def foo():
            if self.waited:
                raise OSError("502")
            return [("v1", "foo_1_all.deb", -1)]

        with self.assertLogs("pull_debs", "ERROR"):
            rc = self.run_pull(foo)
        self.assertEqual(rc, 2)
        self.assertEqual(self.pooled(), ["bar_1_all.deb"])


if __name__ == "__main__":
    unittest.main()
