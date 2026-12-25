import os
"""Tests for the agent itself. A scripted fake stands in for the model, so no API
calls are made; git and dotnet are real.   python -m unittest -v
"""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS

import claude_code
import freeai
import make_sample
import mutate
import pull_request
import run_cases
import sandbox
import testgen

HERE = Path(__file__).parent
NEW_TEST = """using System;
using Shop;
using Xunit;

public class BulkTotalTests
{
    [Theory]
    [InlineData(99, 99)]
    [InlineData(100, 90)]
    public void AppliesDiscountFromHundred(int quantity, int expected) =>
        Assert.Equal((decimal)expected, Pricing.BulkTotal(1m, quantity));

    [Fact]
    public void RejectsNegative() =>
        Assert.Throws<ArgumentOutOfRangeException>(() => Pricing.BulkTotal(1m, -1));
}
"""


def reply(*calls, text="done"):
    content = [NS(type="tool_use", id=f"t{i}", name=n, input=a) for i, (n, a) in enumerate(calls)]
    usage = NS(input_tokens=100, output_tokens=100,
               cache_read_input_tokens=0, cache_creation_input_tokens=0)
    return NS(content=content or [NS(type="text", text=text)], usage=usage,
              stop_reason="tool_use" if calls else "end_turn")


class FakeClient:
    def __init__(self, *replies):
        self.replies, self.requests = list(replies), []
        self.messages = self.beta = self
        self.beta = NS(messages=self)

    def create(self, **request):
        self.requests.append(request)
        return self.replies.pop(0)


def sample(folder, *flags):
    repo = Path(folder) / "sample"
    subprocess.run([sys.executable, str(HERE / "make_sample.py"), str(repo), *flags],
                   check=True, capture_output=True)
    return repo


WRITE = ("write_test_file", {"path": "Shop.Tests/BulkTotalTests.cs", "content": NEW_TEST})


class EndToEnd(unittest.TestCase):
    def test_passes_covers_new_lines_and_leaves_repo_alone(self):
        with tempfile.TemporaryDirectory() as folder:
            repo = sample(folder)
            client = FakeClient(reply(WRITE, ("run_tests", {})), reply(text="covered"))
            report = testgen.generate(client, repo)
            self.assertEqual(report["status"], "passed", report.get("output"))
            self.assertEqual(report["tests_added"], 3)
            covered, coverable = report["changed_lines_covered"]
            self.assertGreater(coverable, 0)
            self.assertEqual(covered, coverable)
            self.assertFalse((repo / "Shop.Tests/BulkTotalTests.cs").exists())
            testgen.apply(repo, report["files"])
            self.assertTrue((repo / "Shop.Tests/BulkTotalTests.cs").exists())

    def test_planted_bug_is_not_reported_as_passing(self):
        with tempfile.TemporaryDirectory() as folder:
            repo = sample(folder, "--with-bug")
            client = FakeClient(reply(WRITE), reply(text="one fails"))
            report = testgen.generate(client, repo)
            self.assertEqual(report["status"], "tests_failing")

    def test_no_tests_written_is_not_a_pass(self):
        with tempfile.TemporaryDirectory() as folder:
            report = testgen.generate(FakeClient(reply(text="looks fine")), sample(folder))
            self.assertEqual(report["status"], "no_tests_added")


def chat_reply(*calls, text=None, finish="stop"):
    tool_calls = [{"id": f"c{i}", "type": "function", "function": {"name": n, "arguments": a}}
                  for i, (n, a) in enumerate(calls)]
    return {"model": "some/model", "choices": [
        {"message": {"content": text, "tool_calls": tool_calls}, "finish_reason": finish}]}


