# Unit test agent (C#)

An LLM agent that writes unit tests for the code in your latest commits, **checks its own work with the
program rather than the model's word**, and offers to add the tests to your repo.

A run passes only if the existing tests passed before and the whole test project passes afterwards with more
tests than before. The program also **measures** how good the new tests are: which changed lines they run,
and, with `--mutants`, whether they fail when small mistakes are planted in that code (mutation testing).
These two numbers decide pass or fail only if you set a minimum with `--min-coverage` or `--min-score`.

## How it works

```mermaid
flowchart LR
    A[git diff] --> B[Throwaway clone]
    B --> C[Existing tests must pass]
    C --> D[Model loop with tools:<br>read, search, write test, run]
    D --> E[Program decides pass or fail:<br>tests pass, more tests than before]
    E --> F[Measured:<br>changed-line coverage,<br>planted mistakes with --mutants]
    F --> G[Human approves]
```

| File | What it does |
|---|---|
| `testgen.py` | The agent loop, its tools and guards, verification |
| `mutate.py` | Plants mistakes on changed lines and scores the new tests |
| `sandbox.py` | Runs the tests in a Docker container |
| `pull_request.py` | Reads a GitHub pull request and comments on it |
| `claude_code.py`, `freeai.py` | Other model providers (Claude Code, OpenAI-style APIs) |
| `make_sample.py`, `run_cases.py` | Five small cases and the batch experiment |
| `test_testgen.py` | Tests for the agent itself, with a scripted fake model |

Guards: the model can only create new `.cs` files in the test project, cannot edit existing tests or
skip tests, cannot read outside the repo, and works with step and cost limits.

## Results

Five small C# cases, 3 runs each per variant, one free model (`nemotron-3.5-lightning-free` via FreeAI,
30-step limit). "Caught" counts planted mistakes the new tests failed on, using a held-out set the agent
never sees. These numbers were measured with the first 16 kinds of planted mistake. There are now 27
(removed error checks and calls, swapped methods like `Min`/`Max` and more), so a new run will not match exactly.

- **a:** plain instructions
- **b:** adds a rule to test just below, on and just above every limit
- **c:** b, plus the agent is shown mistakes its tests missed and may add tests

| Case | a: plain | b: boundary rule | c: rule + feedback |
|---|---|---|---|
| pricing | 3/3 passed, caught 7/9 | 3/3 passed, caught 9/9 | 3/3 passed, caught 9/9 |
| slug | 2/3 passed, caught 6/6 | 3/3 passed, caught 9/9 | 3/3 passed, caught 9/9 |
| stock | 3/3 passed, caught 3/6 | 3/3 passed, caught 6/6 | 3/3 passed, caught 5/6 |
| calendar | 2/3 passed, caught 4/4 | 2/3 passed, caught 4/4 | 2/3 passed, caught 4/4 |
| config | 2/3 passed, caught 8/10 | 3/3 passed, caught 13/15 | 2/3 passed, caught 10/10 |
| **All** | **12/15 passed, caught 28/35 (80%)** | **14/15 passed, caught 41/43 (95%)** | **13/15 passed, caught 37/38 (97%)** |

- **A short prompt rule helped:** catch rate 80% to 95%, passes 12 to 14 of 15. All variants reached 100%
  changed-line coverage, so coverage alone could not tell them apart.
- **Feedback made no clear difference:** 97% against 95% is one mistake apart, which is noise.
- **My first feedback prompt backfired** (8 of 15 passed): the model read the planted mistakes as real bugs.
  Saying the code is correct, and refusing bug reports in feedback rounds, fixed it (13 of 15).
- **My own scorer had a flaw:** two planted mistakes in `slug` changed nothing, so no test could catch
  them. I found this because they survived every scored run. They are now listed in `.mutation-ignore`
  and the results above are rescored without them.
- **Still failing:** the model sometimes loops on its own failing tests until the step limit.

Small cases, one model and few runs: differences of a few points are noise. Mutation testing itself is not
new (Stryker.NET, PIT); this uses a simple textual version as the judge.

## Real commits from public libraries

One run each with `--provider claude-code --variant b` (`claude-opus-5-5`). For each commit the agent got
the library change without the author's new tests.

