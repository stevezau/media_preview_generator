"""Policy checks over .github/: pinned actions, and only the owner publishes.

A regression names the file and job so the fix is a one-line look. The publish checks are plain functions over a
parsed workflow, so the negative cases below break a copy of the real YAML and prove each check notices.
"""

import copy
import json
import os
import re
import subprocess
import tomllib
from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.tooling

ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS = sorted((ROOT / ".github" / "workflows").glob("*.yml"))
ACTIONS = sorted((ROOT / ".github" / "actions").glob("*/action.yml"))

OWNER = "github.actor == github.repository_owner && github.triggering_actor == github.repository_owner"
PUSH_OR_DISPATCH = "(github.event_name == 'push' || github.event_name == 'workflow_dispatch')"
NOT_OWNER_PUSH = (
    f"{PUSH_OR_DISPATCH} && (github.actor != github.repository_owner "
    "|| github.triggering_actor != github.repository_owner)"
)
# A workflow a published release starts, in place of a push.
NOT_OWNER_OTHERWISE = {"macos-icon-release.yml": NOT_OWNER_PUSH.replace("== 'push'", "== 'release'")}

# The job that starts each publishing chain, and the exact `if` it must carry. Everything that publishes in the
# same workflow has to reach one of these through `needs`, so a skipped root skips the rest.
GATE_ROOTS = {
    ("ci.yml", "context"): f"{PUSH_OR_DISPATCH} && {OWNER}",
    ("docs.yml", "deploy"): OWNER,
    ("emby-plugin.yml", "build-release"): OWNER,
    ("jellyfin-plugin.yml", "build-release"): OWNER,
    ("macos-icon-release.yml", "build"): OWNER,
    ("marker-agent.yml", "resolve"): OWNER,
}

# Jobs that can publish without the owner gate, with the reason each is safe.
EXEMPT_PUBLISHERS = {
    ("docker-pr.yml", "build"): (
        "pushes only the pr-<number> image tag, and consumes the build-docker label a maintainer added before "
        "it fetches any PR code"
    ),
    ("docker-pr-cleanup.yml", "cleanup"): "only deletes the pr-<number> image tag; checks out and runs no PR code",
    ("claude.yml", "claude"): (
        "holds id-token: write for the Claude app's OIDC token; it runs only on the owner's own comment, and "
        "tests/test_ai_workflow_policy.py pins that `if` exactly; rulesets keep it off dev, main and tags"
    ),
}

STATUS_FUNCTION = re.compile(r"\b(always|cancelled|failure|success)\s*\(")
PINNED = re.compile(r"^[\w.-]+/[\w.-]+(/[\w./-]+)?@[0-9a-f]{40}$")
USES_LINE = re.compile(r"^\s*(?:-\s+)?uses:\s*(\S+)(.*)$")
PUBLISHING_RUN = re.compile(
    r"docker\s+(buildx\s+imagetools\s+create|push)|gh\s+release\s+(create|upload|edit)|git\s+push"
)
PUBLISHING_USES = {
    "docker/bake-action",
    "softprops/action-gh-release",
    "actions/deploy-pages",
    "peter-evans/dockerhub-description",
}
PUBLISHING_PERMISSIONS = ("contents", "pages", "id-token", "packages")


def _load(path: Path) -> dict:
    return yaml.safe_load(path.read_text())


def _rel(path: Path) -> str:
    return str(path.relative_to(ROOT))


def _steps(job: dict) -> list[dict]:
    return job.get("steps") or []


def _normal(expression: object) -> str:
    return " ".join(str(expression).split())


def _publishes_in_steps(steps: list[dict]) -> bool:
    for step in steps:
        uses = str(step.get("uses", ""))
        action = uses.split("@")[0]
        with_ = step.get("with") or {}
        if action in PUBLISHING_USES:
            return True
        if action == "docker/build-push-action" and (
            "push=true" in str(with_.get("outputs", "")) or with_.get("push") not in (None, False, "false")
        ):
            return True
        if PUBLISHING_RUN.search(str(step.get("run", ""))):
            return True
        if uses.startswith("./.github/actions/"):
            composite = _load(ROOT / uses.removeprefix("./") / "action.yml")
            if _publishes_in_steps(_steps(composite.get("runs") or {})):
                return True
    return False


def _write_permission(permissions: object) -> bool:
    if permissions == "write-all":
        return True
    return isinstance(permissions, dict) and any(permissions.get(name) == "write" for name in PUBLISHING_PERMISSIONS)