class FreeAI(unittest.TestCase):
    def test_full_run_through_the_adapter(self):
        replies = [chat_reply(("read_file", "{broken")),
                   chat_reply((WRITE[0], json.dumps(WRITE[1]))),
                   chat_reply(text="covered")]
        sent = []

        def post(url, headers, body):
            sent.append(json.loads(json.dumps(body)))
            return replies.pop(0)

        with tempfile.TemporaryDirectory() as folder:
            client = freeai.FreeAIClient("test-token", post)
            report = testgen.generate(client, sample(folder), model=freeai.DEFAULT_MODEL,
                                      max_cost=0.001)
        self.assertEqual(report["status"], "passed", report.get("output"))
        self.assertEqual(report["estimated_cost_usd"], 0)
        self.assertEqual(report["answered_by"], ["some/model"])
        self.assertTrue(report["tool_log"][0]["error"])  # broken JSON was rejected, not fatal
        self.assertEqual([m["role"] for m in sent[1]["messages"]],
                         ["system", "user", "assistant", "tool"])
        self.assertEqual(sent[1]["messages"][3]["tool_call_id"], "c0")
        self.assertEqual(sent[0]["tools"][0]["type"], "function")

    def test_cut_off_reply_is_not_run(self):
        client = freeai.FreeAIClient("t", lambda *a: chat_reply(("run_tests", "{}"), finish="length"))
        response = client.create(model="m", max_tokens=1, system="s", tools=[], messages=[])
        self.assertEqual(response.stop_reason, "max_tokens")


WEAK_TEST = """using Shop;
using Xunit;

public class WeakTests
{
    [Fact]
    public void SmallOrder() => Assert.Equal(5m, Pricing.BulkTotal(1m, 5));
}
"""


class ClaudeCode(unittest.TestCase):
    """Claude Code runs its own loop, so these tests use a fake program in its place."""

    FAKE = ("import json, os, sys\nfrom pathlib import Path\n"
            "sys.stdin.read()\n"
            "for rel, text in json.loads(os.environ['FAKE_FILES']).items():\n"
            "    path = Path(rel); path.parent.mkdir(parents=True, exist_ok=True)\n"
            "    path.write_text(text, encoding='utf-8')\n"
            "print(json.dumps({'result': str('ANTHROPIC_API_KEY' in os.environ), 'total_cost_usd': 0.1,\n"
            "                  'modelUsage': {'fake-model': {}}}))\n")

    def run_fake(self, files, **kwargs):
        with tempfile.TemporaryDirectory() as folder:
            script = Path(folder) / "fake_claude.py"
            script.write_text(self.FAKE, encoding="utf-8")
            client = claude_code.ClaudeCodeClient(command=[sys.executable, str(script)], fix_rounds=0)
            os.environ["FAKE_FILES"] = json.dumps(files)
            saved = os.environ.get("ANTHROPIC_API_KEY")
            os.environ["ANTHROPIC_API_KEY"] = "not-a-real-key"
            try:
                return testgen.generate(client, sample(folder), **kwargs)
            finally:
                os.environ.pop("FAKE_FILES", None)
                if saved is None:
                    os.environ.pop("ANTHROPIC_API_KEY", None)
                else:
                    os.environ["ANTHROPIC_API_KEY"] = saved

    def test_new_test_file_is_judged_like_any_other_provider(self):
        report = self.run_fake({"Shop.Tests/BulkTotalTests.cs": NEW_TEST}, mutants=20)
        self.assertEqual(report["status"], "passed", report.get("output"))
        self.assertIsNotNone(report["mutation"])
        self.assertEqual(report["answered_by"], ["fake-model"])
        self.assertEqual(report["summary"], "False")  # the API key was not passed on

    def test_edits_to_existing_files_and_outside_files_are_undone(self):
        files = {"Shop.Tests/BulkTotalTests.cs": NEW_TEST, "Shop.Tests/PricingTests.cs": "// emptied",
                 "Shop/Pricing.cs": "// emptied", "Notes.cs": "// outside"}
        report = self.run_fake(files)
        self.assertEqual(report["status"], "passed", report.get("output"))
        self.assertEqual(sorted(report["files"]), ["Shop.Tests/BulkTotalTests.cs"])
        reverted = {e["path"] for e in report["tool_log"] if e["error"]}
        self.assertTrue({"Shop.Tests/PricingTests.cs", "Shop/Pricing.cs", "Notes.cs"} <= reverted)

    def test_skipped_tests_are_refused(self):
        skipped = NEW_TEST.replace("[Fact]", "[Fact(Skip = \"x\")]")
        report = self.run_fake({"Shop.Tests/BulkTotalTests.cs": skipped})
        self.assertEqual(report["status"], "no_tests_added")

    def test_bug_report_file_marks_a_possible_bug(self):
        failing = ("using Shop;\nusing Xunit;\npublic class WrongTests\n{\n    [Fact]\n"
                   "    public void Fails() => Assert.Equal(1m, Pricing.BulkTotal(1m, 100));\n}\n")
        report = self.run_fake({"Shop.Tests/WrongTests.cs": failing,
                                "BUG_REPORT.md": "100 items get no discount"})
        self.assertEqual(report["status"], "possible_bug")
        self.assertEqual(report["bugs"], ["100 items get no discount"])


