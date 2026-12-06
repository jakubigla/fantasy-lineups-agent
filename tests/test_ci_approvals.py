"""mise.toml's `ci:approvals` script, run as mise runs it (`sh -o errexit -c`) with `gh` and `mise` stubbed.

The job posts loop:approvals's result as a commit status, which the ruleset requires. A missing proof
fails that status, not the job (#142); the job fails only when it could not do its own work: a gh or
config error that approvals.py prints to stdout with exit 1 is not a verdict (#143).
"""

import os
import shutil
import subprocess
import tomllib
from dataclasses import dataclass
from pathlib import Path

import pytest

MISE_TOML = Path(__file__).resolve().parents[1] / "mise.toml"
PR = "143"
HEAD = "deadbeef"

pytestmark = pytest.mark.skipif(shutil.which("sh") is None, reason="needs a POSIX sh")

GH = f"""#!/bin/sh
echo "gh $*" >> "$GHLOG"
case "$*" in
  "pr view"*) printf '{HEAD}\\tfalse\\tsomeone\\tfalse\\n' ;;
  *"/statuses/"*) [ "${{POST_FAIL:-0}}" = 1 ] && {{ echo "HTTP 502: Bad Gateway" >&2; exit 1; }}; echo '{{}}' ;;
  "api repos/"*"--jq .allow_auto_merge") echo true ;;
esac
exit 0
"""

MISE = """#!/bin/sh
echo "mise $*" >> "$GHLOG"
[ -n "${MISE_OUT:-}" ] && printf '%s\\n' "$MISE_OUT"
[ -n "${MISE_ERR:-}" ] && printf '%s\\n' "$MISE_ERR" >&2
exit "${MISE_CODE:-0}"
"""


@dataclass
class Run:
    code: int
    output: str
    calls: list[str]

    @property
    def status(self) -> str | None:
        """The last state the job posted (a refused POST is still logged), or None."""
        posted = [c for c in self.calls if f"/statuses/{HEAD} " in c]
        return posted[-1].split("state=")[1].split()[0] if posted else None

    @property
    def merged(self) -> bool:
        return any(c.startswith("gh pr merge") for c in self.calls)


def run_job(tmp_path: Path, code: int, out: str = "", err: str = "", **env: str) -> Run:
    script = tomllib.loads(MISE_TOML.read_text())["tasks"]["ci:approvals"]["run"]
    stubs = tmp_path / "bin"
    stubs.mkdir()
    for name, body in (("gh", GH), ("mise", MISE)):
        (stubs / name).write_text(body)
        (stubs / name).chmod(0o755)
    log = tmp_path / "calls.log"
    log.touch()
    done = subprocess.run(
        ["sh", "-o", "errexit", "-c", script],
        env={
            "PATH": f"{stubs}{os.pathsep}{os.environ['PATH']}",
            "HOME": str(tmp_path),
            "GHLOG": str(log),
            "GITHUB_REPOSITORY": "o/r",
            "EVENT": "pull_request",
            "ACTION": "labeled",
            "PR": PR,
            "RUN_URL": "https://example.invalid/run",
            "MISE_CODE": str(code),
            "MISE_OUT": out,
            "MISE_ERR": err,
            **env,
        },
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    return Run(done.returncode, done.stdout + done.stderr, log.read_text().splitlines())


@pytest.mark.parametrize(
    "verdict",
    [
        f"PR #{PR}: its body has no `## Evidence` section with content",
        f"PR #{PR} is high risk (a path), and its newest verdict came from a lower tier (x)",
        "#142 lacks the `approved:spec` label",
        "#142: its spec is the owner's to approve under `spec.auto: true`, since it is a feature",
        "the PR names no issue: it needs a `Closes #<spec>` or `Part of #<spec>` line",
    ],
)
def test_a_missing_proof_fails_the_status_not_the_job(tmp_path, verdict):
    run = run_job(tmp_path, 1, out=verdict)
    assert (run.code, run.status, run.merged) == (0, "failure", False), run.output
    assert f"loop:approvals merge {PR}" in "\n".join(run.calls)


def test_a_missing_proof_never_turns_on_auto_merge(tmp_path):
    run = run_job(tmp_path, 1, out=f"PR #{PR}: no verifier review posted", APP_TOKEN="true")
    assert (run.code, run.status, run.merged) == (0, "failure", False), run.output


@pytest.mark.parametrize(
    "line",
    [
        "HTTP 502: Bad Gateway (https://api.github.com/graphql)",
        "GraphQL: Resource not accessible by integration (repository.pullRequest)",
        f"PR #{PR}0: its body has no `## Evidence` section with content",
    ],
)
def test_a_gh_error_on_stdout_is_not_a_verdict(tmp_path, line):
    # approvals.py prints a handled gh or config error to stdout and exits 1, as it does a verdict
    run = run_job(tmp_path, 1, out=line)
    assert (run.code, run.status, run.merged) == (1, "failure", False), run.output


def test_a_crash_that_printed_nothing_fails_the_job(tmp_path):
    run = run_job(tmp_path, 1, err="Traceback (most recent call last):\nKeyError: 'body'")
    assert (run.code, run.status, run.merged) == (1, "failure", False), run.output


def test_another_exit_fails_the_job(tmp_path):
    run = run_job(tmp_path, 2, err="usage error")
    assert (run.code, run.status) == (1, "failure"), run.output


def test_a_status_that_fails_to_post_fails_the_job(tmp_path):
    run = run_job(tmp_path, 1, out=f"PR #{PR}: no verifier review posted", POST_FAIL="1")
    assert (run.code, run.status, run.merged) == (1, "failure", False), run.output


def test_waiting_posts_pending_and_passes(tmp_path):
    run = run_job(tmp_path, 3, out=f"PR #{PR}: waits for check", APP_TOKEN="true")
    assert (run.code, run.status, run.merged) == (0, "pending", False), run.output


@pytest.mark.parametrize("app, merged", [("true", True), ("", False)])
def test_every_proof_holding_posts_success(tmp_path, app, merged):
    run = run_job(tmp_path, 0, APP_TOKEN=app)
    assert (run.code, run.status, run.merged) == (0, "success", merged), run.output
