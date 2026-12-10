"""G002 — ai-canvas-sdk register CLI 테스트.

검증: req.txt 파싱, 변경-폴더 git diff 탐지(+edge), git-diff 오류 loud 실패,
폴더명==NodeSchema.name 검증, 토큰 획득, 등록 요청 shape, 폴링(종결/실패/타임아웃),
401 재인증, 다중노드 부분실패 exit code, 필수값 누락 exit code.

HTTP 는 urllib.request.urlopen 을 가짜로 교체해 검증한다(실 backend 불필요).
git diff 는 임시 실제 git 레포로 검증한다(git 필요; 없으면 skip).
"""

from __future__ import annotations

import argparse
import io
import json
import shutil
import subprocess
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from ai_canvas_sdk.cli import main, register as reg
from ai_canvas_sdk.cli.utils import git_changes


# --------------------------------------------------------------------------- #
# Fake HTTP
# --------------------------------------------------------------------------- #
class _FakeResp:
    def __init__(self, status: int, body: dict):
        self.status = status
        self._raw = json.dumps(body).encode("utf-8")

    def read(self) -> bytes:
        return self._raw

    def getcode(self) -> int:
        return self.status

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class FakeHttp:
    """urllib.request.urlopen 대체. URL suffix 별 응답 큐/단건을 라우팅하고 요청을 기록한다."""

    def __init__(self):
        self.routes: dict[str, list] = {}
        self.requests: list = []
        self.timeouts: list[float] = []

    def add(self, path_suffix: str, status: int, body: dict | bytes, *, times: int = 1):
        self.routes.setdefault(path_suffix, [])
        for _ in range(times):
            self.routes[path_suffix].append((status, body))

    def __call__(self, req, *, timeout):
        self.requests.append(req)
        self.timeouts.append(timeout)
        url = req.full_url if hasattr(req, "full_url") else str(req)
        for suffix, queue in self.routes.items():
            if url.endswith(suffix) or suffix in url:
                if not queue:
                    raise AssertionError(f"no more fake responses for {suffix}")
                status, body = queue.pop(0)
                if status == 401 or status >= 400:
                    raw = body if isinstance(body, bytes) else json.dumps(body).encode()
                    err = urllib.error.HTTPError(url, status, "err", {}, io.BytesIO(raw))
                    raise err
                return _FakeResp(status, body)
        raise AssertionError(f"unexpected URL: {url}")


@pytest.fixture
def fake_http(monkeypatch):
    f = FakeHttp()
    monkeypatch.setattr("urllib.request.urlopen", f)
    return f


# --------------------------------------------------------------------------- #
# Node fixture helper (uses real custom_node; no pandas)
# --------------------------------------------------------------------------- #
def _write_node(folder: Path, schema_name: str) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "main.py").write_text(
        "from ai_canvas_sdk.custom_node import CustomNode, NodeSchema, NodeData\n"
        "class MyNode(CustomNode):\n"
        "    def get_schema(self):\n"
        f"        return NodeSchema(name={schema_name!r}, data=NodeData(input_ports=[], output_ports=[], params=[]))\n"
        "    def run(self, inputs, parameters, ctx):\n"
        "        return {}\n",
        encoding="utf-8",
    )


# --------------------------------------------------------------------------- #
# parse_requirements
# --------------------------------------------------------------------------- #
def test_parse_req_txt_present(tmp_path):
    req = tmp_path / "req.txt"
    req.write_text(
        "# comment line\n\nnetworkx==3.2\npandas>=2.0  # inline comment\n   \nrequests\n",
        encoding="utf-8",
    )
    assert reg.parse_requirements(req) == ["networkx==3.2", "pandas>=2.0", "requests"]


def test_parse_req_txt_absent(tmp_path):
    assert reg.parse_requirements(tmp_path / "missing.txt") == []


# --------------------------------------------------------------------------- #
# git changed-folder detection
# --------------------------------------------------------------------------- #
def _git(repo: Path, *args: str, input_text: str | None = None) -> str:
    out = subprocess.run(
        ["git", "-C", str(repo), "-c", "user.email=t@t", "-c", "user.name=t", "-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false", *args],
        capture_output=True,
        text=True,
        input=input_text,
    )
    if out.returncode != 0:
        raise AssertionError(f"git {args} failed: {out.stderr}")
    return out.stdout.strip()


def _snapshot(repo: Path) -> str:
    """작업 파일의 트리 객체를 만든다. Git index와 HEAD는 갱신하지 않는다."""
    def write_tree(folder: Path) -> str:
        entries = []
        for path in folder.iterdir():
            if path.name == ".git":
                continue
            if path.is_dir():
                entries.append(f"040000 tree {write_tree(path)}\t{path.name}\0")
            else:
                blob = _git(repo, "hash-object", "-w", "--", str(path))
                entries.append(f"100644 blob {blob}\t{path.name}\0")
        return _git(repo, "mktree", "-z", input_text="".join(entries))

    return write_tree(repo)