class Mutation(unittest.TestCase):
    def run_with(self, test_text, path="Shop.Tests/BulkTotalTests.cs"):
        client = FakeClient(reply(("write_test_file", {"path": path, "content": test_text})),
                            reply(text="done"))
        with tempfile.TemporaryDirectory() as folder:
            return testgen.generate(client, sample(folder), mutants=20)["mutation"]

    def test_strong_tests_score_higher_than_weak_tests(self):
        strong = self.run_with(NEW_TEST)
        weak = self.run_with(WEAK_TEST, path="Shop.Tests/WeakTests.cs")
        weak_survivors = [m["operator"] for m in weak["survivors"]]
        strong_survivors = [m["operator"] for m in strong["survivors"]]
        self.assertIn("ge->gt", weak_survivors)
        self.assertNotIn("ge->gt", strong_survivors)
        self.assertGreater(strong["score"], weak["score"])

    def test_known_equivalent_mutants_are_not_candidates(self):
        with tempfile.TemporaryDirectory() as folder:
            repo = make_sample.create(Path(folder) / "slug", "slug")
            changed = {"Slugger/Slugs.cs": set(range(1, 40))}
            kept = {(m["line"], m["operator"]) for m in mutate.candidates(repo, changed)}
            self.assertNotIn((17, "false->true"), kept)
            self.assertNotIn((29, "le->lt"), kept)
            self.assertIn((22, "gt->ge"), kept)

    def test_feedback_and_final_sets_do_not_overlap(self):
        with tempfile.TemporaryDirectory() as folder:
            found = mutate.candidates(sample(folder), {"Shop/Pricing.cs": set(range(1, 30))})
        train, held = mutate.split(found)
        keys = lambda items: {(m["line"], m["operator"], m["start"]) for m in items}
        self.assertTrue(found and train and held)
        self.assertFalse(keys(train) & keys(held))
        self.assertEqual(len(train) + len(held), len(found))

    def test_feedback_loop_improves_the_feedback_score(self):
        weak = ("write_test_file", {"path": "Shop.Tests/WeakTests.cs", "content": WEAK_TEST})
        strong = ("write_test_file", {"path": "Shop.Tests/BulkTotalTests.cs", "content": NEW_TEST})
        client = FakeClient(reply(weak), reply(text="done"), reply(strong), reply(text="done again"))
        with tempfile.TemporaryDirectory() as folder:
            report = testgen.generate(client, sample(folder), mutants=20, variant="c",
                                     feedback_rounds=1)
        self.assertEqual(report["status"], "passed", report.get("output"))
        feedback = report["feedback"]
        self.assertEqual(feedback["rounds"], 1)
        self.assertGreater(feedback["feedback_set_score_last"], feedback["feedback_set_score_first"])
        sent = json.dumps([m["content"] for m in client.requests[-1]["messages"]
                           if isinstance(m["content"], str)])
        self.assertIn("none of your tests failed", sent)
        self.assertIn("quantity >= 100", sent)  # the missed mistake is named
        self.assertIn("just below it", client.requests[0]["system"])  # boundary rule is on

    def test_variant_a_has_no_boundary_rule_and_no_feedback(self):
        client = FakeClient(reply(text="nothing"))
        with tempfile.TemporaryDirectory() as folder:
            report = testgen.generate(client, sample(folder), variant="a")
        self.assertNotIn("just below it", client.requests[0]["system"])
        self.assertIsNone(report["feedback"])

    def test_candidates_skip_comments_and_strings(self):
        with tempfile.TemporaryDirectory() as folder:
            Path(folder, "A.cs").write_text(
                "/// a >= b\nvar x = a >= b; // c + d\nvar s = \"x == y\";\n", encoding="utf-8")
            found = mutate.candidates(folder, {"A.cs": {1, 2, 3}})
        self.assertEqual([(m["line"], m["operator"]) for m in found], [(2, "ge->gt"), (3, "empty string")])

    def test_generic_brackets_are_not_mistaken_for_comparisons(self):
        with tempfile.TemporaryDirectory() as folder:
            Path(folder, "A.cs").write_text("Result<List<int>> a = Get<T>(x < y, x > z);\n", encoding="utf-8")
            found = mutate.candidates(folder, {"A.cs": {1}})
        self.assertEqual(sorted(m["operator"] for m in found), ["gt->ge", "lt->le"])

    def test_each_added_operator_makes_the_expected_edit(self):
        cases = {
            "var a = x / y;": ("divide->times", "var a = x * y;"),
            "var a = x % y;": ("mod->times", "var a = x * y;"),
            "total += x;": ("add-assign->subtract", "total -= x;"),
            "total -= x;": ("subtract-assign->add", "total += x;"),
            "i++;": ("inc->dec", "i--;"),
            "i--;": ("dec->inc", "i++;"),
            "var a = 5;": ("int-1", "var a = 4;"),
            'var a = "-";': ("empty string", 'var a = "";'),
            "if (x) throw new ArgumentException();": ("remove throw", "if (x) ;"),
            "    list.Add(x);": ("remove call", ";"),
            "var a = Math.Min(x, y);": ("swap method", "var a = Math.Max(x, y);"),
            "var a = s.EndsWith(t);": ("swap method", "var a = s.StartsWith(t);"),
        }
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder, "A.cs")
            for code, (operator, expected) in cases.items():
                with self.subTest(code=code):
                    path.write_text(code + "\n", encoding="utf-8")
                    found = [m for m in mutate.candidates(folder, {"A.cs": {1}}) if m["operator"] == operator]
                    self.assertEqual(len(found), 1)
                    mutate.apply(folder, found[0])
                    self.assertEqual(path.read_text(encoding="utf-8").rstrip("\n"), expected)


