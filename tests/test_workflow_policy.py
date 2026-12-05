"""Policy checks over .github/: pinned actions, and only the owner publishes.

A regression names the file and job so the fix is a one-line look.
"""

import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS = sorted((ROOT / ".github" / "workflows").glob("*.yml"))
ACTIONS = sorted((ROOT / ".github" / "actions").glob("*/action.yml"))

OWNER_ONLY = "github.actor == github.repository_owner"
PINNED = re.compile(r"^[\w.-]+/[\w.-]+(/[\w./-]+)?@[0-9a-f]{40}$")
USES_LINE = re.compile(r"^\s*(?:-\s+)?uses:\s*(\S+)(.*)$")

# Jobs that publish without the owner gate, with the reason each is safe.
EXEMPT_PUBLISHERS = {
    ("docker-pr.yml", "build"): (
        "pushes only the pr-<number> image tag, and runs only after a maintainer adds the build-docker label"
    ),
}


def _load(path: Path) -> dict:
    return yaml.safe_load(path.read_text())


def _rel(path: Path) -> str:
    return str(path.relative_to(ROOT))


def _steps(job: dict) -> list[dict]:
    return job.get("steps") or []


def _step_publishes(step: dict) -> bool:
    uses = str(step.get("uses", ""))
    action = uses.split("@")[0]
    if action == "docker/build-push-action":
        with_ = step.get("with") or {}
        return "push=true" in str(with_.get("outputs", "")) or with_.get("push") in (True, "true")
    if action in ("softprops/action-gh-release", "actions/deploy-pages", "peter-evans/dockerhub-description"):
        return True
    return "imagetools create" in str(step.get("run", ""))


def _publishing_jobs(path: Path) -> dict[str, dict]:
    """Jobs in `path` that push an image, create a release, deploy Pages or call a workflow that does."""
    jobs = _load(path).get("jobs") or {}
    found = {}
    for name, job in jobs.items():
        if any(_step_publishes(s) for s in _steps(job)):
            found[name] = job
            continue
        called = str(job.get("uses", ""))
        if called.startswith("./.github/workflows/"):
            callee = ROOT / called.removeprefix("./")
            if _publishing_jobs(callee):
                found[name] = job
    return found


def _owner_gated(jobs: dict, name: str, seen: frozenset = frozenset()) -> bool:
    """True when the job's own `if` names the owner, or a job it needs is itself owner-gated."""
    if name in seen:
        return False
    job = jobs[name]
    if OWNER_ONLY in " ".join(str(job.get("if", "")).split()):
        return True
    needs = job.get("needs") or []
    needs = [needs] if isinstance(needs, str) else needs
    return any(_owner_gated(jobs, n, seen | {name}) for n in needs if n in jobs)


def test_the_policy_finds_what_it_checks():
    assert len(WORKFLOWS) >= 10
    assert ACTIONS
    assert "ci.yml" in {p.name for p in WORKFLOWS}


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
    jobs = _load(path).get("jobs") or {}
    ungated = [
        f"{_rel(path)} job {name}"
        for name in _publishing_jobs(path)
        if (path.name, name) not in EXEMPT_PUBLISHERS and not _owner_gated(jobs, name)
    ]
    assert not ungated, (
        f"These jobs publish but are not gated on `{OWNER_ONLY}` (in their own `if` or a job they need):\n"
        + "\n".join(ungated)
    )


def test_the_publish_gate_is_exercised():
    publishers = {(p.name, name) for p in WORKFLOWS for name in _publishing_jobs(p)}
    assert ("ci.yml", "merge") in publishers
    assert ("emby-plugin.yml", "build-release") in publishers
    assert ("docs.yml", "deploy") in publishers


def test_exempt_publishers_still_publish():
    publishers = {(p.name, name) for p in WORKFLOWS for name in _publishing_jobs(p)}
    stale = set(EXEMPT_PUBLISHERS) - publishers
    assert not stale, f"Remove these from EXEMPT_PUBLISHERS, they no longer publish: {sorted(stale)}"


def test_ci_fails_loudly_on_a_push_by_anyone_but_the_owner():
    jobs = _load(ROOT / ".github" / "workflows" / "ci.yml")["jobs"]
    assert "owner-pushes-only" in jobs, "ci.yml needs an owner-pushes-only job"
    job = jobs["owner-pushes-only"]
    condition = " ".join(str(job.get("if", "")).split())
    assert "github.actor != github.repository_owner" in condition, "ci.yml owner-pushes-only must test the actor"
    assert "github.event_name == 'push'" in condition, "ci.yml owner-pushes-only must cover pushes"
    assert any("exit 1" in str(s.get("run", "")) for s in _steps(job)), "ci.yml owner-pushes-only must exit 1"


def test_ci_publishes_nothing_for_other_actors():
    jobs = _load(ROOT / ".github" / "workflows" / "ci.yml")["jobs"]
    assert OWNER_ONLY in " ".join(str(jobs["context"].get("if", "")).split()), "ci.yml job context must be owner-only"
    for name in ("build", "merge", "update-dockerhub-description"):
        assert _owner_gated(jobs, name), f"ci.yml job {name} must be gated on the owner, directly or through needs"