@pytest.mark.skipif(shutil.which("git") is None, reason="git not available")
def test_changed_folder_detection(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _write_node(repo / "node_a", "node_a")
    _write_node(repo / "node_b", "node_b")
    (repo / "rootfile.txt").write_text("x", encoding="utf-8")
    base = _snapshot(repo)

    # change node_a, delete node_b, add a root-level file (out-of-folder)
    (repo / "node_a" / "main.py").write_text(
        (repo / "node_a" / "main.py").read_text(encoding="utf-8") + "\n# touched\n", encoding="utf-8"
    )
    shutil.rmtree(repo / "node_b")
    (repo / "rootfile2.txt").write_text("y", encoding="utf-8")
    head = _snapshot(repo)

    paths = git_changes.changed_paths(str(repo), base, head)
    dirs = git_changes.top_level_dirs(paths)
    assert "node_a" in dirs and "node_b" in dirs  # both appear in the diff
    # only node_a remains a real node folder; node_b deleted; rootfiles ignored
    assert git_changes.all_node_folders(str(repo)) == ["node_a"]

    args = argparse.Namespace(changed=True, base=base, head=head, repo_root=str(repo), target=None)
    resolved = reg._resolve_folders(args)
    assert [p.name for p in resolved] == ["node_a"]
    assert git_changes.changed_files_by_folder(str(repo), base, head) == {
        "node_a": ["node_a/main.py"],
        "node_b": ["node_b/main.py"],
    }


def test_is_unresolved_base():
    assert git_changes.is_unresolved_base(None)
    assert git_changes.is_unresolved_base("")
    assert git_changes.is_unresolved_base("0" * 40)
    assert not git_changes.is_unresolved_base("abc123")


def test_first_push_zero_base_registers_all(tmp_path):
    repo = tmp_path
    _write_node(repo / "node_a", "node_a")
    _write_node(repo / "node_b", "node_b")
    args = argparse.Namespace(changed=True, base="0" * 40, head="HEAD", repo_root=str(repo), target=None)
    resolved = sorted(p.name for p in reg._resolve_folders(args))
    assert resolved == ["node_a", "node_b"]


def test_git_diff_error_fails_loud(tmp_path):
    # 해석할 수 없는 기준 커밋은 GitDiffError 를 발생시킨다.
    with pytest.raises(git_changes.GitDiffError):
        git_changes.changed_files_by_folder(str(tmp_path), "deadbeef", "HEAD")
    # _resolve_folders surfaces it as a loud RegisterError (caller returns non-zero, never silent)
    args = argparse.Namespace(changed=True, base="deadbeef", head="HEAD", repo_root=str(tmp_path), target=None)
    with pytest.raises(reg.RegisterError):
        reg._resolve_folders(args)


# --------------------------------------------------------------------------- #
# folder == NodeSchema.name validation
# --------------------------------------------------------------------------- #
def test_folder_name_matches_schema_name_ok(tmp_path, monkeypatch):
    folder = tmp_path / "good_node"
    _write_node(folder, "good_node")
    monkeypatch.setattr(reg, "register_node", lambda *a, **k: ("task-1", None))
    monkeypatch.setattr(reg, "poll_task", lambda *a, **k: "completed")
    # should not raise
    reg.register_one_folder(folder, base_url="http://x", get_token=lambda: "t", reauth=lambda: "t", interval=0, timeout=1)


def test_folder_name_mismatch_fails(tmp_path, monkeypatch):
    folder = tmp_path / "wrong_folder"
    _write_node(folder, "actual_node_name")
    called = {"n": 0}
    monkeypatch.setattr(reg, "register_node", lambda *a, **k: called.__setitem__("n", called["n"] + 1) or "t")
    with pytest.raises(reg.RegisterError, match="일치하지 않"):
        reg.register_one_folder(folder, base_url="http://x", get_token=lambda: "t", reauth=lambda: "t", interval=0, timeout=1)
    assert called["n"] == 0  # mismatch detected before any register call


# --------------------------------------------------------------------------- #
# HTTP: token / register / poll / reauth
# --------------------------------------------------------------------------- #
def test_cli_login(fake_http):
    fake_http.add(reg.TOKEN_PATH, 200, {"access_token": "tok-123", "token_type": "bearer", "expires_in": 900})
    assert reg.acquire_token("http://api", "cid", "sec") == "tok-123"


def test_cli_login_bad_credentials(fake_http):
    fake_http.add(reg.TOKEN_PATH, 401, {"detail": "Invalid client credentials"})
    with pytest.raises(reg.RegisterError):
        reg.acquire_token("http://api", "cid", "bad")


def test_register_request_shape(fake_http):
    fake_http.add(reg.REGISTER_PATH, 200, {"taskId": "abc", "status": "pending"})
    registration = reg.register_node("http://api", "tok", "print('x')", ["pandas==2.0"])
    assert registration == ("abc", None)
    sent = fake_http.requests[-1]
    assert sent.method == "POST"
    assert sent.full_url.endswith(reg.REGISTER_PATH)
    assert sent.headers["Authorization"] == "Bearer tok"
    payload = json.loads(sent.data.decode())
    assert payload == {"source_code": "print('x')", "dependencies": ["pandas==2.0"]}


def test_register_immediate_failed_is_rejected(fake_http):
    # backend M-A refusal returns 200 + status=failed
    fake_http.add(reg.REGISTER_PATH, 200, {"taskId": "abc", "status": "failed", "errorMessage": "admin-managed"})
    with pytest.raises(reg.RegisterError, match="거부"):
        reg.register_node("http://api", "tok", "src", [])


def test_poll_loop_terminal_completed(fake_http):
    suffix = reg.TASK_PATH.format(task_id="abc")
    fake_http.add(suffix, 200, {"status": "pending"})
    fake_http.add(suffix, 200, {"status": "installing"})
    fake_http.add(suffix, 200, {"status": "completed"})
    assert reg.poll_task("http://api", "tok", "abc", interval=0, timeout=5, reauth=lambda: "tok") == "completed"


def test_poll_loop_failed(fake_http):
    suffix = reg.TASK_PATH.format(task_id="abc")
    fake_http.add(suffix, 200, {"status": "failed", "errorMessage": "boom"})
    with pytest.raises(reg.RegisterError, match="실패"):
        reg.poll_task("http://api", "tok", "abc", interval=0, timeout=5, reauth=lambda: "tok")


def test_poll_loop_timeout(fake_http):
    suffix = reg.TASK_PATH.format(task_id="abc")
    fake_http.add(suffix, 200, {"status": "pending"}, times=5)
    with pytest.raises(reg.RegisterError, match="타임아웃"):
        reg.poll_task("http://api", "tok", "abc", interval=0, timeout=0, reauth=lambda: "tok")


def test_reauth_on_401(fake_http):
    suffix = reg.TASK_PATH.format(task_id="abc")
    fake_http.add(suffix, 401, {"detail": "expired"})
    fake_http.add(suffix, 200, {"status": "completed"})
    calls = {"n": 0}

    def reauth():
        calls["n"] += 1
        return "fresh-token"

    assert reg.poll_task("http://api", "tok", "abc", interval=0, timeout=5, reauth=reauth) == "completed"
    assert calls["n"] == 1


# --------------------------------------------------------------------------- #
# run_register orchestration: exit codes + multi-node aggregation
# --------------------------------------------------------------------------- #
def _base_args(**over):
    defaults = dict(
        target=None,
        changed=False,
        base=None,
        head=None,
        repo_root=None,
        base_url="http://api",
        client_id="cid",
        client_secret="sec",
        poll_interval=0.0,
        poll_timeout=5.0,
    )
    defaults.update(over)
    return argparse.Namespace(**defaults)


def test_exit_code_missing_credentials():
    args = _base_args(base_url=None)
    assert reg.run_register(args) == 2


def test_exit_code_all_success(tmp_path, monkeypatch):
    _write_node(tmp_path / "node_a", "node_a")
    monkeypatch.setattr(reg, "register_one_folder", lambda *a, **k: None)
    args = _base_args(target=str(tmp_path / "node_a"))
    assert reg.run_register(args) == 0


def test_multinode_partial_failure_exit_code(tmp_path, monkeypatch):
    _write_node(tmp_path / "node_a", "node_a")
    _write_node(tmp_path / "node_b", "node_b")
    attempted: list[str] = []

    def fake_register_one(folder, **kwargs):
        attempted.append(folder.name)
        if folder.name == "node_b":
            raise reg.RegisterError("node_b failed")

    monkeypatch.setattr(reg, "register_one_folder", fake_register_one)
    # --changed with zero base -> all folders (node_a, node_b)
    args = _base_args(changed=True, base="0" * 40, repo_root=str(tmp_path))
    rc = reg.run_register(args)
    assert rc == 1  # one folder failed
    assert sorted(attempted) == ["node_a", "node_b"]  # all attempted, not fail-fast

# --------------------------------------------------------------------------- #
# G002 fix coverage: AST name extraction (no exec), reauth cap, network errors,
# requirements option lines
# --------------------------------------------------------------------------- #
def test_extract_node_name_static_literal(tmp_path):
    folder = tmp_path / "lit_node"
    _write_node(folder, "lit_node")
    assert reg.extract_node_name(folder / "main.py") == "lit_node"


def test_extract_node_name_dynamic_returns_none(tmp_path):
    folder = tmp_path / "dyn_node"
    folder.mkdir()
    (folder / "main.py").write_text(
        "from ai_canvas_sdk.custom_node import CustomNode, NodeSchema, NodeData\n"
        "NAME = 'x' + '_node'\n"
        "class MyNode(CustomNode):\n"
        "    def get_schema(self):\n"
        "        return NodeSchema(name=NAME, data=NodeData(input_ports=[], output_ports=[], params=[]))\n"
        "    def run(self, inputs, parameters, ctx):\n"
        "        return {}\n",
        encoding="utf-8",
    )
    assert reg.extract_node_name(folder / "main.py") is None


def test_dynamic_name_skips_validation_and_proceeds(tmp_path, monkeypatch):
    folder = tmp_path / "dyn_node"
    folder.mkdir()
    (folder / "main.py").write_text(
        "from ai_canvas_sdk.custom_node import CustomNode, NodeSchema, NodeData\n"
        "class MyNode(CustomNode):\n"
        "    def get_schema(self):\n"
        "        return NodeSchema(name=type(self).__name__, data=NodeData(input_ports=[], output_ports=[], params=[]))\n"
        "    def run(self, inputs, parameters, ctx):\n"
        "        return {}\n",
        encoding="utf-8",
    )
    called = {"register": 0}
    monkeypatch.setattr(reg, "register_node", lambda *a, **k: called.__setitem__("register", 1) or ("t", None))
    monkeypatch.setattr(reg, "poll_task", lambda *a, **k: "completed")
    # name 정적 확정 불가 → 검증 생략하고 등록 진행 (거짓 실패 없음)
    reg.register_one_folder(folder, base_url="http://x", get_token=lambda: "t", reauth=lambda: "t", interval=0, timeout=1)
    assert called["register"] == 1


def test_does_not_exec_node_with_missing_deps(tmp_path):
    """노드가 미설치 third-party 모듈을 import 해도 AST 추출은 동작한다(거짓 실패 방지)."""
    folder = tmp_path / "heavy_node"
    folder.mkdir()
    (folder / "main.py").write_text(
        "import definitely_not_installed_pkg_xyz  # noqa\n"
        "from ai_canvas_sdk.custom_node import CustomNode, NodeSchema, NodeData\n"
        "class MyNode(CustomNode):\n"
        "    def get_schema(self):\n"
        "        return NodeSchema(name='heavy_node', data=NodeData(input_ports=[], output_ports=[], params=[]))\n"
        "    def run(self, inputs, parameters, ctx):\n"
        "        return {}\n",
        encoding="utf-8",
    )
    # exec 했다면 ModuleNotFoundError 가 났을 것. AST 라서 이름을 정상 추출한다.
    assert reg.extract_node_name(folder / "main.py") == "heavy_node"


def test_parse_req_txt_skips_pip_option_lines(tmp_path):
    req = tmp_path / "req.txt"
    req.write_text("-r base.txt\n-e .\n--hash=sha256:abc\nnumpy==2.0\n", encoding="utf-8")
    assert reg.parse_requirements(req) == ["numpy==2.0"]


def test_poll_reauth_cap_exhausted(fake_http):
    suffix = reg.TASK_PATH.format(task_id="abc")
    fake_http.add(suffix, 401, {"detail": "expired"}, times=reg._MAX_REAUTH + 2)
    with pytest.raises(reg.RegisterError, match="인증"):
        reg.poll_task("http://api", "tok", "abc", interval=0, timeout=5, reauth=lambda: "fresh")


def test_network_error_becomes_register_error(monkeypatch):
    import urllib.error

    def boom(*a, **k):
        raise urllib.error.URLError("connection refused")

    monkeypatch.setattr("urllib.request.urlopen", boom)
    with pytest.raises(reg.RegisterError, match="네트워크"):
        reg.acquire_token("http://api", "cid", "sec")


def test_extract_node_name_positional(tmp_path):
    folder = tmp_path / "pos_node"
    folder.mkdir()
    (folder / "main.py").write_text(
        "from ai_canvas_sdk.custom_node import CustomNode, NodeSchema, NodeData\n"
        "class MyNode(CustomNode):\n"
        "    def get_schema(self):\n"
        "        return NodeSchema('pos_node', NodeData(input_ports=[], output_ports=[], params=[]))\n"
        "    def run(self, inputs, parameters, ctx):\n"
        "        return {}\n",
        encoding="utf-8",
    )
    assert reg.extract_node_name(folder / "main.py") == "pos_node"

# --------------------------------------------------------------------------- #
# Gemini review fixes: base_url scheme validation, typed HTTP errors,
# register-time 401 reauth retry, non-JSON 200 guard.
# --------------------------------------------------------------------------- #
def test_exit_code_invalid_base_url_scheme():
    # http(s):// 스킴이 없으면 urlopen ValueError traceback 대신 명확한 에러로 조기 종료(exit 2).
    assert reg.run_register(_base_args(base_url="api.example.com")) == 2


def test_register_node_http_error_carries_status(fake_http):
    fake_http.add(reg.REGISTER_PATH, 422, {"detail": "bad"})
    with pytest.raises(reg.RegisterHTTPError) as ei:
        reg.register_node("http://api", "tok", "src", [])
    assert ei.value.status == 422
    assert isinstance(ei.value, reg.RegisterError)


def test_register_one_folder_reauths_on_register_401(tmp_path, monkeypatch):
    # 앞선 노드의 긴 폴링 동안 토큰 만료 → register_node 가 401 → reauth 후 1회 재시도해 성공.
    folder = tmp_path / "node_a"
    _write_node(folder, "node_a")
    calls = {"register": 0, "reauth": 0}

    def fake_register_node(base_url, token, source_code, dependencies):
        calls["register"] += 1
        if calls["register"] == 1:
            raise reg.RegisterHTTPError("등록 요청 실패 (HTTP 401)", 401, {"detail": "expired"})
        return "task-1", None

    def reauth():
        calls["reauth"] += 1
        return "fresh"

    monkeypatch.setattr(reg, "register_node", fake_register_node)
    monkeypatch.setattr(reg, "poll_task", lambda *a, **k: "completed")
    reg.register_one_folder(
        folder, base_url="http://api", get_token=lambda: "stale", reauth=reauth, interval=0, timeout=1
    )
    assert calls["register"] == 2
    assert calls["reauth"] == 1


def test_register_one_folder_non_401_http_error_propagates(tmp_path, monkeypatch):
    folder = tmp_path / "node_a"
    _write_node(folder, "node_a")

    def fake_register_node(*a, **k):
        raise reg.RegisterHTTPError("등록 요청 실패 (HTTP 500)", 500, {})

    monkeypatch.setattr(reg, "register_node", fake_register_node)
    monkeypatch.setattr(reg, "poll_task", lambda *a, **k: "completed")
    with pytest.raises(reg.RegisterHTTPError):
        reg.register_one_folder(
            folder, base_url="http://api", get_token=lambda: "t", reauth=lambda: "t", interval=0, timeout=1
        )


def test_send_non_json_200_preserved_as_detail(monkeypatch):
    class _RawResp:
        status = 200

        def read(self):
            return b"<html>oops</html>"

        def getcode(self):
            return 200

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: _RawResp())
    status, body = reg._send(urllib.request.Request("http://api"))
    assert status == 200
    assert body == {"detail": "<html>oops</html>"}