def _publishing_jobs(doc: dict) -> set[str]:
    """Jobs that push an image, create a release, deploy Pages, hold a write scope or a Docker secret."""
    found = set()
    for name, job in (doc.get("jobs") or {}).items():
        permissions = job["permissions"] if "permissions" in job else doc.get("permissions")
        called = str(job.get("uses", ""))
        calls_publisher = called.startswith("./.github/workflows/") and _publishing_jobs(
            _load(ROOT / called.removeprefix("./"))
        )
        if (
            _write_permission(permissions)
            or "secrets.DOCKER" in json.dumps(job)
            or _publishes_in_steps(_steps(job))
            or calls_publisher
        ):
            found.add(name)
    return found


def _needs(job: dict) -> list[str]:
    needs = job.get("needs") or []
    return [needs] if isinstance(needs, str) else list(needs)


def _gated(filename: str, jobs: dict, name: str, seen: frozenset = frozenset()) -> bool:
    """A root carries its exact expected `if`. Any other job needs a gated job and must not override the skip."""
    if (filename, name) in GATE_ROOTS:
        return _normal(jobs[name].get("if", "")) == GATE_ROOTS[(filename, name)]
    if name in seen or STATUS_FUNCTION.search(str(jobs[name].get("if", ""))):
        return False
    return any(_gated(filename, jobs, n, seen | {name}) for n in _needs(jobs[name]) if n in jobs)


def publish_violations(filename: str, doc: dict) -> list[str]:
    """One line per publishing job that the owner gate doesn't hold, naming the file and job."""
    jobs = doc.get("jobs") or {}
    problems = []
    for name in sorted(_publishing_jobs(doc)):
        if (filename, name) in EXEMPT_PUBLISHERS or _gated(filename, jobs, name):
            continue
        problems.append(
            f"{filename} job {name} publishes but isn't owner-gated: its `if` (or the root job it needs) must be "
            f"exactly the owner expression, and no job on the path may use always()/cancelled()/failure()"
        )
    return problems


def owner_job_violations(filename: str, doc: dict) -> list[str]:
    """`owner-pushes-only` must exist, fail the run, hold no permissions and test both actors."""
    job = (doc.get("jobs") or {}).get("owner-pushes-only")
    if job is None:
        return [f"{filename} has no owner-pushes-only job, so a stranger's push is skipped without a failure"]
    problems = []
    expected = NOT_OWNER_OTHERWISE.get(filename, NOT_OWNER_PUSH)
    if _normal(job.get("if", "")) != expected:
        problems.append(f"{filename} job owner-pushes-only has the wrong `if`; expected: {expected}")
    if not any("exit 1" in str(step.get("run", "")) for step in _steps(job)):
        problems.append(f"{filename} job owner-pushes-only must exit 1")
    if job.get("permissions") != {}:
        problems.append(f"{filename} job owner-pushes-only must set `permissions: {{}}`")
    return problems


def _expected_owner_workflows() -> list[str]:
    return sorted({name for name, _ in GATE_ROOTS})


def test_the_policy_finds_what_it_checks():
    assert len(WORKFLOWS) >= 10
    assert ACTIONS
    assert {p.name for p in WORKFLOWS} >= {name for name, _ in GATE_ROOTS} | {name for name, _ in EXEMPT_PUBLISHERS}


@pytest.mark.parametrize("path", [*WORKFLOWS, *ACTIONS], ids=_rel)
def test_every_action_is_pinned_to_a_full_commit_sha(path):
    refs = []
    doc = _load(path)
    if "jobs" in doc:
        for name, job in doc["jobs"].items():
            refs += [(name, job.get("uses"))]
            refs += [(name, s.get("uses")) for s in _steps(job)]
    else:
        refs += [("steps", s.get("uses")) for s in _steps(doc.get("runs") or {})]
    unpinned = [
        f"{_rel(path)} job {name}: {uses}"
        for name, uses in refs
        if uses and not str(uses).startswith("./") and not PINNED.match(str(uses))
    ]
    assert not unpinned, "Pin to a full 40-character commit SHA with a `# vX.Y.Z` comment:\n" + "\n".join(unpinned)