class Production(unittest.TestCase):
    def run_with(self, *calls, **kwargs):
        client = FakeClient(*[reply(call) for call in calls], reply(text="done"))
        with tempfile.TemporaryDirectory() as folder:
            return testgen.generate(client, sample(folder), **kwargs)

    def test_bug_report_without_a_failing_test_is_only_a_concern(self):
        report = self.run_with(("write_test_file", {"path": "Shop.Tests/BulkTotalTests.cs", "content": NEW_TEST}),
                               ("report_bug", {"description": "No bugs found"}))
        self.assertEqual(report["status"], "passed", report.get("output"))
        self.assertEqual((report["bugs"], report["concerns"]), ([], ["No bugs found"]))

    def test_weak_tests_fail_the_requested_bar(self):
        report = self.run_with(("write_test_file", {"path": "Shop.Tests/WeakTests.cs", "content": WEAK_TEST}),
                               mutants=20, min_score=100)
        self.assertEqual(report["status"], "below_quality_bar", report.get("output"))
        self.assertIn("mutation score", report["shortfalls"][0])

    def test_quality_bar_rules(self):
        check = testgen.quality_shortfalls
        self.assertEqual(check((9, 9), {"score": 1.0}, 90, 90), [])
        self.assertEqual(check(None, None, None, None), [])
        self.assertIn("coverlet", check(None, None, 80, None)[0])
        self.assertEqual(len(check((1, 2), {"score": 0.5}, 80, 80)), 2)

    def test_score_bar_needs_mutants(self):
        with self.assertRaises(SystemExit):
            testgen.generate(FakeClient(), ".", min_score=80)

    def test_missing_sign_in_is_reported_plainly(self):
        def create(**_):
            raise TypeError("Could not resolve authentication method.")
        with self.assertRaises(SystemExit) as caught:
            testgen.call_model(create)
        self.assertIn("ant auth login", str(caught.exception))