# --------------------------------------------------------------------------- #
# UI publishing
# --------------------------------------------------------------------------- #
_UI_BYTES = b"// UTF-8: \xeb\x85\xb8\xeb\x93\x9c\r\n"


def _queue_node_registration(fake_http, **response):
    fake_http.add(reg.REGISTER_PATH, 200, {"taskId": "abc", "status": "pending", **response})
    fake_http.add(reg.TASK_PATH.format(task_id="abc"), 200, {"status": "completed"})


def _queue_ui_upload(fake_http, name, result="updated"):
    fake_http.add(
        f"/admin/custom-node-ci/ui/{name}",
        200,
        {"id": "ui-id", "fileName": "ui.js", "version": "1.0.3", "result": result},
    )


def _request_methods(fake_http):
    return [request.method for request in fake_http.requests]


def test_current_directory_target_uses_resolved_folder_name(tmp_path, monkeypatch, fake_http, capsys):
    folder = tmp_path / "node_a"
    _write_node(folder, folder.name)
    (folder / "ui.js").write_bytes(_UI_BYTES)
    monkeypatch.chdir(folder)
    fake_http.add(reg.TOKEN_PATH, 200, {"access_token": "tok"})
    _queue_node_registration(fake_http)
    _queue_ui_upload(fake_http, folder.name)

    assert reg.run_register(_base_args(target=".")) == 0
    assert _request_methods(fake_http) == ["POST", "POST", "GET", "PUT"]
    assert "[OK] node_a: node=completed ui=updated (v1.0.3)" in capsys.readouterr().out


