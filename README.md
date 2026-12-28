# apt

APT package repository for the fpgas.online FPGA-as-a-Service platform, served via GitHub Pages at <https://apt.fpgas.online/>.

## Overview

This repository hosts Debian packages used by fpgas.online Raspberry Pi nodes. Packages are added automatically: this repo periodically pulls new `.deb` builds from each source repository's GitHub Releases and adds them to the pool, regenerating repository metadata. The landing page at <https://apt.fpgas.online/> lists the hosted packages and the setup for each suite.

## Hosted Packages

`tools/package_sources.toml` lists every package and the repository that builds it. They include:

- the Pi node setup (`fpgas-online-setup-pi`);
- the camera (`fpgas-online-cam`);
- the Tiny Tapeout bridge and demos;
- packages from fpgas.online-test-designs: one per board and a few for several boards. Each board also has bitstream, tools and debug packages, and the Acorn has its LitePCIe driver.

## Adding the Repository

Nearly every package here is `Architecture: all` (scripts, configuration and FPGA bitstreams), and each suite is one flat repository. So those work on any architecture: a Raspberry Pi (arm64, armhf), and equally an x86 (amd64) machine or CI container. The compiled packages are the LitePCIe driver's for the Acorn: its tools (amd64, arm64, armhf) and its prebuilt kernel modules, one package per Raspberry Pi kernel (arm64). They are built for each suite, and a suite publishes only its own build.