class Cases(unittest.TestCase):
    def test_every_case_builds_with_and_without_the_planted_bug(self):
        for case in make_sample.CASES:
            for bug in (False, True):
                with self.subTest(case=case, bug=bug), tempfile.TemporaryDirectory() as folder:
                    repo = make_sample.create(Path(folder) / "r", case, bug)
                    project = testgen.find_test_project(repo)
                    done = subprocess.run(["dotnet", "test", str(project), "--nologo"], cwd=repo,
                                          capture_output=True, text=True)
                    self.assertEqual(done.returncode, 0, done.stdout[-1500:])

    def test_runner_repeats_and_summarises(self):
        client = FakeClient(reply(text="nothing to do"), reply(text="nothing to do"))
        results = run_cases.run_all(client, "m", ["pricing"], 2)
        self.assertEqual([r["status"] for r in results], ["no_tests_added"] * 2)
        row = run_cases.summarise(results)[0]
        self.assertEqual((row["runs"], row["passed"]), (2, 0))


class Gemini(unittest.TestCase):
    def test_request_shape(self):
        sent = {}

        def post(url, headers, body):
            sent.update(url=url, auth=headers["Authorization"], body=body)
            return chat_reply(("read_file", '{"path": "A.cs"}'))

        client = freeai.GeminiClient("g-key", post, min_interval=0)
        history = [{"role": "user", "content": "go"},
                   {"role": "assistant", "content": [NS(type="tool_use", id="x1", name="search", input={})]},
                   {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "x1", "content": "r"}]}]
        response = client.create("gemini-x", 100, "sys", testgen.TOOLS, history,
                                 output_config={"effort": "low"})
        self.assertEqual(sent["body"]["reasoning_effort"], "low")
        self.assertTrue(sent["url"].startswith("https://generativelanguage.googleapis.com/"))
        self.assertEqual(sent["auth"], "Bearer g-key")
        functions = {t["function"]["name"]: t["function"] for t in sent["body"]["tools"]}
        self.assertNotIn("parameters", functions["run_tests"])  # no-argument tool
        self.assertNotIn("additionalProperties", json.dumps(functions["read_file"]))
        self.assertEqual(sent["body"]["messages"][-1]["name"], "search")
        self.assertEqual(response.content[0].input, {"path": "A.cs"})
        # the skip value is used when the history has no signature
        self.assertEqual(sent["body"]["messages"][-2]["tool_calls"][0]["extra_content"],
                         freeai.SKIP_SIGNATURE)

    def test_signature_from_google_is_sent_back(self):
        signed = {"google": {"thought_signature": "abc"}}
        reply = chat_reply(("list_files", "{}"))
        reply["choices"][0]["message"]["tool_calls"][0]["extra_content"] = signed
        client = freeai.GeminiClient("k", lambda *a: reply, min_interval=0)
        block = client.create("m", 1, "s", [], [{"role": "user", "content": "x"}]).content[0]
        history = [{"role": "assistant", "content": [block]}]
        self.assertEqual(freeai.to_chat("s", history, True)[1]["tool_calls"][0]["extra_content"], signed)