def test_single_target_without_repo_root_publishes_ui_from_outside_repo(tmp_path, monkeypatch, fake_http, capsys):
    folder = tmp_path / "repo" / "node_a"
    _write_node(folder, folder.name)
    (folder / "ui.js").write_bytes(_UI_BYTES)
    cwd = tmp_path / "outside"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    fake_http.add(reg.TOKEN_PATH, 200, {"access_token": "tok"})
    _queue_node_registration(fake_http)
    _queue_ui_upload(fake_http, folder.name)

    assert main([
        "register", str(folder), "--base-url", "http://api", "--client-id", "cid",
        "--client-secret", "sec", "--poll-interval", "0",
    ]) == 0
    assert _request_methods(fake_http) == ["POST", "POST", "GET", "PUT"]
    assert fake_http.requests[-1].data == _UI_BYTES
    assert "[OK] node_a: node=completed ui=updated (v1.0.3)" in capsys.readouterr().out


@pytest.mark.parametrize("location", ["inside", "outside", "missing", "directory"])
def test_rejects_non_regular_ui_file(tmp_path, fake_http, capsys, location):
    repo = tmp_path / "repo"
    folder = repo / "node_a"
    _write_node(folder, folder.name)
    ui = folder / "ui.js"
    if location == "directory":
        ui.mkdir()
    else:
        destination = (repo if location == "inside" else tmp_path) / "placeholder.js"
        if location != "missing":
            destination.write_bytes(_UI_BYTES)
        ui.symlink_to(destination)
    fake_http.add(reg.TOKEN_PATH, 200, {"access_token": "tok"})
    _queue_node_registration(fake_http)
    _queue_ui_upload(fake_http, folder.name)

    assert reg.run_register(_base_args(target=str(folder), repo_root=str(repo))) == 1
    assert fake_http.requests == []
    assert "[FAIL] node_a: node=skipped ui=failed: ui.js 는 심볼릭 링크가 아닌 일반 파일이어야 합니다." in capsys.readouterr().err


