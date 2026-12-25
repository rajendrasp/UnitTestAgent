"""Read a GitHub pull request and report the result on it, using your `gh` sign-in.

Only one comment is kept per pull request: a later run edits it instead of adding another.
The test files go into the comment; nothing is pushed to the branch.
"""
import json
import re
import subprocess

MARKER = "<!-- unit-test-agent -->"
REPORTABLE = {"passed", "possible_bug", "below_quality_bar"}  # other results would only be noise
MAX_COMMENT = 60_000  # GitHub refuses comments over 65536 characters


def run(command, cwd=None, stdin=None):
    try:
        done = subprocess.run(command, cwd=cwd, input=stdin, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=600)
    except FileNotFoundError:
        raise SystemExit(f"{command[0]} is not installed or not on PATH")
    if done.returncode:
        raise SystemExit(f"{' '.join(command[:3])} failed: {done.stderr.strip()[-500:]}")
    return done.stdout


def fetch(repo, number, run=run):
    """Download the pull request's commits into the local clone without touching its branches."""
    view = json.loads(run(["gh", "pr", "view", str(number), "--json",
                           "url,number,baseRefName,baseRefOid,headRefOid"], cwd=repo))
    found = re.fullmatch(r"(https://[^/]+)/([^/]+/[^/]+)/pull/\d+", view["url"])
    if not found:
        raise SystemExit(f"Unexpected pull request address: {view['url']}")
    host, name = found.groups()
    run(["git", "fetch", "--quiet", "--no-tags", f"{host}/{name}.git",
         view["baseRefName"], f"refs/pull/{view['number']}/head"], cwd=repo)
    return {"repository": name, "number": view["number"], "url": view["url"],
            "base": view["baseRefOid"], "head": view["headRefOid"]}


def _plain(text):
    """Model-written prose: keep it from notifying people or closing the marker."""
    return str(text).replace("@", "@\u200b").replace("<!--", "&lt;!--")


def _fenced(text, language=""):
    longest = max((len(t) for t in re.findall(r"`{3,}", text)), default=2)
    fence = "`" * (longest + 1)
    return f"{fence}{language}\n{text.rstrip()}\n{fence}"


def comment_body(report, head):
    status = {"passed": "The new tests pass",
              "possible_bug": "Possible bug: a new test fails",
              "below_quality_bar": "The new tests are below the quality bar"}[report["status"]]
    model = ", ".join(report.get("answered_by") or [str(report.get("model"))])
    lines = [MARKER, f"### Unit test agent: {status}", "",
             f"Commit `{head[:8]}`, model `{_plain(model)}`. "
             "A model wrote these tests; read them before using them.", ""]
    lines.append(f"- New tests: {report.get('tests_added', 0)}")
    covered = report.get("changed_lines_covered")
    if covered and covered[1]:
        lines.append(f"- Changed lines run: {covered[0]} of {covered[1]}")
    mutation = report.get("mutation")
    if mutation and mutation.get("valid"):
        lines.append(f"- Planted mistakes caught: {mutation['killed_by_new_tests']} of {mutation['valid']}")
    for heading, items in (("Reported bugs", report.get("bugs")),
                           ("Concerns (no failing test)", report.get("concerns")),
                           ("Missed the bar", report.get("shortfalls"))):
        if items:
            lines += ["", f"**{heading}**", ""] + [f"- {_plain(i)}" for i in items]
    body = "\n".join(lines) + "\n"
    for name, text in report.get("files", {}).items():
        block = (f"\n<details><summary>{_plain(name)}</summary>\n\n"
                 f"{_fenced(text, 'csharp')}\n\n</details>\n")
        if len(body) + len(block) > MAX_COMMENT:
            block = f"\n`{_plain(name)}` is too long to show here.\n"
        body += block
    return body[:MAX_COMMENT]


def post(pull, body, run=run):
    """Create the comment, or edit the one an earlier run of yours left. Returns its address."""
    comments = f"repos/{pull['repository']}/issues/{pull['number']}/comments"
    me = run(["gh", "api", "user", "--jq", ".login"]).strip()
    rows = run(["gh", "api", comments, "--paginate", "--jq",
                ".[] | {id, login: .user.login, body} | @json"])
    mine = [c["id"] for c in map(json.loads, rows.splitlines())
            if c["login"] == me and c["body"].startswith(MARKER)]
    target = (["--method", "PATCH", f"repos/{pull['repository']}/issues/comments/{mine[-1]}"]
              if mine else ["--method", "POST", comments])
    sent = run(["gh", "api", *target, "--input", "-"], stdin=json.dumps({"body": body}))
    return json.loads(sent)["html_url"]
