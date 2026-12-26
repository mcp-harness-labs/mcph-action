"""Runs mcph on the runner and compiles the redacted payload for POST /v1/analyze.

Writes `state.json`, and `payload.json.gz` when there is something to upload, into a private directory.
"""

from __future__ import annotations

import glob
import gzip
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from common import error, flag, notice, set_output, warning

MIN_VERSION = (1, 2, 2)
REQUIREMENT = "mcph>=1.2.2,<2"
# The project key, GitHub's tokens and the action's inputs are none of the business of the servers under test.
PRIVATE_ENV = re.compile(r"^(ACTIONS_|INPUT_|GITHUB_TOKEN$|MCPH_REDACTION_KEY$)")


class ActionError(Exception):
    def __init__(self, message: str, exit_code: int = 1):
        super().__init__(message)
        self.exit_code = exit_code


def version_of(executable: str) -> tuple[int, ...]:
    result = subprocess.run([executable, "--version"], capture_output=True, text=True)
    found = re.search(r"(\d+)\.(\d+)\.(\d+)", result.stdout)
    return tuple(map(int, found.groups())) if result.returncode == 0 and found else (0,)


def find_mcph(work: Path) -> str:
    """The mcph on PATH if it is recent enough, otherwise one in its own environment.

    Installing into the job's Python could change the dependencies of the server under test.
    """
    existing = shutil.which("mcph")
    if existing and version_of(existing) >= MIN_VERSION:
        return existing
    uv = shutil.which("uv")
    if not uv:
        bootstrap = work / "bootstrap"
        subprocess.run([sys.executable, "-m", "venv", str(bootstrap)], check=True)
        subprocess.run([str(bootstrap / "bin" / "pip"), "install", "--quiet", "uv"], check=True)
        uv = str(bootstrap / "bin" / "uv")
    venv = work / "venv"
    subprocess.run([uv, "venv", "--quiet", "--python", ">=3.12", str(venv)], check=True)
    subprocess.run([uv, "pip", "install", "--quiet", "--python", str(venv / "bin" / "python"), REQUIREMENT], check=True)
    return str(venv / "bin" / "mcph")


def config_path(value: str) -> str:
    """The path as the API takes it: relative to the repository, which names the baseline."""
    workspace = Path(os.environ.get("GITHUB_WORKSPACE") or os.getcwd()).resolve()
    path = Path(value)
    if path.is_absolute():
        try:
            path = path.resolve().relative_to(workspace)
        except ValueError:
            raise ActionError("config must be a file inside the repository") from None
    normal = os.path.normpath(path.as_posix())
    if not re.fullmatch(r"[A-Za-z0-9_@+][A-Za-z0-9_@+./-]{0,199}", normal):
        raise ActionError(
            "config must be a path inside the repository, made of A-Z a-z 0-9 _ @ + . / - and not starting with a dot"
        )
    if not Path(normal).is_file():
        raise ActionError(f"config not found: {normal}")
    return normal


def read_event() -> tuple[dict, str | None]:
    """The event of the request, and why nothing is uploaded, if so."""
    name = os.environ.get("GITHUB_EVENT_NAME", "")
    event = {"name": name, "head_sha": os.environ.get("GITHUB_SHA", "")}
    skip = None
    if name == "pull_request":
        payload = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
        pull_request = payload["pull_request"]
        # GITHUB_SHA is the merge commit here; credits are counted by the commits of the branch.
        event.update(head_sha=pull_request["head"]["sha"], pr_number=pull_request["number"])
        head = (pull_request["head"].get("repo") or {}).get("full_name")
        if head != os.environ.get("GITHUB_REPOSITORY"):
            skip = "skipped_fork"
    elif name != "push":
        skip = "skipped_upload"
        notice(f"Only push and pull_request are reported, not {name}.")
    if not flag("INPUT_UPLOAD"):
        skip = "skipped_upload"
    return event, skip


def trace_files(pattern: str) -> list[str]:
    return sorted({path for path in glob.glob(pattern, recursive=True) if os.path.isfile(path)}) if pattern else []