@pytest.mark.parametrize("changed", [False, True], ids=["single", "first-push"])
def test_rejects_linked_node_folder(tmp_path, fake_http, capsys, changed):
    repo = tmp_path / "repo"
    folder = repo / "node_a"
    destination = repo / "nested" / folder.name
    _write_node(destination, folder.name)
    (destination / "ui.js").write_bytes(_UI_BYTES)
    folder.symlink_to(destination, target_is_directory=True)
    fake_http.add(reg.TOKEN_PATH, 200, {"access_token": "tok"})
    _queue_node_registration(fake_http)
    _queue_ui_upload(fake_http, folder.name)

    args = _base_args(target=str(folder), repo_root=str(repo), changed=changed, base="0" * 40)
    assert reg.run_register(args) == 1
    assert fake_http.requests == []
    assert "[FAIL] node_a: node=skipped ui=failed: 노드 폴더는 심볼릭 링크일 수 없습니다." in capsys.readouterr().err


def test_rejects_ui_from_single_target_outside_repo_root(tmp_path, fake_http, capsys):
    repo = tmp_path / "repo"
    repo.mkdir()
    folder = tmp_path / "repo-other" / "node_a"
    _write_node(folder, folder.name)
    (folder / "ui.js").write_bytes(_UI_BYTES)
    fake_http.add(reg.TOKEN_PATH, 200, {"access_token": "tok"})
    _queue_node_registration(fake_http)
    _queue_ui_upload(fake_http, folder.name)

    assert reg.run_register(_base_args(target=str(folder), repo_root=str(repo))) == 1
    assert fake_http.requests == []
    assert "[FAIL] node_a: node=skipped ui=failed: ui.js 는 --repo-root 안에 있어야 합니다." in capsys.readouterr().err


