"""用相同的模型预算和隔离环境比较两套工具。"""

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path
from statistics import mean
from tempfile import TemporaryDirectory

from corecoder.agent import Agent
from corecoder.config import Config
from corecoder.permissions import Permission
from corecoder.sandbox import Sandbox, _git_env
from corecoder.tools import build_tools
from corecoder.trace import Trace
from corecoder.workspace import Workspace

_VARIANTS = ("baseline", "enhanced")


def load_tasks(path):
    text = path.read_text(encoding="utf-8").strip()
    try:
        tasks = json.loads(text)
    except json.JSONDecodeError:
        tasks = [json.loads(line) for line in text.splitlines() if line.strip()]
    if isinstance(tasks, dict):
        tasks = [tasks]
    if not tasks or len({task["instance_id"] for task in tasks}) != len(tasks):
        raise ValueError("Expected at least one task and unique instance_id values")
    for task in tasks:
        repo, commit = task["repo"], task["base_commit"]
        if not re.fullmatch(r"[\w.-]+/[\w.-]+", repo) or {".", ".."}.intersection(repo.split("/")):
            raise ValueError(f"Invalid SWE-bench repo: {repo}")
        if not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", commit):
            raise ValueError(f"Expected an immutable base_commit for {task['instance_id']}")
        if not task["problem_statement"].strip():
            raise ValueError(f"Missing problem_statement for {task['instance_id']}")
    return tasks


def sample_checkout(files, root):
    root.mkdir()
    for name, content in files.items():
        path = Path(name)
        if path.is_absolute() or not path.parts or set(path.parts) & {"..", ".git"} or "\\" in name:
            raise ValueError(f"Invalid fixture path: {name}")
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content.encode("utf-8"))

    # 固定提交元数据，JSONL 自带的源码可在任意机器重建相同提交。
    env = {**_git_env(), "GIT_AUTHOR_DATE": "2000-01-01T00:00:00Z",
           "GIT_COMMITTER_DATE": "2000-01-01T00:00:00Z"}
    git = ["git", "-C", str(root), "-c", "core.autocrlf=false"]
    subprocess.run([*git, "init", "-q", "--template=", "--object-format=sha1", "--initial-branch=main"], check=True, env=env)
    subprocess.run([*git, "add", "--", "."], check=True, env=env)
    subprocess.run([*git, "commit", "-qm", "Benchmark baseline"], check=True, env=env)
    return subprocess.check_output([*git, "rev-parse", "HEAD"], env=env, text=True).strip()


def checkout(task, root, repos_dir):
    repo = task["repo"]
    if repos_dir is None and "base_files" in task:
        actual = sample_checkout(task["base_files"], root)
        if actual != task["base_commit"]:
            raise ValueError(f"Fixture {task['instance_id']} produced {actual}, expected {task['base_commit']}")
        return
    origin = str(repos_dir / repo) if repos_dir is not None else "https://github.com/" + repo + ".git"
    subprocess.run(["git", "clone", "--template=", "--no-local", "--no-checkout", "--", origin, str(root)],
                   check=True, env=_git_env())
    subprocess.run(["git", "-C", str(root), "checkout", "--detach", task["base_commit"], "--"],
                   check=True, env=_git_env())


def run_agent(task, source, directory, trace_path, config, args, variant):
    llm = config.make_llm()
    sandbox = Sandbox(source, directory, task.get("image") or args.image)
    try:
        trace = Trace(trace_path, instance_id=task["instance_id"], variant=variant)
        enhanced = variant == "enhanced"
        tools = build_tools(sandbox.root, search=enhanced, sandbox=sandbox, rollback=enhanced)
        agent = Agent(llm, tools, max_context_tokens=config.max_context_tokens, max_rounds=args.max_rounds,
                      permission=Permission(allow_all=True), trace=trace, sandbox=sandbox,
                      workspace=Workspace(sandbox.root, sandbox) if enhanced else None)
        agent.chat("Fix the issue in the workspace. Run relevant tests if available.\n\n" + task["problem_statement"])
        patch = sandbox.patch().decode("utf-8", errors="surrogateescape")
    finally:
        sandbox.close()
    events = [json.loads(line) for line in trace_path.read_text(encoding="utf-8").splitlines()]
    inferences = [event for event in events if event["event"] == "inference"]
    complete = all(event["usage_complete"] for event in inferences)
    metrics = {
        "instance_id": task["instance_id"],
        "variant": variant,
        "rounds": sum(event["kind"] == "round" for event in inferences),
        "prompt_tokens": llm.total_prompt_tokens if complete else None,
        "completion_tokens": llm.total_completion_tokens if complete else None,
        "estimated_cost_usd": llm.estimated_cost if complete else None,
    }
    return {"instance_id": task["instance_id"], "model_name_or_path": variant, "model_patch": patch}, metrics


def grade_local(task, patch, source, directory, args):
    if not patch:
        return False
    # 判分容器从原始提交另起工作区，只接收候选补丁和评测测试。
    sandbox = Sandbox(source, directory, task.get("image") or args.image)
    try:
        try:
            sandbox.apply_patch(patch)
            if task.get("test_patch"):
                sandbox.apply_patch(task["test_patch"])
        except subprocess.CalledProcessError:
            (directory / "test.log").write_text("Failed to apply the candidate or evaluation patch.\n", encoding="utf-8")
            return False
        code, output = sandbox.run("bash", {"command": task["test_command"]}, args.test_timeout, snapshot=False)
        (directory / "test.log").write_text(output + "\n", encoding="utf-8")
        return code == 0
    finally:
        sandbox.close()