class Guards(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        (root / "T").mkdir()
        (root / "T/Old.cs").write_text("old", encoding="utf-8")
        (root / "appsettings.json").write_text("{}", encoding="utf-8")
        self.ws = testgen.Workspace(root, root / "T/T.csproj")

    def refused(self, name, **args):
        self.assertTrue(self.ws.call(name, args)[1], (name, args))

    def test_list_files_ignores_unwanted_arguments(self):
        self.assertFalse(self.ws.call("list_files", {"path": "."})[1])

    def test_refusals(self):
        self.refused("write_test_file", path="Src.cs", content="x")
        self.refused("write_test_file", path="T/../Src.cs", content="x")
        self.refused("write_test_file", path="T/T.csproj", content="x")
        self.refused("write_test_file", path="T/Old.cs", content="x")
        self.refused("write_test_file", path="T/New.cs", content='[Fact(Skip = "later")]')
        self.refused("read_file", path="../secret.cs")
        self.refused("read_file", path="appsettings.json")
        self.refused("shell")

    def test_changed_lines(self):
        diff = "+++ b/A.cs\n@@ -1 +2,3 @@\n@@ -9,2 +12,0 @@\n+++ /dev/null\n@@ -1 +0,0 @@\n"
        self.assertEqual(testgen.changed_lines(diff), {"A.cs": {2, 3, 4}})


class StubSandbox:
    """Records calls and writes a result file where a container would."""
    mount, image = "/work", "stub"

    def __init__(self, restore_code=0):
        self.calls, self.restore_code = [], restore_code

    def restore(self, root, project, timeout):
        self.calls.append("restore")
        return NS(returncode=self.restore_code, stdout="restore output", stderr="")

    def test(self, root, project, results, coverage, timeout):
        self.calls.append("test")
        return NS(returncode=0, stdout="/work/Shop/Pricing.cs(3,1): warning", stderr="")


class Sandbox(unittest.TestCase):
    def setUp(self):
        self.box = sandbox.DockerSandbox("image:1")

    def test_restore_cannot_change_the_git_data(self):
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / ".git").mkdir()
            command = self.box.restore_command("n", folder, "T/T.csproj")
        self.assertTrue(any(a.endswith("target=/work/.git,readonly") for a in command))

    def test_tests_run_without_network_and_cannot_write_to_the_clone(self):
        command = self.box.test_command("n", "C:/clone", "T/T.csproj", "C:/results", True)
        self.assertEqual(command[command.index("--network") + 1], "none")
        self.assertIn("type=bind,source=C:/clone,target=/src,readonly", command)
        self.assertIn("type=volume,source=testgen-nuget,target=/nuget,readonly", command)
        writable = [a for a in command if a.startswith("type=") and not a.endswith(",readonly")]
        self.assertEqual(writable, ["type=bind,source=C:/results,target=/results"])

    def test_paths_are_passed_as_arguments_not_shell_text(self):
        command = self.box.test_command("n", "C:/clone", "a b;x/T.csproj", "C:/r", False)
        self.assertIn("/work/a b;x/T.csproj", command)
        self.assertNotIn("b;x", command[command.index("-c") + 1])

    def test_host_secrets_are_not_passed_into_the_container(self):
        os.environ["FAKE_API_KEY"] = "not-a-real-key"
        try:
            command = self.box.test_command("n", "r", "p", "o", False)
        finally:
            del os.environ["FAKE_API_KEY"]
        self.assertNotIn("not-a-real-key", " ".join(command))

    def test_missing_docker_is_explained(self):
        with self.assertRaisesRegex(SystemExit, "needs Docker"):
            sandbox.DockerSandbox(docker="no-such-docker-program").check()

    def test_restores_once_and_shows_repo_paths(self):
        with tempfile.TemporaryDirectory() as folder:
            root, box = Path(folder), StubSandbox()
            workspace = testgen.Workspace(root, root / "T/T.csproj", sandbox=box)
            workspace.test()
            _, _, output = workspace.test()
            self.assertEqual(box.calls, ["restore", "test", "test"])
            self.assertTrue(output.startswith("Shop/Pricing.cs"))

    def test_failed_restore_stops_before_any_test_runs(self):
        with tempfile.TemporaryDirectory() as folder:
            root, box = Path(folder), StubSandbox(restore_code=1)
            counts, _, output = testgen.Workspace(root, root / "T/T.csproj", sandbox=box).test()
            self.assertFalse(counts["ok"])
            self.assertEqual(box.calls, ["restore"])
            self.assertIn("restore output", output)