@pytest.mark.skipif(shutil.which("git") is None, reason="git not available")
@pytest.mark.parametrize(
    ("change", "methods", "message"),
    [
        ("ui-only", ["POST", "PUT"], "[OK] node_a: node=skipped ui=updated (v1.0.3)"),
        ("ui-deleted", [], "ui.js 삭제됨 — 서버 UI 는 유지된다"),
        ("node-and-ui", ["POST", "POST", "GET", "PUT"], "[OK] node_a: node=completed ui=updated (v1.0.3)"),
        ("node-only-with-ui", ["POST", "POST", "GET", "PUT"], "[OK] node_a: node=completed ui=updated (v1.0.3)"),
        ("node-only-without-ui", ["POST", "POST", "GET"], "[OK] node_a: node=completed ui=none"),
        ("folder-deleted", [], "main.py 없음"),
    ],
    ids=["ui-only", "ui-deleted", "node-and-ui", "node-only-with-ui", "node-only-without-ui", "folder-deleted"],
)
def test_changed_ui_publishing(tmp_path, fake_http, capsys, change, methods, message):
    _git(tmp_path, "init", "-q")
    folder = tmp_path / "node_a"
    _write_node(folder, folder.name)
    ui = folder / "ui.js"
    if change != "node-only-without-ui":
        ui.write_bytes(b"// Old UI")
    base = _snapshot(tmp_path)

    if change in ("ui-only", "node-and-ui"):
        ui.write_bytes(_UI_BYTES)
    if change == "ui-deleted":
        ui.unlink()
    if change.startswith("node-"):
        (folder / "req.txt").write_text("pandas==2.0\n", encoding="utf-8")
    if change == "folder-deleted":
        shutil.rmtree(folder)
    head = _snapshot(tmp_path)

    fake_http.add(reg.TOKEN_PATH, 200, {"access_token": "tok"})
    _queue_node_registration(fake_http, nodeName=folder.name)
    _queue_ui_upload(fake_http, folder.name)
    args = _base_args(changed=True, repo_root=str(tmp_path), base=base, head=head)

    assert reg.run_register(args) == 0
    assert _request_methods(fake_http) == methods
    output = capsys.readouterr().out
    assert message in output
    if change == "ui-deleted":
        assert "node=skipped ui=none" in output


@pytest.mark.parametrize(
    ("response", "result", "changed"),
    [
        ({"nodeName": "node_a", "node_name": "wrong_node"}, "created", False),
        ({"node_name": "node_a"}, "updated", True),
        ({}, "unchanged", False),
    ],
    ids=["single-camel-case", "first-push-snake-case", "single-folder-fallback"],
)
def test_uploads_raw_ui_after_registration(tmp_path, fake_http, capsys, response, result, changed):
    folder = tmp_path / "node_a"
    _write_node(folder, folder.name)
    (folder / "ui.js").write_bytes(_UI_BYTES)
    fake_http.add(reg.TOKEN_PATH, 200, {"access_token": "tok"})
    _queue_node_registration(fake_http, **response)
    _queue_ui_upload(fake_http, folder.name, result)
    options = {"changed": True, "base": "0" * 40} if changed else {"target": str(folder)}

    assert reg.run_register(_base_args(repo_root=str(tmp_path), **options)) == 0
    assert _request_methods(fake_http) == ["POST", "POST", "GET", "PUT"]
    upload = fake_http.requests[-1]
    assert upload.full_url == "http://api/admin/custom-node-ci/ui/node_a"
    assert upload.get_header("Authorization") == "Bearer tok"
    assert upload.get_header("Content-type") == "application/javascript"
    assert upload.data == _UI_BYTES
    assert f"[OK] node_a: node=completed ui={result} (v1.0.3)" in capsys.readouterr().out


