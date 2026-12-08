"""Run a suite as an Opik experiment: `uv run python -m evals.harness.run planner --trials 3`.

`--check` builds the workspaces and imports the agent without any model call.
"""
import argparse
import hashlib
import os
import subprocess
import sys
import time
import uuid

import yaml

from evals.harness import checks, workspace
from evals.harness.prepare import slug_of

# suite -> (its models in `podcast_generation.agents.models`, space separated, its checks of (task output, source lines, case))
SUITES = {
    "planner": ("SCRIPT_PLANNER_MODEL", lambda out, source, case: checks.plan_scores(out["plan"], source, case)),
    "expert": ("EXPERT_BUILDER_MODEL", lambda out, source, case: checks.persona_scores(out["persona"], source, case)),
    "drafter": ("SCRIPT_DRAFTER_MODEL", lambda out, source, case: checks.script_scores(out["script"], source, case)),
    "judges": ("EVALUATOR_MODEL", lambda out, source, case: checks.judge_scores(out, case)),
    "director": ("DIRECTOR_MODEL", lambda out, source, case: checks.decision_scores(out, case)),
    "report": ("REPORT_WRITER_MODEL", lambda out, source, case: checks.report_scores(out["report"], source, case)),
    "qa": ("CHAT_MODEL", lambda out, source, case: checks.qa_scores(out, case)),
    "infographic": ("PROMPT_ENHANCER_MODEL IMG_GEN_MODEL IMG_CRITIC_DECISION_MODEL IMG_CRITIC_MODEL",
                    lambda out, source, case: checks.infographic_scores(out, source, case)),
}


def _sha(path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()[:12]


def load_cases(suite: str, names: list[str]) -> dict[str, dict]:
    """The suite's cases by name, each carrying the fingerprint of its fixture."""
    files = {p.stem: p for p in sorted((workspace.PROBLEMS / suite).glob("*.yaml"))}
    if unknown := set(names) - set(files):
        sys.exit(f"Unknown case(s) {sorted(unknown)}. Available: {sorted(files)}")
    cases = {}
    for name in names or files:
        case = yaml.safe_load(files[name].read_text(encoding="utf-8"))
        fixture = workspace.FIXTURES / case["fixture"]
        if not fixture.is_dir():
            sys.exit(f"Case '{name}' needs the fixture '{case['fixture']}', which does not exist. Build it with "
                     f"`uv run python -m evals.harness.prepare --name {case['fixture']} --title \"{case['book_title']}\"`")
        inputs = {}
        if needed := case.get("needs"):  # a file of the fixture that has to be made first, such as a frozen plan
            if not (fixture / needed).is_file():
                print(f"Skipping '{name}': {(fixture / needed).relative_to(workspace.REPO).as_posix()} does not exist "
                      "yet (see evals/README.md).")
                continue
            inputs["needs_sha"] = _sha(fixture / needed)
        if script := case.get("script_file"):
            inputs["script_sha"] = _sha(workspace.PROBLEMS / suite / script)
        cases[name] = {**case, **inputs, "case": name, "fixture_sha": workspace.fingerprint(fixture)}
    if not cases:
        sys.exit("No case can run.")
    return cases


def run_case(item: dict, stage: str, run_dir, timeout: float, suite: str) -> dict:
    """One trial of one case, in a fresh workspace."""
    run_id = f"{item['case']}-{uuid.uuid4().hex[:6]}"
    home = run_dir / run_id
    workspace.create(home, workspace.FIXTURES / item["fixture"])
    job = {**item, "stage": stage, "suite": suite, "thread_id": f"eval::{run_dir.name}::{run_id}"}
    result = workspace.run_worker(home, job, timeout)
    return {**result, "workspace": home.relative_to(workspace.REPO).as_posix()}


def sync_dataset(client, suite: str, cases: dict[str, dict]):
    """Make the suite's Opik dataset match the case files and return (dataset, the item ids of `cases`).

    An unchanged case keeps its item, and so stays comparable across experiments."""
    dataset = client.get_or_create_dataset(f"evals-{suite}", project_name=workspace.EVAL_PROJECT)
    known = {p.stem for p in (workspace.PROBLEMS / suite).glob("*.yaml")}
    current, outdated = set(), []
    for item in dataset.get_items():
        name = item.get("case")
        content = {k: v for k, v in item.items() if k != "id"}
        if name not in known or (name in cases and (content != cases[name] or name in current)):
            outdated.append(item["id"])
        elif name in cases:
            current.add(name)
    if outdated:
        dataset.delete(outdated)
    if new := [case for name, case in cases.items() if name not in current]:
        dataset.insert(new)
    return dataset, [item["id"] for item in dataset.get_items() if item.get("case") in cases]


def _git(*args: str) -> str:
    return subprocess.run(["git", *args], cwd=workspace.REPO, capture_output=True, text=True, check=False).stdout.strip()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("suite", choices=SUITES)
    parser.add_argument("--case", action="append", default=[], help="run only this case (repeatable)")
    parser.add_argument("--trials", type=int, default=3)
    parser.add_argument("--label", default="", help="name for the experiment, e.g. baseline or shorter-prompt")
    parser.add_argument("--parallel", type=int, default=1, help="runs at the same time (mind the rate limits)")
    parser.add_argument("--timeout", type=float, default=2400, help="seconds per run")
    parser.add_argument("--check", action="store_true", help="test the setup only: no model calls, nothing sent to Opik")
    args = parser.parse_args()

    cases = load_cases(args.suite, args.case)
    commit = _git("rev-parse", "--short", "HEAD")
    name = f"{args.suite}-{args.label or commit}-{time.strftime('%m%d-%H%M%S')}"

    if args.check:
        failed = False
        for case in cases.values():
            result = run_case(case, "check", workspace.RUNS / f"check-{name}", 300, args.suite)
            print(f"{case['case']}: {result.get('error') or 'ok'}  ({result['workspace']})")
            failed |= "error" in result
        sys.exit(int(failed))

    os.environ["OPIK_PROJECT_NAME"] = workspace.EVAL_PROJECT  # before the package sets its own default
    import opik
    from opik.evaluation import evaluate

    from podcast_generation.agents import (
        models,  # also loads .env, which holds the Opik credentials
    )

    def task(item: dict) -> dict:
        return run_case(item, args.suite, workspace.RUNS / name, args.timeout, args.suite)

    def score(dataset_item: dict, task_outputs: dict) -> list:
        results = checks.health_scores(task_outputs)
        if task_outputs.get("error"):
            return results
        slug = slug_of(dataset_item["book_title"])
        book = workspace.FIXTURES / dataset_item["fixture"] / "data" / slug / "book_content.md"
        source = checks.source_lines(book.read_text(encoding="utf-8"))
        return results + SUITES[args.suite][1](task_outputs, source, dataset_item)

    dataset, item_ids = sync_dataset(opik.Opik(), args.suite, cases)
    evaluate(
        dataset=dataset,
        task=task,
        scoring_functions=[score],
        experiment_name=name,
        experiment_config={
            "commit": commit,
            "uncommitted_changes": bool(_git("status", "--porcelain", "--", "podcast_generation")),
            "model": ", ".join(getattr(models, attr) for attr in SUITES[args.suite][0].split()),
            "judge_model": models.DECISION_JUDGE,
            "trials": args.trials,
        },
        dataset_item_ids=item_ids,
        trial_count=args.trials,
        task_threads=args.parallel,
    )
    print(f"Outputs: {(workspace.RUNS / name).relative_to(workspace.REPO).as_posix()}")


if __name__ == "__main__":
    main()
