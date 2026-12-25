"""Build and run the tests inside a Docker container instead of on this PC.

Two kinds of container:
- restore: has network, downloads NuGet packages. Runs once, before the model has written anything.
- test: no network. The clone is mounted read-only and copied inside the container, so tests
  can write nowhere on this PC except the folder that receives the result files.

This limits what model-written tests can reach. It is not a guarantee against a container
escape, and tests can still write misleading result files about themselves.
"""
import os
import subprocess
import uuid

DEFAULT_IMAGE = "mcr.microsoft.com/dotnet/sdk:9.0"
WORK = "/work"
PACKAGES = "testgen-nuget"  # Docker volume that keeps downloaded packages between runs


class DockerSandbox:
    mount = WORK  # where the code is inside the container, as seen in coverage reports

    def __init__(self, image=DEFAULT_IMAGE, docker="docker"):
        self.image = image
        self.docker = docker

    def check(self):
        """Stop with a readable message unless Linux containers can run; pull the image if needed."""
        try:
            done = subprocess.run([self.docker, "version", "--format", "{{.Server.Os}}"],
                                  capture_output=True, text=True, timeout=60)
        except (FileNotFoundError, subprocess.TimeoutExpired):
            raise SystemExit("--sandbox docker needs Docker: install it and start it, then run again")
        if done.returncode:
            raise SystemExit(f"Docker is not running: {done.stderr.strip()[-300:]}")
        if done.stdout.strip() != "linux":
            raise SystemExit("Switch Docker to Linux containers")
        found = subprocess.run([self.docker, "image", "inspect", self.image], capture_output=True)
        if found.returncode and subprocess.run([self.docker, "pull", self.image]).returncode:
            raise SystemExit(f"Could not download the image {self.image}")

    def _command(self, name, options, script, args):
        return [self.docker, "run", "--rm", "--init", "--name", name,
                "--cap-drop", "ALL", "--cap-add", "DAC_OVERRIDE",
                "--security-opt", "no-new-privileges",
                "--memory", "4g", "--pids-limit", "2048",
                "-e", "NUGET_PACKAGES=/nuget", "-e", "DOTNET_CLI_TELEMETRY_OPTOUT=1",
                "-e", "DOTNET_NOLOGO=1", *options, self.image,
                "sh", "-c", script, "sh", *args]  # args are passed as $@, never parsed by the shell

    def restore_command(self, name, root, project):
        options = ["--mount", f"type=bind,source={root},target={WORK}",
                   "--mount", f"type=volume,source={PACKAGES},target=/nuget"]
        if os.path.isdir(os.path.join(root, ".git")):  # git on this PC reads this later
            options += ["--mount", f"type=bind,source={os.path.join(root, '.git')},"
                                   f"target={WORK}/.git,readonly"]
        return self._command(name, options, 'exec dotnet restore "$@"', [f"{WORK}/{project}"])

    def test_command(self, name, root, project, results, coverage):
        options = ["--network", "none",
                   "--mount", f"type=bind,source={root},target=/src,readonly",
                   "--mount", f"type=volume,source={PACKAGES},target=/nuget,readonly",
                   "--mount", f"type=bind,source={results},target=/results"]
        args = [f"{WORK}/{project}", "--nologo", "--no-restore",
                "--logger", "trx", "--results-directory", "/results"]
        if coverage:
            args += ["--collect", "XPlat Code Coverage"]
        script = f'mkdir -p {WORK} && cp -r /src/. {WORK} && exec dotnet test "$@"'
        return self._command(name, options, script, args)

    def _run(self, build, timeout):
        name = f"testgen-{uuid.uuid4().hex[:12]}"
        try:
            return subprocess.run(build(name), capture_output=True, text=True, encoding="utf-8",
                                  errors="replace", timeout=timeout, env=os.environ.copy())
        except subprocess.TimeoutExpired:
            # Killing the docker command leaves the container running, so remove it by name.
            subprocess.run([self.docker, "rm", "-f", name], capture_output=True)
            raise

    def restore(self, root, project, timeout):
        return self._run(lambda name: self.restore_command(name, root, project), timeout)

    def test(self, root, project, results, coverage, timeout):
        return self._run(lambda name: self.test_command(name, root, project, results, coverage), timeout)
