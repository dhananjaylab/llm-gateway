"""
test_ci_workflows.py

Phase 6 addition. Same rationale as test_alert_rule_syntax.py (Phase 4):
there's no `act` or a real GitHub Actions runner in this test environment
to actually execute .github/workflows/*.yml, but the class of mistake
that matters most for a checked-in CI config — invalid YAML, a job with
no steps, a matrix entry missing a required field, a workflow that
silently references a file this repo doesn't have — is catchable without
one. Full semantic validation (does the workflow actually pass on GitHub's
runners) is inherently something only GitHub Actions itself can confirm;
this test narrows what's left to check by hand after a change to these
files to "did the YAML actually change in the way I meant."
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

_REPO_ROOT = Path(__file__).resolve().parents[2]
_WORKFLOWS_DIR = _REPO_ROOT / ".github" / "workflows"
_DEPENDABOT_PATH = _REPO_ROOT / ".github" / "dependabot.yml"


_YAML_1_1_BOOLS = {
    "yes": True, "Yes": True, "YES": True,
    "true": True, "True": True, "TRUE": True,
    "no": False, "No": False, "NO": False,
    "false": False, "False": False, "FALSE": False,
}
# "on"/"off" (in any casing) are the one corner of YAML 1.1's bool literal
# set that GitHub Actions workflows rely on staying a plain STRING -- `on:`
# is the trigger-list key, and `on: true` never appears anywhere in a real
# workflow. Excluding just those two from the constructor below (while
# still resolving true/false/yes/no to real Python bools, e.g. `push: false`
# in ci.yml's docker-build step) is what keeps `doc["on"]` a normal dict
# lookup instead of silently needing to become `doc[True]`.
_KEEP_AS_STRING = {"on", "On", "ON", "off", "Off", "OFF"}


def _bool_constructor(loader: yaml.SafeLoader, node: yaml.ScalarNode):
    """
    Convert YAML boolean literals to Python booleans while preserving configured values as strings.
    
    Parameters:
    	loader (yaml.SafeLoader): YAML loader constructing the scalar value.
    	node (yaml.ScalarNode): Scalar node to convert.
    
    Returns:
    	The preserved string or corresponding Python boolean value.
    """
    value = loader.construct_scalar(node)
    if value in _KEEP_AS_STRING:
        return value
    return _YAML_1_1_BOOLS.get(value, value)


class _WorkflowSafeLoader(yaml.SafeLoader):
    pass


_WorkflowSafeLoader.add_constructor("tag:yaml.org,2002:bool", _bool_constructor)


def _load(path: Path) -> dict:
    """
    Load a workflow YAML file into a dictionary.
    
    Parameters:
    	path (Path): Path to the YAML workflow file.
    
    Returns:
    	dict: Parsed workflow configuration.
    """
    with open(path, encoding="utf-8") as f:
        return yaml.load(f, Loader=_WorkflowSafeLoader)


@pytest.fixture(scope="module")
def ci_doc() -> dict:
    """
    Load the CI workflow configuration.
    
    Returns:
    	dict: The parsed contents of the CI workflow file.
    """
    assert (_WORKFLOWS_DIR / "ci.yml").exists()
    return _load(_WORKFLOWS_DIR / "ci.yml")


@pytest.fixture(scope="module")
def integration_doc() -> dict:
    """
    Load and parse the integration workflow configuration.
    
    Returns:
        dict: The parsed contents of integration.yml.
    """
    assert (_WORKFLOWS_DIR / "integration.yml").exists()
    return _load(_WORKFLOWS_DIR / "integration.yml")


# -- ci.yml (the fast, every-push/PR workflow) --------------------------


def test_ci_workflow_triggers_on_push_and_pull_request(ci_doc):
    triggers = ci_doc["on"]
    assert "push" in triggers
    assert "pull_request" in triggers
    assert "main" in triggers["push"]["branches"]
    assert "main" in triggers["pull_request"]["branches"]


def test_ci_workflow_has_lint_test_and_docker_build_jobs(ci_doc):
    jobs = ci_doc["jobs"]
    assert {"lint", "test", "docker-build"} <= jobs.keys()
    for job in jobs.values():
        assert job.get("steps"), "every job must have at least one step"


def test_ci_workflow_pytest_step_runs_the_full_suite_not_a_subset(ci_doc):
    steps = ci_doc["jobs"]["test"]["steps"]
    run_commands = [s.get("run", "") for s in steps]
    assert any(cmd.strip() == "pytest -v" for cmd in run_commands), (
        "the test job must run the whole suite (`pytest -v`), matching the README's "
        "documented `211 passed, 7 skipped` baseline -- not a narrowed-down subset "
        "that would silently stop covering something"
    )


def test_ci_workflow_docker_build_matrix_covers_both_images(ci_doc):
    matrix_images = ci_doc["jobs"]["docker-build"]["strategy"]["matrix"]["image"]
    names = {entry["name"] for entry in matrix_images}
    assert names == {"gateway", "mock-providers"}
    for entry in matrix_images:
        # Both Dockerfiles this job builds must actually exist in the repo
        # -- a typo'd path here would otherwise only surface once this
        # workflow actually runs on GitHub, not from reading the YAML.
        assert (_REPO_ROOT / entry["dockerfile"]).exists(), entry["dockerfile"]

    build_step = ci_doc["jobs"]["docker-build"]["steps"][-1]
    assert build_step["with"]["push"] is False, (
        "this job verifies the Dockerfiles still build -- it must never push an "
        "image anywhere; a registry-publish job is a deliberate non-goal, see "
        "ci.yml's own header comment"
    )


def test_ci_workflow_grants_no_write_permissions(ci_doc):
    """Principle of least privilege: this workflow only reads the repo,
    lints, tests, and builds (never pushes) -- it should never need
    anything beyond `contents: read`."""
    assert ci_doc.get("permissions") == {"contents": "read"}


# -- integration.yml (the heavy, docker-compose workflow) --------------


def test_integration_workflow_does_not_run_on_every_pull_request(integration_doc):
    """The whole point of splitting this into a second workflow (see its
    own header) is that a routine PR must not be blocked on bringing up
    10 containers -- confirm `pull_request` was never wired in here."""
    assert "pull_request" not in integration_doc["on"]
    assert "push" in integration_doc["on"]
    assert "workflow_dispatch" in integration_doc["on"]


def _compose_jobs(integration_doc: dict) -> list[dict]:
    """Jobs that bring up the docker-compose stack. Phase 9b added a job
    (`cache-real-redis`) that uses a plain Redis service container instead,
    so the teardown/health-check guards below apply only to jobs that
    actually start compose -- and the assert keeps this from silently
    matching zero jobs if the step text is ever reworded."""
    jobs = [
        job
        for job in integration_doc["jobs"].values()
        if any("docker compose up" in s.get("run", "") for s in job["steps"])
    ]
    assert jobs, "expected at least one integration job that runs `docker compose up`"
    return jobs


def test_integration_workflow_always_tears_down_the_stack(integration_doc):
    for job in _compose_jobs(integration_doc):
        down_steps = [
            s
            for s in job["steps"]
            if "docker compose down" in s.get("run", "")
        ]
        assert down_steps, f"job {job.get('name')} never tears the stack down"
        assert down_steps[0].get("if") == "always()", (
            "teardown must run even if an earlier step failed, or a failed CI run "
            "leaks running containers on the runner"
        )


def test_integration_workflow_health_check_uses_the_same_script_the_readme_documents(
    integration_doc,
):
    for job in _compose_jobs(integration_doc):
        wait_steps = [s for s in job["steps"] if "verify_stack_healthy.sh" in s.get("run", "")]
        assert wait_steps, f"job {job.get('name')} never waits on scripts/verify_stack_healthy.sh"
    assert (_REPO_ROOT / "scripts" / "verify_stack_healthy.sh").exists()


def test_integration_workflow_cache_job_runs_against_real_redis_8_and_cannot_skip_silently(
    integration_doc,
):
    """Phase 9b close-out: the cache job is the only place VADD/VSIM and
    per-field HEXPIRE hit a real server. It must use a Redis 8 image and set
    REQUIRE_REAL_REDIS so an outage FAILS the job instead of skipping every
    test and reporting green."""
    job = integration_doc["jobs"]["cache-real-redis"]
    image = job["services"]["redis"]["image"]
    assert image.startswith("redis:8"), f"cache job must use Redis 8, got {image}"
    assert job["env"]["REQUIRE_REAL_REDIS"] == "1"
    assert job["env"]["REDIS_URL"].startswith("redis://localhost:6379")
    runs = [s.get("run", "") for s in job["steps"]]
    assert any("tests/integration/test_cache_real_redis.py" in r for r in runs)
    assert (_REPO_ROOT / "tests" / "integration" / "test_cache_real_redis.py").exists()


def test_integration_workflow_load_test_job_is_opt_in_only(integration_doc):
    load_test_job = integration_doc["jobs"]["load-test"]
    assert load_test_job["if"] == "github.event_name == 'workflow_dispatch' && inputs.run_load_test"


# -- dependabot.yml --------------------------------------------------------


def test_dependabot_config_parses_and_covers_every_dependency_surface():
    assert _DEPENDABOT_PATH.exists()
    with open(_DEPENDABOT_PATH, encoding="utf-8") as f:
        doc = yaml.safe_load(f)

    ecosystems_and_dirs = {(u["package-ecosystem"], u["directory"]) for u in doc["updates"]}
    assert ("pip", "/") in ecosystems_and_dirs
    assert ("pip", "/deploy/mock-providers") in ecosystems_and_dirs
    assert ("docker", "/") in ecosystems_and_dirs
    assert ("docker", "/deploy/mock-providers") in ecosystems_and_dirs
    assert ("github-actions", "/") in ecosystems_and_dirs

    for update in doc["updates"]:
        assert update["schedule"]["interval"] in {"daily", "weekly", "monthly"}


def test_integration_workflow_sentinel_chaos_job_cannot_skip_and_always_tears_down(integration_doc):
    """Phase 10b: the chaos job is the only place a real failover happens. It
    must set REQUIRE_REAL_REDIS (a missing topology fails, not skips), point the
    test at the compose file's fixed sentinel addresses, and always tear down."""
    import yaml

    job = integration_doc["jobs"]["redis-sentinel-chaos"]
    assert job["env"]["REQUIRE_REAL_REDIS"] == "1"
    compose = yaml.safe_load((_REPO_ROOT / "docker-compose.ha.yml").read_text(encoding="utf-8"))
    sentinel_ips = {
        svc["networks"]["ha"]["ipv4_address"]
        for name, svc in compose["services"].items()
        if name.startswith("sentinel")
    }
    configured = {hp.split(":")[0] for hp in job["env"]["REDIS_SENTINELS"].split(",")}
    assert configured == sentinel_ips, "CI sentinel addresses must match docker-compose.ha.yml"
    # The kill command must name a service that exists and is the initial master.
    assert job["env"]["CHAOS_KILL_CMD"].endswith("kill redis-1")
    assert "redis-1" in compose["services"]
    runs = [s.get("run", "") for s in job["steps"]]
    assert any("tests/integration/test_redis_failover_chaos.py" in r for r in runs)
    down = [s for s in job["steps"] if "down -v" in s.get("run", "")]
    assert down and down[0].get("if") == "always()"
    assert (_REPO_ROOT / "tests" / "integration" / "test_redis_failover_chaos.py").exists()


def test_ha_compose_is_a_real_quorum_topology():
    import yaml

    compose = yaml.safe_load((_REPO_ROOT / "docker-compose.ha.yml").read_text(encoding="utf-8"))
    services = compose["services"]
    assert len([n for n in services if n.startswith("redis-")]) == 3
    assert len([n for n in services if n.startswith("sentinel-")]) == 3, "3 sentinels for a real majority"
    script = services["sentinel-1"]["entrypoint"][2]
    assert "sentinel monitor mymaster 172.28.0.11 6379 2" in script, "quorum 2 of 3"
    assert "down-after-milliseconds" in script and "failover-timeout" in script
    assert all(s["image"].startswith("redis:8") for s in services.values())
    addresses = [s["networks"]["ha"]["ipv4_address"] for s in services.values()]
    assert len(addresses) == len(set(addresses)), "duplicate static addresses"