def grade_swebench(output, dataset, variant, workers, timeout):
    predictions_path = output / f"{variant}.predictions.json"
    subprocess.run(
        [sys.executable, "-m", "swebench.harness.run_evaluation", "--dataset_name", str(dataset),
         "--predictions_path", str(predictions_path), "--run_id", variant, "--max_workers", str(workers),
         "--timeout", str(timeout)],
        check=True, cwd=output,
    )
    modern = output / "logs" / "run_evaluation" / variant / "results.json"
    legacy = output / f"{variant}.{variant}.json"
    report = json.loads((modern if modern.exists() else legacy).read_text(encoding="utf-8"))
    if report.get("error_ids") or report.get("infra_failure_ids"):
        raise RuntimeError(f"SWE-bench infrastructure errors for {variant}; inspect {output}")
    return set(report["resolved_ids"])


def print_summary(rows):
    print("| Variant | Pass@1 | Mean rounds | Mean tokens | Mean estimated USD/task |")
    print("| --- | ---: | ---: | ---: | ---: |")
    for variant in _VARIANTS:
        group = [row for row in rows if row["variant"] == variant]
        passed = sum(row["passed"] for row in group)
        tokens = [row["prompt_tokens"] + row["completion_tokens"] for row in group if row["prompt_tokens"] is not None]
        costs = [row["estimated_cost_usd"] for row in group if row["estimated_cost_usd"] is not None]
        token_text = f"{mean(tokens):,.1f}" if len(tokens) == len(group) else f"N/A ({len(tokens)}/{len(group)} complete)"
        cost_text = f"${mean(costs):.5f}" if len(costs) == len(group) else "N/A"
        print(f"| {variant} | {passed / len(group):.1%} ({passed}/{len(group)}) | "
              f"{mean(row['rounds'] for row in group):.1f} | {token_text} | {cost_text} |")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tasks", type=Path)
    parser.add_argument("--image", required=True, help="Local Linux Docker image for agent execution")
    parser.add_argument("--output", type=Path, required=True, help="New directory for predictions, traces and results")
    parser.add_argument("--repos-dir", type=Path, help="Offline source repos under owner/name")
    parser.add_argument("--grader", choices=("swebench", "local"), help="Defaults to local for embedded fixtures and swebench for other tasks")
    parser.add_argument("--limit", type=int)
    parser.add_argument("--max-rounds", type=int, default=25)
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument("--test-timeout", type=int, default=120)
    args = parser.parse_args()
    if (args.limit is not None and args.limit < 1) or min(args.max_rounds, args.workers, args.test_timeout) < 1:
        parser.error("limits, timeout and workers must be positive")
    tasks = load_tasks(args.tasks)[:args.limit]
    if args.grader is None:
        args.grader = "local" if all("base_files" in task for task in tasks) else "swebench"
    if args.grader == "local" and any(not task.get("test_command") for task in tasks):
        parser.error("local grading requires test_command on every task")
    repos_dir = args.repos_dir.resolve() if args.repos_dir is not None else None
    config = Config.from_env()
    if not config.api_key:
        parser.error("set CORECODER_API_KEY, OPENAI_API_KEY or DEEPSEEK_API_KEY")
    output = args.output.resolve()
    output.mkdir(parents=True)
    dataset = output / "dataset.json"
    if args.grader == "swebench":
        dataset.write_text(json.dumps(tasks, ensure_ascii=False), encoding="utf-8")

    rows = []
    predictions = {variant: [] for variant in _VARIANTS}
    resolved = {variant: set() for variant in _VARIANTS}
    for number, task in enumerate(tasks, 1):
        with TemporaryDirectory(prefix="corecoder-eval-") as temp:
            root = Path(temp)
            source = root / "source"
            checkout(task, source, repos_dir)
            for variant in _VARIANTS:
                trace = output / f"{number:04d}.{variant}.jsonl"
                prediction, metrics = run_agent(task, source, root / variant, trace, config, args, variant)
                predictions[variant].append(prediction)
                rows.append(metrics)
                if args.grader == "local" and prediction["model_patch"]:
                    grading_dir = root / f"{variant}-grade"
                    passed = grade_local(task, prediction["model_patch"], source, grading_dir, args)
                    (output / f"{number:04d}.{variant}.test.log").write_bytes((grading_dir / "test.log").read_bytes())
                    if passed:
                        resolved[variant].add(task["instance_id"])

    for variant, guesses in predictions.items():
        (output / f"{variant}.predictions.json").write_text(json.dumps(guesses), encoding="utf-8")
        if args.grader == "swebench" and any(guess["model_patch"] for guess in guesses):
            resolved[variant] = grade_swebench(output, dataset, variant, args.workers, args.test_timeout)
    for row in rows:
        row["passed"] = row["instance_id"] in resolved[row["variant"]]
    (output / "results.json").write_text(json.dumps(rows, indent=2) + "\n", encoding="utf-8")
    print_summary(rows)


if __name__ == "__main__":
    main()