This repository follows the same convention as every other apt repository
published from mithro/* and fpgas-online/*
([docs/conventions.md](https://github.com/mithro/apt-repo-action/blob/main/docs/conventions.md)):
one flat repository per suite, key `apt.gpg`, keyring `/etc/apt/keyrings/apt.gpg`.

```bash
sudo install -d -m0755 /etc/apt/keyrings
curl -fsSL https://apt.fpgas.online/apt.gpg | sudo tee /etc/apt/keyrings/apt.gpg > /dev/null
echo "deb [signed-by=/etc/apt/keyrings/apt.gpg] https://apt.fpgas.online/$(. /etc/os-release; echo $VERSION_CODENAME)/ ./" \
  | sudo tee /etc/apt/sources.list.d/apt.list
sudo apt update
sudo apt install fpgas-online-setup-pi
```

Suites: `bookworm`, `trixie`. The infra repo's `fpgas_apt` ansible role does this.

## How It Works

### Pull-based ingest (primary path, secretless)

1. Each deb-producing source repository (listed in `tools/package_sources.toml`) publishes `.deb`s built from green `main` commits as assets on GitHub Releases in its own repo. Its build workflow says which commits: fpgas.online-cam's publishes only a commit that changed a packaged file. A repo makes one release per build (`build-<version>`), or uses the rolling release of the current series tag (`v0.0`, `v0.1`, ...). Either way a repo accumulates releases. Each release is created with the source repo's own `GITHUB_TOKEN` — no cross-repo token is ever needed.
2. The `pull-debs` workflow in this repository runs on a schedule and on demand (`workflow_dispatch`). For each source repo it enumerates *all* of that repo's GitHub Releases (paginated) and pulls every `<package>_*.deb` asset not already present in `pool/main/`, downloading them anonymously (`tools/pull_debs.py`). A registered package that no release offers fails the run: the other packages are still pulled.
   - The schedule asks for four runs an hour (`pull-debs.yml`). Its own comment says GitHub starts only a few a day, hours apart; we hold no measurement of the delay. To see how long a release waited, compare its time with the pool's commits (`git log -- pool/main`).
   - To pull at once: `gh workflow run pull-debs.yml --repo fpgas-online/apt`.
   - A release that is still being uploaded (its newest registered package is under 15 minutes old) is waited for, up to 45 minutes in all for one run. If the uploads have not stopped by then, the run takes none of that release's files and fails.
3. If any new `.deb`s were pulled, the workflow commits them to `pool/main/`. It dispatches `publish.yml` whenever `pool/` differs from what the last successful publish put online (`tools/publish_due.py`), so a publish that failed is tried again by the next run, with or without new packages (a push made with the workflow's own `GITHUB_TOKEN` never triggers other workflows by itself). `workflow_dispatch` with `force_update: true` republishes without new debs.
4. `publish.yml` picks each suite's packages from the pool (`tools/suite_debs.py`: a package whose version ends in `~deb12` or `~deb13` was built for that suite and goes to it alone; every other package goes to every suite) and calls the shared [`mithro/apt-repo-action`](https://github.com/mithro/apt-repo-action) publish workflow, which indexes, signs (secret `APT_GPG_PRIVATE_KEY`) and deploys to GitHub Pages.

### Push-based ingest (legacy path)

A deb-producing repository can still trigger the `receive-deb` workflow directly via `repository_dispatch`, which downloads the `.deb` artifact into `pool/main/`, commits it, then likewise dispatches `publish.yml`. This path is kept for compatibility but new source repos should prefer the pull-based model above.

## GPG Signing

The private key is the `APT_GPG_PRIVATE_KEY` secret; the shared publish workflow
exports the public half on every publish as `apt.gpg` (binary) and `apt.asc`
(armoured).

## Directory Structure

```
pool/main/                   Binary .deb packages (the store; a suite publishes all but another suite's builds)
packaging/apt-intro.html     Description placed on the generated index page
tools/
  package_sources.toml       Package name -> source GitHub repo map
  pull_debs.py               Pulls new debs from source repos' GitHub Releases
  test_pull_debs.py          Unit tests for pull_debs.py
  publish_due.py             Says whether pool/ holds something not published yet
  test_publish_due.py        Unit tests for publish_due.py
  suite_debs.py              Picks the packages of the pool that one suite publishes
  test_suite_debs.py         Unit tests for suite_debs.py
.github/workflows/
  pull-debs.yml              Pulls new debs on a schedule, commits them, dispatches publish.yml when one is due
  receive-deb.yml            Legacy push-based deb ingest (repository_dispatch), dispatches publish.yml
  publish.yml                Indexes, signs and deploys via mithro/apt-repo-action
  lint.yml                   CI: unit tests of tools/, shellcheck
```

## Adding a Package

1. Add an entry to `tools/package_sources.toml` mapping the package name to its source GitHub repo, e.g. `"fpgas-online-foo" = "fpgas-online/fpgas.online-foo"`. A family of packages whose names can't be listed ahead of time (one per kernel) takes one prefix entry ending in `*`: `"fpgas-online-acorn-litepcie-modules-*"`.
2. Have the source repo's CI publish each green `main` build's `.deb` as an asset on a GitHub Release in its own repo, created with that repo's own `GITHUB_TOKEN`: the build's own release (`build-<version>`, mithro/apt-repo-action's docs/packaging.md, "GitHub Releases"). The apt repo pulls every `<package>_*.deb` asset from *all* of the repo's releases, so older releases don't need to be cleaned up. A package built for each suite carries the suite in its version (`~deb12`, `~deb13`). The `pull-debs` workflow here will pick up new assets on its next scheduled run, hours later (or at once when started by hand: "Pull-based ingest", step 2).

## Related Repositories

- [fpgas.online-cam](https://github.com/fpgas-online/fpgas.online-cam) -- Source for the `fpgas-online-cam` package
- [fpgas.online-infra](https://github.com/fpgas-online/fpgas.online-infra) -- Ansible playbooks that configure Pis to use this repo
- [fpgas.online-setup-pi](https://github.com/fpgas-online/fpgas.online-setup-pi) -- Source for the `fpgas-online-setup-pi` package
- [fpgas.online-tt](https://github.com/fpgas-online/fpgas.online-tt) -- Source for the `fpgas-online-tt` package

## License

See [LICENSE](LICENSE).
