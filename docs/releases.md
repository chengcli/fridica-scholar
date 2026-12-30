# CI and releases

## Check a change

[Continuous Integration](../.github/workflows/ci.yml) runs on branch pushes,
on non-draft pull requests to `main`, and on manual dispatch. If a branch already
has a PR to `main`, the PR handles its checks. Converting it to a draft cancels
active PR checks. A tag push does not start another build.

The first job runs the local pre-commit hooks, tests the release helper and
checks the workflow definitions with actionlint. With Python 3.11 or newer
and Rust with rustfmt, set up the hooks once per checkout from the repository
root on macOS or Linux. Skip the first command if you already have a `.venv`.

```sh
python -m venv .venv
.venv/bin/python -m pip install -r requirements-dev.txt
.venv/bin/pre-commit install
```

The hooks use `.venv` even when the shell has another environment active.
Repeat the install from `requirements-dev.txt` when the pins change.
Ruff applies safe fixes to staged Python files. When it changes a file,
review the diff, stage the intended changes and retry the commit. CI also
fails if any fixes are still needed.

To check all tracked files and run the release checks locally, run

```sh
.venv/bin/pre-commit run --all-files --show-diff-on-failure
python -m unittest discover -s .github/scripts -p 'test_*.py' -v
actionlint
```

Linux x86-64 and macOS arm64 jobs run Clippy, workspace tests and isolated
feature builds. Each builds a CPython stable-ABI wheel once and runs the
installed-wheel tests on Python 3.11. The compatibility jobs install those
same wheels on 3.10, 3.12 and 3.13. Linux also runs the Node plugin tests,
PostgreSQL integration and migration tests, service tests and backup round trip.
All tests run without personal library credentials or live provider keys.

Download the wheel for your platform from the run's **Artifacts** section.
The Linux artifact also includes the source archive. The separate
`fridica-scholar-zotero` artifact contains the XPI.

## Create a GitHub release

[Auto Tag on PR Merge](../.github/workflows/cd.yml) waits for successful CI
on a push to `main` and checks the tested SHA against the merged PR. A direct
push without a merged PR is skipped. The job uses the repository's GitHub
Actions token. The release job needs permission to create tags and releases.

The first release uses the version declared in the Rust and Python manifests,
lockfile and Zotero plugin. For subsequent PRs, use at most one of
`release:major`, `release:minor` and `release:patch`. No label defaults to patch.
The next version is the greater of the declared version and the selected bump
from the highest existing stable `vX.Y.Z` tag. Conflicting labels stop tagging.
A rerun reuses a release tag already on the tested commit.

The tag points to the tested merge commit. The build applies the tag version
to the package manifests, lockfile and plugin in its temporary checkout.
It never pushes a version commit back to `main`. Use release distributions for
the tag's exact version. A direct source install reports the version checked
into that commit, which may be older. The GitHub release includes generated
notes and the versioned Zotero XPI. This step does not publish to PyPI or edit
the Zotero update feed.

## Publish to PyPI

Configure a [PyPI trusted publisher](https://docs.pypi.org/trusted-publishers/)
for `chengcli/fridica-scholar`, workflow `release.yml`, environment `pypi`.
Alternatively, set a project-scoped `PYPI_API_TOKEN` secret in that environment.
Protect the environment with deployment rules appropriate for your maintainers.

1. Open **Actions → Publish to PyPI → Run workflow** on `main`.
2. Enter an existing published GitHub release tag, such as `v0.6.0`.
3. Select **Both** for a complete release. **Ubuntu** builds the Linux wheel and
   source archive. **MacOS** builds only the Apple Silicon wheel.
4. Check the selected builds and approve the environment deployment if required.

The workflow resolves the tag to a commit on `main`, builds and verifies the
selected distributions, and publishes only after every selected build succeeds.
Only the final job can request a PyPI identity token. PyPI filenames are
immutable. Choose a missing platform only when its files have not been published.
