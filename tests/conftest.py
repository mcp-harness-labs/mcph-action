import gzip
import http.server
import json
import shutil
import threading
from pathlib import Path

import pytest

FIXTURES = Path(__file__).parent / "fixtures"
TOOL = "b" * 64
MARKER = "<!-- mcph-report:mcph.yaml -->"
REPORT = {
    "status": "fail",
    "breaking_changes": 1,
    "comment_marker": MARKER,
    "comment_markdown": f"{MARKER}\nchanged `{TOOL}`<!-- mcph:trace-failures -->",
    "check_run": {"name": "mcph (mcph.yaml)", "conclusion": "failure", "title": "1 Breaking", "summary": ""},
}


class Fake:
    """GitHub's token service and REST API, and the mcph API, on one local port."""

    def __init__(self):
        self.requests = []
        self.comments = []
        self.api = (200, REPORT)
        self.link = (200, {})
        self.users = {}
        self.github_status = 200
        self.url = ""

    def of(self, method, path):
        return [r for r in self.requests if r["method"] == method and r["path"].startswith(path)]


@pytest.fixture
def fake():
    state = Fake()

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def handle_one(self, method):
            raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            if self.headers.get("Content-Encoding") == "gzip":
                raw = gzip.decompress(raw)
            state.requests.append(
                {"method": method, "path": self.path, "headers": dict(self.headers), "body": json.loads(raw) if raw else None}
            )
            if self.path.startswith("/oidc"):
                status, body = 200, {"value": "oidc-jwt"}
            elif self.path == "/v1/analyze":
                status, body = state.api
            elif self.path == "/v1/link":
                status, body = state.link
            elif self.path.startswith("/users/"):
                login = self.path.removeprefix("/users/")
                status, body = (200, {"id": state.users[login]}) if login in state.users else (404, {})
            elif self.path == "/redirect":
                status, body = 307, {}
            else:
                status, body = state.github_status, state.comments if method == "GET" else {}
            self.send_response(status)
            if status == 307:
                self.send_header("Location", "/v1/analyze")
            self.end_headers()
            self.wfile.write(json.dumps(body).encode())

        def do_GET(self):
            self.handle_one("GET")

        def do_POST(self):
            self.handle_one("POST")

        def do_PATCH(self):
            self.handle_one("PATCH")

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    state.url = f"http://127.0.0.1:{server.server_port}"
    yield state
    server.shutdown()
    server.server_close()


@pytest.fixture
def runner(tmp_path, monkeypatch, fake):
    """A workspace and the environment of a pull request job, with the mock mcph on PATH."""
    workspace, bin_dir, temp = tmp_path / "workspace", tmp_path / "bin", tmp_path / "temp"
    for directory in (workspace, bin_dir, temp):
        directory.mkdir()
    shutil.copy(FIXTURES / "mock_mcph.py", bin_dir / "mcph")
    (bin_dir / "mcph").chmod(0o755)
    (workspace / "mcph.yaml").write_text("servers: []\n")
    monkeypatch.chdir(workspace)
    event = tmp_path / "event.json"

    def set_head(repo="acme/orders"):
        event.write_text(json.dumps({"pull_request": {"number": 7, "head": {"sha": "b" * 40, "repo": {"full_name": repo}}}}))

    set_head()
    environment = {
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "RUNNER_TEMP": str(temp),
        "GITHUB_WORKSPACE": str(workspace),
        "GITHUB_OUTPUT": str(tmp_path / "output"),
        "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"),
        "GITHUB_EVENT_NAME": "pull_request",
        "GITHUB_EVENT_PATH": str(event),
        "GITHUB_REPOSITORY": "acme/orders",
        "GITHUB_SHA": "a" * 40,
        "GITHUB_API_URL": fake.url,
        "GITHUB_TOKEN": "github-token",
        "ACTIONS_ID_TOKEN_REQUEST_URL": f"{fake.url}/oidc?v=1",
        "ACTIONS_ID_TOKEN_REQUEST_TOKEN": "request-token",
        "MCPH_REDACTION_KEY": "0" * 64,
        "MOCK_LOG": str(tmp_path / "mcph.log"),
        "INPUT_CONFIG": "mcph.yaml",
        "INPUT_UPLOAD": "true",
        "INPUT_DOCTOR_STRICT": "false",
        "INPUT_TRACE_GLOB": "",
        "INPUT_RUN_EVALS": "false",
        "INPUT_EVAL_SUITES": "",
        "INPUT_EVAL_ARGS": "",
        "INPUT_RESOLVE_NAMES": "false",
        "INPUT_FAIL_ON_BREAKING": "true",
        "INPUT_API_URL": f"{fake.url}/v1/analyze",
    }
    for name, value in environment.items():
        monkeypatch.setenv(name, value)

    class Runner:
        root = tmp_path
        set_pull_request_head = staticmethod(set_head)

        def outputs(self):
            return dict(line.split("=", 1) for line in (tmp_path / "output").read_text().splitlines())

        def commands(self):
            log = tmp_path / "mcph.log"
            return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    return Runner()