@pytest.mark.parametrize("path", [*WORKFLOWS, *ACTIONS], ids=_rel)
def test_every_pinned_action_names_its_release_in_a_comment(path):
    missing = []
    for number, line in enumerate(path.read_text().splitlines(), 1):
        match = USES_LINE.match(line)
        if match and not match.group(1).startswith("./") and not re.match(r"\s*#\s*v\d", match.group(2)):
            missing.append(f"{_rel(path)}:{number}: {match.group(1)}")
    assert not missing, "Add a trailing `# vX.Y.Z` comment naming the release the SHA is:\n" + "\n".join(missing)


@pytest.mark.parametrize("path", WORKFLOWS, ids=_rel)
def test_every_publishing_job_runs_only_for_the_owner(path):
    problems = publish_violations(path.name, _load(path))
    assert not problems, "\n".join(problems)


@pytest.mark.parametrize("filename", _expected_owner_workflows())
def test_every_workflow_with_a_publisher_fails_loudly_for_anyone_else(filename):
    problems = owner_job_violations(filename, _load(ROOT / ".github" / "workflows" / filename))
    assert not problems, "\n".join(problems)


def test_the_gate_roots_and_exemptions_are_real_publishers():
    for filename, name in [*GATE_ROOTS, *EXEMPT_PUBLISHERS]:
        doc = _load(ROOT / ".github" / "workflows" / filename)
        if (filename, name) in EXEMPT_PUBLISHERS:
            assert name in _publishing_jobs(doc), f"{filename} job {name} no longer publishes: drop its exemption"
        else:
            assert name in doc["jobs"], f"{filename} has no job {name}: update GATE_ROOTS"


def test_the_publish_path_is_found():
    ci = _publishing_jobs(_load(ROOT / ".github" / "workflows" / "ci.yml"))
    assert {"build", "merge", "update-dockerhub-description"} <= ci
    assert "deploy" in _publishing_jobs(_load(ROOT / ".github" / "workflows" / "docs.yml"))
    jellyfin = _publishing_jobs(_load(ROOT / ".github" / "workflows" / "jellyfin-plugin.yml"))
    assert {"build-release", "publish-site"} <= jellyfin
    agent = _publishing_jobs(_load(ROOT / ".github" / "workflows" / "marker-agent.yml"))
    assert {"build", "publish", "release"} <= agent


# Negative cases: each breaks a copy of the real workflow and the check must say so, naming the file and job.


def _mutated(filename: str, mutate) -> dict:
    doc = copy.deepcopy(_load(ROOT / ".github" / "workflows" / filename))
    mutate(doc["jobs"])
    return doc


def _set_if(job: str, expression: str):
    return lambda jobs: jobs[job].__setitem__("if", expression)


def _add_job(jobs: dict) -> None:
    jobs["sneaky"] = {"runs-on": "ubuntu-latest", "permissions": {"packages": "write"}, "steps": [{"run": "true"}]}


def _add_run(run: str):
    return lambda jobs: jobs.__setitem__("sneaky", {"runs-on": "ubuntu-latest", "steps": [{"run": run}]})


def _add_step(step: dict):
    return lambda jobs: jobs.__setitem__("sneaky", {"runs-on": "ubuntu-latest", "steps": [step]})


GATE_BREAKS = {
    "or true": ("ci.yml", "build", _set_if("context", f"{PUSH_OR_DISPATCH} && ({OWNER} || true)")),
    "no triggering_actor": (
        "ci.yml",
        "build",
        _set_if("context", f"{PUSH_OR_DISPATCH} && github.actor == github.repository_owner"),
    ),
    "gate removed": ("ci.yml", "build", lambda jobs: jobs["context"].pop("if")),
    "status function on the root": (
        "emby-plugin.yml",
        "build-release",
        _set_if("build-release", f"always() && {OWNER}"),
    ),
    "actor only": ("docs.yml", "deploy", _set_if("deploy", "github.actor == github.repository_owner")),
    "always() downstream": ("ci.yml", "merge", _set_if("merge", "always()")),
    "!cancelled() downstream": ("ci.yml", "build", _set_if("build", "!cancelled()")),
    "failure() on the release": ("marker-agent.yml", "release", _set_if("release", "failure()")),
    "needs dropped": ("ci.yml", "merge", lambda jobs: jobs["merge"].__setitem__("needs", ["test", "e2e"])),
    "new write job": ("ci.yml", "sneaky", _add_job),
    "docker push": ("ci.yml", "sneaky", _add_run("docker push example/image:dev")),
    "gh release create": ("emby-plugin.yml", "sneaky", _add_run("gh release create v1")),
    "gh release upload": ("emby-plugin.yml", "sneaky", _add_run("gh release upload v1 file")),
    "git push": ("docs.yml", "sneaky", _add_run("git push origin HEAD")),
    "templated push": (
        "ci.yml",
        "sneaky",
        _add_step(
            {"uses": "docker/build-push-action@" + "a" * 40, "with": {"push": "${{ github.event_name != 'x' }}"}}
        ),
    ),
    "bake": ("ci.yml", "sneaky", _add_step({"uses": "docker/bake-action@" + "a" * 40})),
    "docker secret": ("ci.yml", "sneaky", _add_step({"run": "true", "env": {"P": "${{ secrets.DOCKER_PASSWORD }}"}})),
}