def describe(diagnostic: dict, tools: dict) -> str:
    """One line for the report.

    A message of trace check quotes arguments and may quote values, so it is never copied: only the tool
    name and the reasons matched here are shown, otherwise just the category.
    """
    message, seq = diagnostic["message"], diagnostic["seq"]
    tool = None if seq is None else tools.get(seq)
    missing = re.search(r"arguments do not match schema: ('[\w.-]+' is a required property)$", message)
    reason = f"{diagnostic['category']} check failed"
    if missing:
        reason = f"arguments do not match schema: {missing[1]}"
    elif message.endswith(": the client had not been offered this tool"):
        reason = "the client had not been offered this tool"
    elif " arguments do not match schema: " in message:
        reason = "arguments do not match schema"
    return f"`{tool}`: {reason}" if tool and re.fullmatch(r"[\w./-]+", tool) else reason


def called_tools(trace: str) -> dict:
    """The tool that each call of a trace names, by the call's sequence number."""
    tools = {}
    try:
        for line in Path(trace).read_text(encoding="utf-8").splitlines():
            frame = json.loads(line) if line.strip() else {}
            if frame.get("method") == "tools/call":
                tools[frame.get("seq")] = ((frame.get("payload") or {}).get("params") or {}).get("name")
    except (OSError, ValueError, AttributeError):
        pass  # A broken trace is what trace check reports; it only lacks tool names here.
    return tools


def parse(text: str) -> dict | None:
    try:
        value = json.loads(text)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


class Mcph:
    def __init__(self, executable: str, config: str, key: str, work: Path):
        self.command = [executable, "-c", config]
        self.key = key
        self.work = work
        self.env = {name: value for name, value in os.environ.items() if not PRIVATE_ENV.match(name)}
        self.names: dict[str, str] = {}
        self.targets: dict[str, str] = {}
        self.lookups = 0

    def run(self, *args: str, env: dict | None = None, **options) -> subprocess.CompletedProcess:
        return subprocess.run([*self.command, *args], env=env or self.env, text=True, **options)

    def redacted(self, *args: str, show_errors: bool = True) -> dict:
        """Runs one command with --json --redact and returns it as a module of the payload."""
        self.lookups += 1
        lookup = self.work / f"lookup-{self.lookups}.json"
        result = self.run(
            *args, "--json", "--redact", "--local-lookup", str(lookup),
            env={**self.env, "MCPH_REDACTION_KEY": self.key}, capture_output=True,
        )
        data = parse(result.stdout)
        if data is None and show_errors:
            print(result.stderr[-4000:], file=sys.stderr, flush=True)
        if lookup.is_file():
            for group, entries in json.loads(lookup.read_text(encoding="utf-8")).items():
                self.names.update(entries)
                if group == "target":
                    self.targets.update(entries)
            lookup.unlink()
        return {"exit_code": result.returncode, "data": data}


def run_eval(mcph: Mcph, report: Path, quiet: bool) -> int:
    args = [*shlex.split(os.environ.get("INPUT_EVAL_SUITES", "")), *shlex.split(os.environ.get("INPUT_EVAL_ARGS", ""))]
    # The output quotes what the agent answered, so it stays out of the log when a report is posted.
    result = mcph.run("eval", "run", *args, "--report", str(report), capture_output=quiet)
    if result.returncode and quiet:
        warning(f"mcph eval run exited {result.returncode}. Run it locally to see why.")
    return result.returncode


def run_locally(mcph: Mcph, files: list[str]) -> int:
    """Without an upload there is no report, so mcph prints its own. Returns Doctor's exit code."""
    strict = ["--strict"] if flag("INPUT_DOCTOR_STRICT") else []
    doctor = mcph.run("doctor", "run", *strict).returncode
    if files:
        mcph.run("trace", "check", *files)
    if flag("INPUT_RUN_EVALS"):
        run_eval(mcph, mcph.work / "eval.json", quiet=False)
    return doctor