class FakeGh:
    def __init__(self, comments=()):
        self.commands, self.sent = [], None
        self.comments = comments

    def __call__(self, command, cwd=None, stdin=None):
        self.commands.append(command)
        if command[:3] == ["gh", "pr", "view"]:
            return json.dumps({"url": "https://github.com/o/r/pull/7", "number": 7,
                               "baseRefName": "main", "baseRefOid": "b" * 40, "headRefOid": "a" * 40})
        if command[:2] == ["git", "fetch"]:
            return ""
        if command[:3] == ["gh", "api", "user"]:
            return "me\n"
        if "--paginate" in command:
            return "\n".join(json.dumps(c) for c in self.comments)
        self.sent = json.loads(stdin)["body"]
        return json.dumps({"html_url": "https://example.test/comment"})


RESULT = {"status": "passed", "model": "m", "tests_added": 3, "changed_lines_covered": [5, 5],
          "mutation": {"valid": 4, "killed_by_new_tests": 3}, "bugs": [], "concerns": [],
          "shortfalls": [], "files": {"T/A.cs": "class A {}"}}


class PullRequest(unittest.TestCase):
    def test_fetches_both_sides_from_the_pull_requests_own_repository(self):
        gh = FakeGh()
        pull = pull_request.fetch(".", 7, run=gh)
        self.assertEqual((pull["base"], pull["head"]), ("b" * 40, "a" * 40))
        self.assertEqual(gh.commands[1][-3:],
                         ["https://github.com/o/r.git", "main", "refs/pull/7/head"])

    def test_comment_shows_results_and_files(self):
        body = pull_request.comment_body(RESULT, "a" * 40)
        self.assertTrue(body.startswith(pull_request.MARKER))
        for part in ("Changed lines run: 5 of 5", "caught: 3 of 4", "class A {}", "aaaaaaaa"):
            self.assertIn(part, body)

    def test_comment_names_the_model_that_answered(self):
        body = pull_request.comment_body({**RESULT, "model": "default", "answered_by": ["real-model"]},
                                         "a" * 40)
        self.assertIn("model `real-model`", body)

    def test_model_text_cannot_notify_people_or_break_the_code_block(self):
        report = {**RESULT, "status": "possible_bug", "bugs": ["ask @someone"],
                  "files": {"T/A.cs": "// ```\n// @other"}}
        body = pull_request.comment_body(report, "a" * 40)
        self.assertNotIn("@someone", body)
        self.assertIn("````csharp\n// ```\n// @other\n````", body)

    def test_long_files_are_left_out_of_the_comment(self):
        report = {**RESULT, "files": {"T/Big.cs": "x" * 70_000}}
        body = pull_request.comment_body(report, "a" * 40)
        self.assertLessEqual(len(body), pull_request.MAX_COMMENT)
        self.assertIn("too long to show", body)

    def test_first_run_adds_a_comment_and_the_next_edits_it(self):
        pull = {"repository": "o/r", "number": 7}
        gh = FakeGh([{"id": 1, "login": "other", "body": pull_request.MARKER}])
        pull_request.post(pull, "body", run=gh)
        self.assertEqual(gh.commands[-1][2:5], ["--method", "POST", "repos/o/r/issues/7/comments"])
        gh = FakeGh([{"id": 2, "login": "me", "body": pull_request.MARKER + " old"}])
        pull_request.post(pull, "body", run=gh)
        self.assertEqual(gh.commands[-1][2:5], ["--method", "PATCH", "repos/o/r/issues/comments/2"])

    def test_nothing_is_posted_without_the_comment_flag_or_without_results(self):
        real = pull_request.post
        pull_request.post = lambda *a: self.fail("posted")
        try:
            testgen.publish({"head": "a" * 40}, RESULT, send=False)
            testgen.publish({"head": "a" * 40}, {"status": "step_limit"}, send=True)
        finally:
            pull_request.post = real