@pytest.mark.parametrize(("filename", "job", "mutate"), GATE_BREAKS.values(), ids=GATE_BREAKS)
def test_a_broken_gate_is_reported_with_the_file_and_job(filename, job, mutate):
    problems = publish_violations(filename, _mutated(filename, mutate))
    assert any(f"{filename} job {job} " in problem for problem in problems), problems


def test_a_publishing_local_composite_action_is_found(tmp_path, monkeypatch):
    action = tmp_path / ".github" / "actions" / "ship"
    action.mkdir(parents=True)
    (action / "action.yml").write_text(
        "runs:\n  using: composite\n  steps:\n    - run: docker push x\n      shell: bash\n"
    )
    monkeypatch.setitem(globals(), "ROOT", tmp_path)
    doc = {"jobs": {"ship": {"runs-on": "ubuntu-latest", "steps": [{"uses": "./.github/actions/ship"}]}}}
    assert _publishing_jobs(doc) == {"ship"}


OWNER_JOB_BREAKS = {
    "job missing": ("docs.yml", lambda jobs: jobs.pop("owner-pushes-only")),
    "actor only": (
        "emby-plugin.yml",
        _set_if("owner-pushes-only", f"{PUSH_OR_DISPATCH} && github.actor != github.repository_owner"),
    ),
    "never fails": (
        "jellyfin-plugin.yml",
        lambda jobs: jobs["owner-pushes-only"]["steps"][0].__setitem__("run", "echo hi"),
    ),
    "holds permissions": (
        "marker-agent.yml",
        lambda jobs: jobs["owner-pushes-only"].__setitem__("permissions", {"contents": "read"}),
    ),
    "ci job weakened": ("ci.yml", _set_if("owner-pushes-only", "github.actor != github.repository_owner")),
}


@pytest.mark.parametrize(("filename", "mutate"), OWNER_JOB_BREAKS.values(), ids=OWNER_JOB_BREAKS)
def test_a_broken_owner_pushes_only_job_is_reported_with_the_file(filename, mutate):
    problems = owner_job_violations(filename, _mutated(filename, mutate))
    assert problems
    assert all(problem.startswith(filename) for problem in problems)


def _workflow(name: str) -> dict:
    return _load(ROOT / ".github" / "workflows" / name)


@pytest.mark.parametrize("path", WORKFLOWS, ids=_rel)
def test_every_job_limits_its_run_time(path):
    # Without one a hung step holds the runner for GitHub's six-hour default. A called workflow limits its own jobs.
    missing = [n for n, job in _load(path)["jobs"].items() if "uses" not in job and "timeout-minutes" not in job]
    assert not missing, f"{path.name}: add timeout-minutes to {missing}"


def test_only_dev_and_release_tags_build_a_published_image():
    jobs = _workflow("ci.yml")["jobs"]
    assert _normal(jobs["build"]["if"]) == "github.ref_type == 'tag' || github.ref == 'refs/heads/dev'"
    assert "build" in jobs["merge"]["needs"]


def test_the_pushed_image_is_checked_before_its_digest_reaches_merge():
    steps = [step.get("name") for step in _workflow("ci.yml")["jobs"]["build"]["steps"]]
    assert steps.index("Build and push by digest") < steps.index("Check the pushed image")
    assert steps.index("Check the pushed image") < steps.index("Upload digest")


def test_a_pr_image_is_built_only_by_adding_the_label():
    # A push or reopen event can carry a label added for an earlier head, which nobody reviewed.
    doc = _workflow("docker-pr.yml")
    trigger = (doc.get(True) or doc["on"])["pull_request_target"]
    assert trigger["types"] == ["labeled"]
    assert "paths-ignore" not in trigger
    job = doc["jobs"]["build"]
    assert job["if"] == "github.event.label.name == 'build-docker'"
    # A workflow-level group would let any other label cancel a running build.
    assert "concurrency" not in doc
    assert job["concurrency"]["cancel-in-progress"] is True