@pytest.mark.parametrize("name_key", ["nodeName", "node_name"])
def test_upload_rejects_mismatched_registration_name(tmp_path, fake_http, capsys, name_key):
    folder = tmp_path / "node_a"
    _write_node(folder, folder.name)
    (folder / "ui.js").write_bytes(_UI_BYTES)
    fake_http.add(reg.TOKEN_PATH, 200, {"access_token": "tok"})
    _queue_node_registration(fake_http, **{name_key: "other"})

    assert reg.run_register(_base_args(target=str(folder), repo_root=str(tmp_path))) == 1
    assert _request_methods(fake_http) == ["POST", "POST", "GET"]
    assert "[FAIL] node_a: node=completed ui=failed: ui.js 대상 이름 불일치" in capsys.readouterr().err


@pytest.mark.skipif(shutil.which("git") is None, reason="git not available")
@pytest.mark.parametrize(
    ("folder_name", "schema_name", "message"),
    [
        ("node_a", "other", "ui.js 대상 이름 불일치"),
        ("node_a", None, "NodeSchema.name 을 정적으로"),
        ("노드", "노드", "ui.js 대상 이름 형식"),
        ("x" * 129, "x" * 129, "ui.js 대상 이름 형식"),
    ],
    ids=["mismatch", "dynamic", "invalid-characters", "too-long"],
)
def test_ui_only_rejects_invalid_name(tmp_path, fake_http, capsys, folder_name, schema_name, message):
    _git(tmp_path, "init", "-q")
    folder = tmp_path / folder_name
    _write_node(folder, schema_name or folder_name)
    if schema_name is None:
        main_py = folder / "main.py"
        main_py.write_text(
            main_py.read_text(encoding="utf-8").replace(f"name={folder_name!r}", "name=type(self).__name__"),
            encoding="utf-8",
        )
    base = _snapshot(tmp_path)
    (folder / "ui.js").write_bytes(_UI_BYTES)
    head = _snapshot(tmp_path)

    assert reg.run_register(_base_args(changed=True, repo_root=str(tmp_path), base=base, head=head)) == 1
    assert fake_http.requests == []
    assert f"[FAIL] {folder_name}: node=skipped ui=failed: {message}" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("submit_status", "poll_status", "message"),
    [
        (403, None, "등록 요청 실패"),
        (200, None, "등록 거부"),
        (200, "failed", "등록 실패"),
        (200, "pending", "등록 타임아웃"),
    ],
    ids=["http-error", "rejected", "failed-task", "timeout"],
)
def test_failed_registration_never_uploads_ui(tmp_path, fake_http, capsys, submit_status, poll_status, message):
    folder = tmp_path / "node_a"
    _write_node(folder, folder.name)
    (folder / "ui.js").write_bytes(_UI_BYTES)
    fake_http.add(reg.TOKEN_PATH, 200, {"access_token": "tok"})
    fake_http.add(reg.REGISTER_PATH, submit_status, {"taskId": "abc", "status": "pending" if poll_status else "failed"})
    if poll_status:
        fake_http.add(reg.TASK_PATH.format(task_id="abc"), 200, {"status": poll_status})

    assert reg.run_register(_base_args(target=str(folder), poll_timeout=0)) == 1
    assert "PUT" not in _request_methods(fake_http)
    output = capsys.readouterr().err
    assert f"[FAIL] node_a: node=failed: {message}" in output
    assert "ui=skipped" in output


@pytest.mark.parametrize("too_large", [True, False], ids=["exceeds-limit", "exact-limit"])
def test_ui_upload_size_limit(tmp_path, fake_http, capsys, too_large):
    folder = tmp_path / "node_a"
    _write_node(folder, folder.name)
    limit = 5 * 1024 * 1024
    (folder / "ui.js").write_bytes(b"x" * (limit + too_large))
    fake_http.add(reg.TOKEN_PATH, 200, {"access_token": "tok"})
    _queue_node_registration(fake_http)
    if not too_large:
        _queue_ui_upload(fake_http, folder.name)

    assert reg.run_register(_base_args(target=str(folder), repo_root=str(tmp_path))) == int(too_large)
    if too_large:
        assert "PUT" not in _request_methods(fake_http)
        assert "ui=failed: ui.js 크기가 5 MiB 를 초과합니다." in capsys.readouterr().err
    else:
        upload = fake_http.requests[-1]
        assert upload.method == "PUT"
        assert len(upload.data) == limit
        assert fake_http.timeouts == [30, 30, 30, 120]


