"""Use your signed-in Claude Code as the test writer. It runs its own loop; this program stays the judge.

Claude Code runs non-interactively (`claude -p`) in the throwaway clone with file tools only, in
restricted mode, so it cannot run commands, reach outside the clone or load the repo's settings.
After each run the program keeps only new .cs files in the test project, reverts everything else,
runs the tests itself and, if they fail, asks again with the output.
"""
import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path

BUG_FILE = "BUG_REPORT.md"
SKIP_DIRS = {".git", "bin", "obj", "node_modules", "packages", "TestResults"}
# With these set, `claude -p` would bill an API account instead of using the sign-in.
API_VARIABLES = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDECODE")


class ClaudeCodeClient:
    runs_own_loop = True
    free = True  # no per-token bill on a subscription sign-in; it uses the plan's usage limits

    def __init__(self, command=None, timeout=900, fix_rounds=2):
        self.command = command or [shutil.which("claude") or "claude"]
        self.timeout = timeout
        self.fix_rounds = fix_rounds
        self.answered_by = []

    def run(self, root, prompt, model, effort, max_cost):
        """One headless run in `root`. Returns (text, estimated cost, seconds)."""
        command = self.command + [
            "-p", "--output-format", "json", "--restricted", "--safe-mode", "--strict-mcp-config",
            "--no-session-persistence", "--permission-mode", "acceptEdits",
            "--tools=Read,Glob,Grep,Write,Edit", "--max-budget-usd", f"{max(max_cost, 0.01):.2f}"]
        if model and model != "default":
            command += ["--model", model]
        if effort:
            command += ["--effort", effort]
        env = {k: v for k, v in os.environ.items() if k not in API_VARIABLES}
        started = time.time()
        try:
            done = subprocess.run(command, cwd=root, input=prompt, capture_output=True, text=True,
                                  encoding="utf-8", errors="replace", timeout=self.timeout, env=env)
        except FileNotFoundError:
            raise SystemExit("Claude Code (claude) is not installed or not on PATH")
        except subprocess.TimeoutExpired:
            return "(timed out)", 0.0, time.time() - started
        try:
            result = json.loads(done.stdout)
        except ValueError:
            raise SystemExit(f"claude failed (exit {done.returncode}): "
                             f"{(done.stderr or done.stdout).strip()[-800:]}")
        if result.get("is_error"):
            raise SystemExit(f"claude reported an error: {result.get('result') or result.get('subtype')}")
        for name in result.get("modelUsage") or {}:
            if name not in self.answered_by:
                self.answered_by.append(name)
        return (str(result.get("result", ""))[-1500:], result.get("total_cost_usd") or 0.0,
                time.time() - started)


def _git(root, *args):
    return subprocess.run(["git", *args], cwd=root, capture_output=True, text=True,
                          encoding="utf-8", errors="replace").stdout


def sync(workspace):
    """Keep only new .cs files in the test project; undo every other change.

    A bug report is read into workspace.bugs. Returns a list of (what happened, path) notes.
    """
    root, notes = workspace.root, []
    report = root / BUG_FILE
    if report.exists():
        if not workspace.locked_bugs:
            workspace.bugs.append(report.read_text(encoding="utf-8", errors="replace").strip())
            notes.append(("bug reported", BUG_FILE))
        report.unlink()
    seen = set()
    raw = _git(root, "status", "--porcelain=v1", "-z", "--untracked-files=all")
    for entry in [e for e in raw.split("\0") if e]:
        code, rel = entry[:2], entry[3:]
        if SKIP_DIRS & set(Path(rel).parts):
            continue
        path = (root / rel).resolve()
        inside = path.is_relative_to(workspace.test_dir) and path.suffix == ".cs"
        if code == "??" and inside:
            content = path.read_text(encoding="utf-8", errors="replace")
            if re.search(r"\bSkip\s*=|\[Ignore\b", content):
                path.unlink()
                notes.append(("removed (skipped tests are not allowed)", rel))
                continue
            workspace.written[rel] = content
            seen.add(rel)
            notes.append(("kept", rel))
        elif code == "??":
            path.unlink(missing_ok=True)
            notes.append(("removed (outside the test project)", rel))
        else:
            _git(root, "checkout", "--", rel)
            notes.append(("reverted (existing file)", rel))
    for rel in [r for r in workspace.written if r not in seen]:
        workspace.written.pop(rel)  # the model deleted its own file
    return notes


def loop(client, workspace, messages, system, model, effort, max_steps, max_cost, log):
    """Same contract as testgen.agent_loop: returns (stop, summary, cost, steps, waits)."""
    task = messages[0]["content"]
    request = messages[-1]["content"] if len(messages) > 1 else ""
    prompt = system + "\n\n" + task
    prompt += ("\n\nYou can only read and write files; you cannot run tests (the program does). "
               "Put new test code ONLY in new .cs files inside the test project folder; "
               "never edit existing files. You have no report_bug tool: if the code under test "
               f"is wrong, write what is wrong to {BUG_FILE} in the current folder instead.")
    if request:
        prompt += "\n\n" + request
    cost, waits, steps, summary, extra = 0.0, 0.0, 0, "", ""
    for _ in range(1 + client.fix_rounds):
        summary, spent, seconds = client.run(workspace.root, prompt + extra, model, effort,
                                             max_cost - cost)
        cost, waits, steps = cost + spent, waits + seconds, steps + 1
        for what, rel in sync(workspace):
            failed = what not in ("kept", "bug reported")
            log.append({"step": steps, "tool": "claude_code_file", "error": failed,
                        "path": rel, "message": what if failed else None})
            print(f"  [{steps}] {what}: {rel}")
        counts, _, output = workspace.test(coverage=False, restore=True)
        if counts["ok"] or workspace.bugs or not workspace.written:
            break
        if steps >= max_steps:
            return "step_limit", "", cost, steps, waits
        if cost >= max_cost:
            return "cost_limit", "", cost, steps, waits
        extra = ("\n\nYour test files are already written. When the program ran the tests, they did "
                 "not all pass. If your test is wrong, fix it. If the code under test is wrong, "
                 f"keep the test and write {BUG_FILE}. Output:\n" + output[-4000:])
    messages.append({"role": "assistant", "content": summary})
    return "finished", summary, cost, steps, waits
