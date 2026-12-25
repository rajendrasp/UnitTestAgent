"""Run the agent on every sample case several times and summarise the results.

    python run_cases.py --provider freeai --runs 3 [--cases pricing,slug]

Writes results.json (every run) and prints a table. With a free provider, the
model that answers can change between runs; the table lists who answered.
"""
import argparse
import json
import statistics
import tempfile
from pathlib import Path

import make_sample
import testgen


def run_all(client, model, cases, runs, **limits):
    results = []
    for case in cases:
        for number in range(1, runs + 1):
            print(f"\n=== {case} run {number}/{runs} ===")
            with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
                repo = make_sample.create(Path(folder) / "repo", case)
                try:
                    report = testgen.generate(client, repo, model=model, **limits)
                except SystemExit as error:  # e.g. provider outage: record it and carry on
                    report = {"status": f"error: {error}", "files": {}}
            report.pop("tool_log", None)
            results.append({"case": case, "run": number, **report})
    return results


def summarise(results):
    rows = []
    for case in dict.fromkeys(r["case"] for r in results):
        mine = [r for r in results if r["case"] == case]
        passed = [r for r in mine if r["status"] == "passed"]
        covered = [c[0] / c[1] for r in passed if (c := r.get("changed_lines_covered")) and c[1]]
        rows.append({
            "case": case, "runs": len(mine), "passed": len(passed),
            "avg_tests": round(statistics.mean(r.get("tests_added", 0) for r in mine), 1),
            "avg_coverage": f"{statistics.mean(covered):.0%}" if covered else "-",
            "avg_steps": round(statistics.mean(r.get("steps", 0) for r in mine), 1),
            "avg_tool_errors": round(statistics.mean(r.get("tool_errors", 0) for r in mine), 1),
            "avg_seconds": round(statistics.mean(r.get("seconds", 0) for r in mine)),
            "avg_model_wait": round(statistics.mean(r.get("model_wait_seconds", 0) for r in mine)),
            "mutation_score": (f"{statistics.mean(scores):.0%}" if (scores := [r["mutation"]["score"] for r in mine if r.get("mutation") and r["mutation"]["score"] is not None]) else "-"),
            "avg_feedback_rounds": round(statistics.mean((r.get("feedback") or {}).get("rounds", 0) for r in mine), 1),
            "cost_usd": round(sum(r.get("estimated_cost_usd", 0) for r in mine), 3),
        })
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--provider", default="claude", choices=["claude", "claude-code", "freeai", "gemini"])
    parser.add_argument("--model")
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--cases", default=",".join(make_sample.CASES))
    parser.add_argument("--effort", default="medium", choices=["low", "medium", "high"])
    parser.add_argument("--max-steps", type=int, default=30)
    parser.add_argument("--max-cost", type=float, default=1.0, help="per run (USD estimate)")
    parser.add_argument("--mutants", type=int, default=20,
                        help="planted mistakes to check per passing run (0 = skip)")
    parser.add_argument("--variant", default="a", choices=["a", "b", "c"])
    parser.add_argument("--feedback-rounds", type=int, default=2)
    parser.add_argument("--out", default="results.json")
    testgen.add_sandbox_options(parser)
    args = parser.parse_args()
    cases = args.cases.split(",")
    unknown = [c for c in cases if c not in make_sample.CASES]
    if unknown:
        raise SystemExit(f"unknown cases: {unknown}")

    box = testgen.build_sandbox(args)
    client, model = testgen.build_client(args.provider, args.model)
    results = run_all(client, model, cases, args.runs, effort=args.effort,
                      max_steps=args.max_steps, max_cost=args.max_cost, mutants=args.mutants,
                      variant=args.variant, feedback_rounds=args.feedback_rounds, sandbox=box)
    summary = summarise(results)
    answered = sorted({m for r in results for m in r.get("answered_by", [])})
    Path(args.out).write_text(json.dumps(
        {"variant": args.variant, "model_requested": model, "answered_by": answered, "summary": summary, "runs": results},
        indent=2), encoding="utf-8")

    print(f"\nModel requested: {model}; answered by: {', '.join(answered) or 'n/a'}\n")
    headers = list(summary[0])
    print("  ".join(h.ljust(15) for h in headers))
    for row in summary:
        print("  ".join(str(row[h]).ljust(15) for h in headers))
    total = sum(r["passed"] for r in summary), sum(r["runs"] for r in summary)
    print(f"\nPassed {total[0]} of {total[1]} runs. Details in {args.out}")


if __name__ == "__main__":
    main()