def test_ui_read_error_is_counted(tmp_path, fake_http, monkeypatch, capsys):
    folder = tmp_path / "node_a"
    _write_node(folder, folder.name)
    ui = folder / "ui.js"
    ui.write_bytes(_UI_BYTES)
    os_open = reg.os.open

    def open_path(path, flags, *args, **kwargs):
        if path == ui:
            assert flags == reg.os.O_RDONLY | getattr(reg.os, "O_NOFOLLOW", 0)
            raise OSError("UI read failed")
        return os_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(reg.os, "open", open_path)
    fake_http.add(reg.TOKEN_PATH, 200, {"access_token": "tok"})
    _queue_node_registration(fake_http)

    assert reg.run_register(_base_args(target=str(folder), repo_root=str(tmp_path))) == 1
    assert "PUT" not in _request_methods(fake_http)
    assert "UI read failed" in capsys.readouterr().err


@pytest.mark.parametrize("second_401", [False, True], ids=["retry-succeeds", "retry-stops"])
def test_ui_upload_reauths_once(tmp_path, fake_http, capsys, second_401):
    folder = tmp_path / "node_a"
    _write_node(folder, folder.name)
    (folder / "ui.js").write_bytes(_UI_BYTES)
    fake_http.add(reg.TOKEN_PATH, 200, {"access_token": "stale"})
    fake_http.add(reg.TOKEN_PATH, 200, {"access_token": "fresh"})
    _queue_node_registration(fake_http)
    ui_path = "/admin/custom-node-ci/ui/node_a"
    fake_http.add(ui_path, 401, {"detail": "expired"})
    if second_401:
        fake_http.add(ui_path, 401, {"detail": "still expired"})
    else:
        _queue_ui_upload(fake_http, folder.name)

    assert reg.run_register(_base_args(target=str(folder), repo_root=str(tmp_path))) == int(second_401)
    assert _request_methods(fake_http) == ["POST", "POST", "GET", "PUT", "POST", "PUT"]
    assert fake_http.timeouts == [30, 30, 30, 120, 30, 120]
    uploads = [request for request in fake_http.requests if request.method == "PUT"]
    assert [request.get_header("Authorization") for request in uploads] == ["Bearer stale", "Bearer fresh"]
    assert [request.data for request in uploads] == [_UI_BYTES, _UI_BYTES]
    if second_401:
        assert "HTTP 401" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("status", "body", "messages"),
    [
        (404, {"code": "404119", "msg": {"ko": "노드 없음", "en": "missing"}},
         ("노드 없음", "같은 이름의 노드가 등록돼 있지 않다")),
        (403, {"code": "403000", "msg": {"en": "Admin-managed node"}}, ("Admin-managed node",)),
        (409, {"code": "409000", "detail": "Concurrent update"}, ("409000", "Concurrent update")),
        (404, {"detail": "Not Found"}, ("backend 에 UI CI 경로가 없다. backend 버전과 base URL 을 확인한다",)),
        (404, b"Not Found", ("HTTP 404", "Not Found")),
        (404, b"<html>Not Found</html>", ("HTTP 404", "<html>Not Found</html>")),
        (413, {"detail": "Payload too large"}, ("HTTP 413", "Payload too large")),
    ],
    ids=["missing-node", "admin-managed", "domain-body", "old-backend", "text-404", "html-404", "too-large"],
)
def test_ui_upload_error_message(tmp_path, fake_http, capsys, status, body, messages):
    folder = tmp_path / "node_a"
    _write_node(folder, folder.name)
    (folder / "ui.js").write_bytes(_UI_BYTES)
    fake_http.add(reg.TOKEN_PATH, 200, {"access_token": "tok"})
    _queue_node_registration(fake_http)
    fake_http.add("/admin/custom-node-ci/ui/node_a", status, body)

    assert reg.run_register(_base_args(target=str(folder), repo_root=str(tmp_path))) == 1
    output = capsys.readouterr().err
    assert "[FAIL] node_a: node=completed ui=failed:" in output
    for message in messages:
        assert message in output
    if not isinstance(body, dict):
        assert "backend 에 UI CI 경로가 없다" not in output


def test_partial_ui_failure_reports_both_folders(tmp_path, fake_http, capsys):
    for name in ("node_a", "node_b"):
        folder = tmp_path / name
        _write_node(folder, name)
        (folder / "ui.js").write_bytes(_UI_BYTES)
    fake_http.add(reg.TOKEN_PATH, 200, {"access_token": "tok"})
    _queue_node_registration(fake_http, nodeName="node_a")
    _queue_node_registration(fake_http, nodeName="node_b")
    fake_http.add("/admin/custom-node-ci/ui/node_a", 409, {"detail": "Concurrent update"})
    _queue_ui_upload(fake_http, "node_b", "unchanged")

    assert reg.run_register(_base_args(changed=True, base="0" * 40, repo_root=str(tmp_path))) == 1
    output = capsys.readouterr()
    assert "[FAIL] node_a: node=completed ui=failed: HTTP 409" in output.err
    assert "[OK] node_b: node=completed ui=unchanged (v1.0.3)" in output.out
    assert "1/2" in output.err