| Library and commit | New tests | Changed lines run | Outcome |
|---|---|---|---|
| [Slugify](https://github.com/ctolkien/Slugify) `18aeb62` | 23 | 9 of 9 | Real crash at `MaximumLength = 0`, fixed in later code |
| [GuardClauses](https://github.com/ardalis/GuardClauses) `f1411c4` | 23 | 7 of 7 | Real bug: two arguments ignored, fixed in later code |
| [FluentResults](https://github.com/altmann/FluentResults) `8303a14` | 18 | 6 of 6 | No bug reported; caught 1 of 1 planted mistake |
| FluentResults `d722677` | 48 | 14 of 14 | No bug reported; caught 1 of 1 planted mistake |

Read these with care: four hand-picked commits and one run each. Public libraries may be in the model's
training data. The commits without a report were not checked for missed bugs. Planted mistakes are scored
only on passing runs, and these two commits had very few. Two other candidates were dropped before the
agent ran, because their tests or build failed on the test machine.

## Set up

Needs Python 3.12, git and the .NET 9 SDK (or Docker, with `--sandbox docker`).

    python -m venv .venv
    .venv\Scripts\python -m pip install -r requirements.txt

## Run

    .venv\Scripts\python make_sample.py sample-repo
    .venv\Scripts\python testgen.py --repo sample-repo --provider freeai

Add `--mutants 20` to that command to run mutation testing as well; it is off by default.

For your own repo, `--base` is the commit before the new code and `--head` the commit with it. Only
committed code is tested. Use `--test-project` if the repo has more than one test project.

The default provider is the Claude API (`ant auth login` or `ANTHROPIC_API_KEY`). That path is covered by
the fake-model tests but has not been run against the live API.

## Run the tests in a container

With Docker installed and running (Linux containers):

    .venv\Scripts\python testgen.py --repo sample-repo --provider freeai --sandbox docker

The tests are built and run in `mcr.microsoft.com/dotnet/sdk:9.0` with no network. The clone is
mounted read-only and copied inside the container, so the tests can write nowhere on your PC except
the folder that receives the result files. NuGet packages are restored once, with network, before the
model has written anything, and are kept in the `testgen-nuget` Docker volume.

- Projects must build on Linux: .NET Framework and Windows-only targets will not.
- Use `--sandbox-image` if your tests target another .NET runtime.
- A container limits what a test can reach; it is not a guarantee against every escape.

## Pull requests

In a local clone of a GitHub repository, with the GitHub CLI signed in (`gh auth login`):

    .venv\Scripts\python testgen.py --repo PATH --pr 12 --provider claude-code

This tests the pull request's changes and prints the comment it would post. Add `--comment` to post it.
The comment shows the result, changed-line coverage, any reported bug and the test files. A later run
edits the same comment. Nothing is pushed to the branch, and no comment is posted if the run did not
finish with a usable result.

Pull requests can hold anyone's code, so `--pr` uses the Docker sandbox unless you pass `--sandbox none`.

## Free option: FreeAI

Create your own token at freeai.com, then in PowerShell:

    $env:FREEAI_API_KEY = [Net.NetworkCredential]::new("", (Read-Host "FreeAI token" -AsSecureString)).Password
    .venv\Scripts\python testgen.py --repo sample-repo --provider freeai

Use it only for sample or public code. A third-party provider receives the code
(some may train on it) and writes tests that run on your machine. The default
model, `auto/coding:free`, can change between runs; `answered_by` in the report
shows what replied. Pick a fixed one with `--model`.

## Run all sample cases several times

    .venv\Scripts\python run_cases.py --provider freeai --runs 3

Five cases (`pricing`, `slug`, `stock`, `calendar`, `config`), each repeated.
Prints pass rate, coverage, steps, tool errors and time per case, and writes
`results.json`. Use `--cases slug,stock` to pick some.
`make_sample.py --case NAME [--with-bug]` builds a single case.

## Gemini option

Create a key in Google AI Studio, then:

    $env:GEMINI_API_KEY = [Net.NetworkCredential]::new("", (Read-Host "Gemini key" -AsSecureString)).Password
    .venv\Scripts\python testgen.py --repo sample-repo --provider gemini

Waits 6 seconds between calls to stay under free-tier limits. On the free tier
Google may use your prompts to improve its products, so use sample or public
code only. Default model is the alias `gemini-flash-latest`; pass `--model` for a
specific one.

## Claude Code option

Uses the Claude Code you are already signed in to, so no API key is needed:

    .venv\Scripts\python testgen.py --repo sample-repo --provider claude-code

Claude Code runs its own loop, so here it only writes the tests; this program is still the judge.
It runs in restricted mode with file tools only (no commands). After each run the program keeps new
`.cs` files in the test project, reverts everything else, runs the tests itself, and asks again with
the output if they fail (`fix_rounds`, default 2). A suspected bug is reported through a
`BUG_REPORT.md` file. Runs count against your plan's usage limits, and `estimated_cost_usd` is
Claude Code's own estimate, not a bill. Batch runs use much more of those limits.

## Run the experiment

    .venv\Scripts\python run_cases.py --provider freeai --runs 3 --variant a --out a.json

Repeat with `--variant b` and `--variant c`. `--mutants N` (default 20) sets how many planted mistakes are
used; variant c is shown half of them and the score always comes from the other half.

## How a run is judged

The program decides, not the model: existing tests must pass first, then the
whole test project must pass with more tests than before. Skipped tests are
refused.

The model may also answer that no new tests are needed. The run then ends as `no_tests_needed` (exit
code 0) only if the program's own coverage shows the existing tests already run every changed line, or
that no changed line can be executed. Otherwise it is `no_tests_added`. Coverage shows that a line
runs, not that its result is checked, so this can accept weak existing tests.

A model's bug report counts (`possible_bug`) only if a test really fails. A report with no failing test
is listed under `concerns` and does not change the result.

Two measurements are always reported. To enforce them, pass `--min-coverage 90` or `--min-score 80`
(with `--mutants`); a run under the bar ends as `below_quality_bar` and exits with code 1:

- `changed_lines_covered`: how many of the new lines ran.
- `mutation`: the planted mistakes caught and missed. It is off unless you pass `--mutants N`
  (`run_cases.py` uses 20 by default) and runs only after a run has passed.

## Limits and risks

- Without `--sandbox docker`, tests written by a model run on your machine with your
  permissions. Use that only on code you trust.
- Your diff and the files the agent reads are sent to the model provider. Get
  approval before using it on work code.
- Needs a test project that works with `dotnet test`. Coverage needs the
  `coverlet.collector` package in it.

## Use in a script or pipeline

Exit code 0 means `passed`, `no_tests_needed` or `nothing_to_test`; anything else exits 1. The full result is in the
`--report` JSON file. Without a terminal, no files are added to your repo.

## Test the agent itself

    .venv\Scripts\python -m unittest -v

A scripted fake replaces the model, so this costs nothing. GitHub Actions runs these tests on every push.
The real-container test is skipped where Docker is not available; a Linux job in GitHub Actions runs it.
