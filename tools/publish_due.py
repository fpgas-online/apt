"""Say whether pool/ holds something that no publish has put on apt.fpgas.online yet.

A publish can fail after its packages were committed (27 November 2026, run
45967740186: the Pages deploy). The next pulls then find nothing new in the
source repos, so "did this pull add anything" never publishes those packages;
that time they waited four days for an unrelated new one. This compares pool/
now with pool/ at the last publish that succeeded.

Prints the reason, and appends "due=true" or "due=false" to $GITHUB_OUTPUT.
Needs GITHUB_REPOSITORY, and GH_TOKEN for gh.
"""

import json
import os
import subprocess
import time


def due(runs, pool_now, pool_at):
    """(bool, reason). runs: publish.yml's on main; pool_at(commit): its pool/ tree."""
    # By the last start, not by creation: an old run started again by hand deploys its old packages last.
    runs = sorted(runs, key=lambda run: run["startedAt"], reverse=True)
    for run in runs:
        if run["status"] != "completed" and pool_at(run["headSha"]) == pool_now:
            return False, f"being published by {run['url']}"
    for run in runs:
        if run["conclusion"] == "success":
            if pool_at(run["headSha"]) == pool_now:
                return False, f"published by {run['url']}"
            return True, f"pool/ has changed since the last publish that succeeded, {run['url']}"
    return True, f"none of the last {len(runs)} publishes succeeded"


def output(*command):
    return subprocess.run(command, check=True, stdout=subprocess.PIPE, text=True).stdout


def gh(*arguments, tries=5, pause=20):
    """gh's JSON. Asked again after an error, as the push and the dispatch are: a pushed package waits for this."""
    for attempt in range(1, tries):
        try:
            return json.loads(output("gh", *arguments))
        except subprocess.CalledProcessError:
            print(f"gh failed, attempt {attempt}; again in {attempt * pause} s", flush=True)
            time.sleep(attempt * pause)
    return json.loads(output("gh", *arguments))


def main():
    repo = os.environ["GITHUB_REPOSITORY"]
    runs = gh("run", "list", "--repo", repo, "--workflow", "publish.yml", "--branch", "main", "--limit", "50",
              "--json", "status,conclusion,headSha,url,startedAt")

    def pool_at(commit):
        tree = gh("api", f"repos/{repo}/git/trees/{commit}")["tree"]
        return next(entry["sha"] for entry in tree if entry["path"] == "pool")

    answer, reason = due(runs, output("git", "rev-parse", "HEAD:pool").strip(), pool_at)
    print(f"publish {'due' if answer else 'not due'}: {reason}")
    if path := os.environ.get("GITHUB_OUTPUT"):
        with open(path, "a") as f:
            f.write(f"due={str(answer).lower()}\n")


if __name__ == "__main__":
    main()