def collect(mcph: Mcph, files: list[str]) -> tuple[dict, list[str]]:
    """The modules of the payload, and the trace failures, which stay on the runner."""
    strict = ["--strict"] if flag("INPUT_DOCTOR_STRICT") else []
    doctor = mcph.redacted("doctor", "run", *strict)
    if doctor["data"] is None:
        raise ActionError("mcph doctor run produced no report; see its error above", doctor["exit_code"] or 1)
    modules, failures = {"doctor": doctor}, []

    # One server is inspected by name; several are inspected together, as one gateway.
    servers = doctor["data"]["servers"]
    if servers:
        target = mcph.targets.get(servers[0]["target_id"]) if len(servers) == 1 else "gateway"
        modules["inspect"] = mcph.redacted("server", "inspect", target or "gateway")

    if files:
        result = mcph.run("trace", "check", *files, "--format", "json", capture_output=True)
        report = parse(result.stdout)
        data = None
        if report:
            data = {
                "files_checked": report["files_checked"],
                "files_passed": report["passed"],
                "files_failed": report["failed"],
            }
            for entry in report["results"]:
                tools = called_tools(entry["path"])
                failures += [describe(d, tools) for d in entry["diagnostics"] if not entry["valid"]]
        modules["traces"] = {"exit_code": result.returncode, "data": data}

    suites = shlex.split(os.environ.get("INPUT_EVAL_SUITES", ""))
    run_evals = flag("INPUT_RUN_EVALS")
    if run_evals:
        report = mcph.work / "eval.json"
        exit_code = run_eval(mcph, report, quiet=True)
        modules["eval"] = (
            mcph.redacted("eval", "report", "print", str(report))
            if report.is_file()
            else {"exit_code": exit_code, "data": None}
        )
    # The estimate calls no model. A config without suites has none, which is only worth telling with evals on.
    estimate = mcph.redacted("eval", "estimate", *suites, show_errors=run_evals)
    if (estimate["data"] or {}).get("cells") or (run_evals and estimate["data"] is None):
        modules["eval_estimate"] = estimate
    return modules, failures


def compile_payload(work: Path) -> None:
    config = config_path(os.environ.get("INPUT_CONFIG") or "mcph.yaml")
    event, skip = read_event()
    key = os.environ.get("MCPH_REDACTION_KEY", "")
    if not skip and not re.fullmatch(r"[0-9a-fA-F]{64}", key):
        raise ActionError(
            "MCPH_REDACTION_KEY must be 64 hex characters. Create one with `openssl rand -hex 32`, save it as a "
            "secret and pass it in the step's env (Dependabot needs its own copy of the secret)."
        )
    pattern = os.environ.get("INPUT_TRACE_GLOB", "").strip()
    files = trace_files(pattern)
    if pattern and not files:
        warning(f"trace-glob matches no file: {pattern}")

    mcph = Mcph(find_mcph(work), config, key, work)
    state = {"config_path": config, "skip": skip, "doctor_exit": 0, "names": {}, "failures": []}
    if skip:
        state["doctor_exit"] = run_locally(mcph, files)
    else:
        modules, failures = collect(mcph, files)
        state["doctor_exit"] = modules["doctor"]["exit_code"]
        if flag("INPUT_RESOLVE_NAMES"):
            state.update(names=mcph.names, failures=failures)
        payload = {"schema_version": 1, "config_path": config, "event": event, "modules": modules}
        (work / "payload.json.gz").write_bytes(gzip.compress(json.dumps(payload).encode("utf-8")))
        state["event"] = event
    (work / "state.json").write_text(json.dumps(state), encoding="utf-8")


def main() -> int:
    work = Path(tempfile.mkdtemp(prefix="mcph-action-", dir=os.environ.get("RUNNER_TEMP")))
    set_output("work-dir", work)
    try:
        compile_payload(work)
    except ActionError as exc:
        error(str(exc))
        return exc.exit_code
    except subprocess.CalledProcessError as exc:
        error(f"could not install mcph: {Path(exc.cmd[0]).name} exited {exc.returncode}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