def test_the_pr_image_is_checked_with_a_script_the_pr_cannot_change():
    steps = _workflow("docker-pr.yml")["jobs"]["build"]["steps"]
    (step,) = [s for s in steps if "check_image.py" in s.get("run", "")]
    assert step["env"]["WORKFLOW_SHA"] == "${{ github.workflow_sha }}"
    assert 'python3 -I "$RUNNER_TEMP/check_image.py"' in step["run"]
    assert "scripts/check_image.py?ref=$WORKFLOW_SHA" in step["run"]


@pytest.mark.parametrize(
    ("printed", "error", "code", "exit_code", "deleted"),
    [
        ("11\n12", "", 0, 0, ["11", "12"]),
        ("", "", 0, 0, []),
        ('{"message":"Not Found"}', "gh: Not Found (HTTP 404)", 1, 0, []),
        ('{"message":"Bad credentials"}', "gh: Bad credentials (HTTP 401)", 1, 1, []),
        ("", "error connecting to api.github.com", 1, 1, []),
    ],
    ids=["found", "none", "no package", "refused", "no answer"],
)
def test_the_pr_image_cleanup_deletes_only_after_a_lookup_that_worked(
    printed, error, code, exit_code, deleted, tmp_path
):
    gh = tmp_path / "gh"
    gh.write_text(
        "#!/bin/sh\n"
        'case "$*" in\n'
        '  *DELETE*) echo "${4##*/}" >> "$DELETED" ;;\n'
        '  *) printf "%s" "$PRINTED"; printf "%s" "$ERROR" >&2; exit "$CODE" ;;\n'
        "esac\n"
    )
    gh.chmod(0o755)
    log = tmp_path / "deleted"
    log.touch()
    (step,) = _workflow("docker-pr-cleanup.yml")["jobs"]["cleanup"]["steps"]
    env = {"PATH": f"{tmp_path}:{os.environ['PATH']}", "PR_NUMBER": "7", "OWNER": "o", "PACKAGE": "p"}
    env |= {"PRINTED": printed, "ERROR": error, "CODE": str(code), "DELETED": str(log)}
    result = subprocess.run(["bash", "-c", step["run"]], env=env, capture_output=True, text=True)
    assert result.returncode == exit_code, result.stdout + result.stderr
    assert log.read_text().split() == deleted


def test_ci_and_pre_commit_use_the_ruff_the_dev_extras_pin():
    root = Path(__file__).resolve().parents[1]
    dev = tomllib.loads((root / "pyproject.toml").read_text())["project"]["optional-dependencies"]["dev"]
    [pin] = [requirement for requirement in dev if requirement.startswith("ruff")]
    name, _, version = pin.partition("==")
    assert (name, bool(re.fullmatch(r"\d+\.\d+\.\d+", version))) == ("ruff", True), pin
    hooks = yaml.safe_load((root / ".pre-commit-config.yaml").read_text())["repos"]
    [rev] = [repo["rev"] for repo in hooks if repo["repo"].endswith("ruff-pre-commit")]
    assert rev == f"v{version}"
    ci = (root / ".github" / "workflows" / "ci.yml").read_text()
    assert "ruff==[0-9.]+" in ci
    assert not re.search(r"ruff==\d", ci)


def test_the_real_server_job_fails_a_test_whose_server_is_missing():
    # The suite reads one variable (tests/integration/conftest.py): under another name every such test skips.
    jobs = _load(ROOT / ".github" / "workflows" / "ci.yml")["jobs"]
    steps = _steps(jobs["e2e-real-vendors"])
    [run] = [step for step in steps if step.get("name") == "Run integration tests"]

    assert run["env"]["REQUIRE_LIVE_SERVERS"] == "1"
    # up.sh exits non-zero when a server stays unhealthy or can't be set up, and no step may carry on past that.
    assert [step for step in steps if step.get("run", "").strip() == "bash up.sh"]
    assert [step.get("name") for step in steps if step.get("continue-on-error")] == []


def test_every_ci_test_job_keeps_pytests_temp_folders_in_ram():
    assert _load(ROOT / ".github" / "workflows" / "ci.yml")["env"]["PYTEST_DEBUG_TEMPROOT"] == "/dev/shm"