class NoMoreThanNeeded(unittest.TestCase):
    def coverage(self, root, hits):
        rows = "".join(f'<line number="{n}" hits="{h}"/>' for n, h in hits.items())
        return [testgen.ET.ElementTree(testgen.ET.fromstring(
            f'<coverage><sources><source>{root}</source></sources>'
            f'<class filename="A.cs"><lines>{rows}</lines></class></coverage>'))]

    def test_a_change_is_not_runnable_only_when_its_file_was_measured(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            reports = self.coverage(root, {10: 1})
            self.assertTrue(testgen.nothing_runnable(reports, root, {"A.cs": {3}}))
            self.assertFalse(testgen.nothing_runnable(reports, root, {"A.cs": {10}}))
            self.assertFalse(testgen.nothing_runnable(reports, root, {"B.cs": {3}}))

    def test_boundary_rule_is_left_out_when_nothing_can_run(self):
        self.assertIn("just below", testgen.system_for("b"))
        self.assertNotIn("just below", testgen.system_for("b", runnable=False))

    def test_saying_no_tests_are_needed_is_not_believed_for_uncovered_lines(self):
        with tempfile.TemporaryDirectory() as folder:
            client = FakeClient(reply(text="NO NEW TESTS NEEDED"))
            report = testgen.generate(client, sample(folder))
        self.assertEqual(report["status"], "no_tests_added")

    def test_no_tests_needed_is_accepted_when_old_tests_run_the_change(self):
        with tempfile.TemporaryDirectory() as folder:
            repo = sample(folder)
            path = repo / "Shop/Pricing.cs"
            # change only the line the existing test already runs
            old = path.read_text(encoding="utf-8")
            line = "unitPrice * quantity;"
            self.assertIn(line, old)
            path.write_text(old.replace(line, "quantity * unitPrice;", 1), encoding="utf-8")
            testgen.git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qam", "swap")
            client = FakeClient(reply(text="Covered already.\nNO NEW TESTS NEEDED"))
            report = testgen.generate(client, repo)
        self.assertEqual(report["status"], "no_tests_needed", report.get("output"))


def docker_ready():
    try:
        done = subprocess.run(["docker", "version", "--format", "{{.Server.Os}}"],
                              capture_output=True, text=True, timeout=60)
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return False
    return done.returncode == 0 and done.stdout.strip() == "linux"


@unittest.skipUnless(docker_ready(), "needs Docker with Linux containers")
class RealContainer(unittest.TestCase):
    def test_full_run_inside_a_container_that_cannot_reach_the_network_or_the_clone(self):
        probe = """using System.IO;
using System.Net.Sockets;
using Xunit;

public class ProbeTests
{
    [Fact]
    public void HasNoNetwork() =>
        Assert.ThrowsAny<SocketException>(() => new TcpClient().Connect("1.1.1.1", 443));

    [Fact]
    public void CannotWriteToTheClone() =>
        Assert.ThrowsAny<System.Exception>(() => File.WriteAllText("/src/planted.txt", "x"));
}
"""
        box = sandbox.DockerSandbox()
        box.check()
        write_probe = ("write_test_file", {"path": "Shop.Tests/ProbeTests.cs", "content": probe})
        with tempfile.TemporaryDirectory() as folder:
            client = FakeClient(reply(WRITE, write_probe), reply(text="covered"))
            report = testgen.generate(client, sample(folder), sandbox=box, mutants=4)
        self.assertEqual(report["status"], "passed", report.get("output"))
        self.assertEqual(report["tests_added"], 5)
        covered, coverable = report["changed_lines_covered"]
        self.assertGreater(coverable, 0)
        self.assertEqual(covered, coverable)
        self.assertGreater(report["mutation"]["killed_by_new_tests"], 0)


if __name__ == "__main__":
    unittest.main()
