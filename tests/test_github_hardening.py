from __future__ import annotations

import asyncio
import base64
import io
import json
import tarfile
from typing import Any

import httpx
import pytest
from fastmcp import Client

from servers import github_personal


def _gh_url(path: str) -> str:
    return "https://" + "github.com" + path


def _log_url(path: str) -> str:
    return "https://" + "pipelines.actions.githubusercontent.com" + path


def _parse_payload(result: Any) -> dict[str, Any]:
    if getattr(result, "structured_content", None) is not None:
        return dict(result.structured_content)
    data = getattr(result, "data", None)
    if isinstance(data, dict):
        return data
    for item in getattr(result, "content", []) or []:
        txt = getattr(item, "text", None)
        if isinstance(txt, str):
            try:
                parsed = json.loads(txt)
                if isinstance(parsed, dict):
                    return parsed
            except json.JSONDecodeError:
                pass
    raise AssertionError(f"Unexpected tool output shape: {result!r}")


def _make_tarball(files: dict[str, bytes], root: str = "alice-app-deadbeef") -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for rel_path, content in files.items():
            info = tarfile.TarInfo(name=f"{root}/{rel_path}")
            info.size = len(content)
            tf.addfile(info, io.BytesIO(content))
    return buf.getvalue()


@pytest.mark.asyncio
async def test_branch_write_lock_serializes_concurrent_patches_and_retries_422(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GITHUB_PAT", "github_pat_test")
    monkeypatch.setenv("GITHUB_DEFAULT_OWNER", "alice")
    monkeypatch.setenv("GITHUB_ALLOWED_WRITE_OWNERS", "alice")

    branch_head = "sha_0"
    files_by_head: dict[str, dict[str, str]] = {
        "sha_0": {"a.py": "VAL_A = 1\n", "b.py": "VAL_B = 1\n"},
    }
    commit_seq = 0
    inject_external_422_once = False
    inject_put_409_once = True
    current_put_sha = "blob_put_v1"
    patch_parents: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal branch_head, commit_seq, inject_external_422_once, inject_put_409_once, current_put_sha
        path = request.url.path
        body = json.loads(request.content.decode("utf-8")) if request.content else {}

        if request.method == "GET" and path == "/repos/alice/app/git/ref/heads/feat":
            return httpx.Response(200, json={"object": {"sha": branch_head}})
        if request.method == "GET" and path.startswith("/repos/alice/app/git/commits/"):
            sha = path.rsplit("/", 1)[-1]
            return httpx.Response(200, json={"tree": {"sha": f"tree_{sha}"}})
        if request.method == "GET" and path.startswith("/repos/alice/app/git/trees/"):
            sha = path.rsplit("/", 1)[-1].removeprefix("tree_")
            cur_files = files_by_head[sha]
            return httpx.Response(
                200,
                json={
                    "truncated": False,
                    "tree": [
                        {"path": fp, "type": "blob", "mode": "100644", "size": len(txt)}
                        for fp, txt in cur_files.items()
                    ],
                },
            )
        if request.method == "GET" and path.startswith("/repos/alice/app/contents/"):
            rel = path.removeprefix("/repos/alice/app/contents/")
            ref = request.url.params.get("ref", branch_head)
            if rel == "c.py":
                txt = "VAL_C = 1\n"
                return httpx.Response(
                    200,
                    json={
                        "path": rel,
                        "sha": current_put_sha,
                        "size": len(txt),
                        "encoding": "base64",
                        "content": base64.b64encode(txt.encode("utf-8")).decode("ascii"),
                    },
                )
            cur_files = files_by_head.get(ref, files_by_head[branch_head])
            if rel not in cur_files:
                return httpx.Response(404, json={"message": "Not Found"})
            txt = cur_files[rel]
            return httpx.Response(
                200,
                json={
                    "path": rel,
                    "sha": f"blob_{rel}",
                    "size": len(txt),
                    "encoding": "base64",
                    "content": base64.b64encode(txt.encode("utf-8")).decode("ascii"),
                },
            )
        if request.method == "POST" and path == "/repos/alice/app/git/blobs":
            return httpx.Response(201, json={"sha": f"blob_{hash(body['content']) & 0xFFFF:x}"})
        if request.method == "POST" and path == "/repos/alice/app/git/trees":
            return httpx.Response(201, json={"sha": f"new_tree_{commit_seq + 1}"})
        if request.method == "POST" and path == "/repos/alice/app/git/commits":
            commit_seq += 1
            parent = body["parents"][0]
            patch_parents.append(parent)
            new_sha = f"sha_{commit_seq}"
            files_by_head[new_sha] = dict(files_by_head[parent])
            return httpx.Response(
                201,
                json={"sha": new_sha, "html_url": _gh_url(f"/alice/app/commit/{new_sha}")},
            )
        if request.method == "PATCH" and path == "/repos/alice/app/git/refs/heads/feat":
            if inject_external_422_once:
                inject_external_422_once = False
                files_by_head["sha_ext"] = dict(files_by_head[branch_head])
                branch_head = "sha_ext"
                return httpx.Response(422, json={"message": "Update is not a fast forward"})
            branch_head = body["sha"]
            return httpx.Response(200, json={"object": {"sha": branch_head}})
        if request.method == "PUT" and path == "/repos/alice/app/contents/c.py":
            if inject_put_409_once:
                inject_put_409_once = False
                current_put_sha = "blob_put_v2"
                return httpx.Response(409, json={"message": "c.py does not match blob_put_v1"})
            assert body.get("sha") == "blob_put_v2"
            return httpx.Response(
                200,
                json={
                    "content": {"path": "c.py", "html_url": _gh_url("/alice/app/blob/feat/c.py")},
                    "commit": {"sha": "sha_put_ok"},
                },
            )
        return httpx.Response(404, json={"message": f"Unhandled {request.method} {path}"})

    github_personal.set_test_transport(httpx.MockTransport(handler))
    try:
        async with Client(github_personal.mcp) as client:
            r1_raw, r2_raw = await asyncio.gather(
                client.call_tool(
                    "gh_patch_files",
                    {
                        "owner": "alice",
                        "repo": "app",
                        "branch": "feat",
                        "file_paths": ["a.py"],
                        "old_strings": ["VAL_A = 1"],
                        "new_strings": ["VAL_A = 2"],
                        "message": "update a",
                    },
                ),
                client.call_tool(
                    "gh_patch_files",
                    {
                        "owner": "alice",
                        "repo": "app",
                        "branch": "feat",
                        "file_paths": ["b.py"],
                        "old_strings": ["VAL_B = 1"],
                        "new_strings": ["VAL_B = 2"],
                        "message": "update b",
                    },
                ),
            )
            r1 = _parse_payload(r1_raw)
            r2 = _parse_payload(r2_raw)
            assert "isError" not in r1 and "isError" not in r2
            assert patch_parents == ["sha_0", "sha_1"]

            # External 422 auto-retry when expected_head_sha is empty
            inject_external_422_once = True
            r3 = _parse_payload(
                await client.call_tool(
                    "gh_patch_files",
                    {
                        "owner": "alice",
                        "repo": "app",
                        "branch": "feat",
                        "file_paths": ["a.py"],
                        "old_strings": ["VAL_A = 1"],
                        "new_strings": ["VAL_A = 3"],
                        "message": "retry after external 422",
                    },
                )
            )
            assert "isError" not in r3
            assert r3["base_commit_sha"] == "sha_ext"

            # gh_create_or_update_file auto-retries 409 once when sha is omitted
            r_put = _parse_payload(
                await client.call_tool(
                    "gh_create_or_update_file",
                    {
                        "owner": "alice",
                        "repo": "app",
                        "branch": "feat",
                        "path": "c.py",
                        "content": "VAL_C = 2\n",
                        "message": "update c",
                    },
                )
            )
            assert "isError" not in r_put
            assert r_put["commit_sha"] == "sha_put_ok"
    finally:
        github_personal.set_test_transport(None)


@pytest.mark.asyncio
async def test_search_code_in_ref_tarball_and_tree_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_PAT", "github_pat_test")
    monkeypatch.setenv("GITHUB_DEFAULT_OWNER", "alice")

    tarball_bytes = _make_tarball(
        {
            "src/router.py": b"def route_feature_v2():\n    return 'keenable'\n",
            "src/ui/card.ts": b"export const route_feature_v2 = true;\n",
            "node_modules/pkg/index.js": b"const route_feature_v2 = 1;\n",
            "assets/logo.png": b"\x89PNG\r\n\x1a\nroute_feature_v2",
        }
    )
    fail_tarball = False

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path == "/repos/alice/app/tarball/feat/branch-search":
            if fail_tarball:
                return httpx.Response(500, text="tarball unavailable")
            return httpx.Response(200, content=tarball_bytes)
        if request.method == "GET" and path in {
            "/repos/alice/app/git/trees/feat/branch-search",
            "/repos/alice/app/git/trees/feat%2Fbranch-search",
        }:
            return httpx.Response(
                200,
                json={
                    "truncated": False,
                    "tree": [
                        {"path": "src/router.py", "type": "blob", "size": 50},
                        {"path": "assets/logo.png", "type": "blob", "size": 30},
                    ],
                },
            )
        if request.method == "GET" and path == "/repos/alice/app/contents/src/router.py":
            raw = b"def route_feature_v2():\n    return 'keenable'\n"
            return httpx.Response(
                200,
                json={
                    "path": "src/router.py",
                    "encoding": "base64",
                    "content": base64.b64encode(raw).decode("ascii"),
                },
            )
        return httpx.Response(404, json={"message": f"Unhandled {path}"})

    github_personal.set_test_transport(httpx.MockTransport(handler))
    try:
        async with Client(github_personal.mcp) as client:
            # Bare repo expands with GITHUB_DEFAULT_OWNER + tarball mode + skips node_modules & png
            res = _parse_payload(
                await client.call_tool(
                    "gh_search_code",
                    {"query": "route_feature_v2", "repo": "app", "ref": "feat/branch-search"},
                )
            )
            assert res["search_mode"] == "ref_tarball"
            assert res["repo"] == "alice/app"
            assert res["scanned_files"] == 2
            assert {it["path"] for it in res["items"]} == {"src/router.py", "src/ui/card.ts"}

            # Regex + path_prefix filter
            res_re = _parse_payload(
                await client.call_tool(
                    "gh_search_code",
                    {
                        "query": r"def\s+route_feature_v\d+",
                        "repo": "alice/app",
                        "ref": "feat/branch-search",
                        "path_prefix": "src",
                        "is_regex": True,
                    },
                )
            )
            assert len(res_re["items"]) == 1
            assert res_re["items"][0]["path"] == "src/router.py"
            assert res_re["items"][0]["matching_lines"] == [1]

            # Fallback to ref_tree when tarball fails
            fail_tarball = True
            res_tree = _parse_payload(
                await client.call_tool(
                    "gh_search_code",
                    {"query": "keenable", "repo": "alice/app", "ref": "feat/branch-search"},
                )
            )
            assert res_tree["search_mode"] == "ref_tree"
            assert res_tree["items"][0]["path"] == "src/router.py"
    finally:
        github_personal.set_test_transport(None)


@pytest.mark.asyncio
async def test_check_ci_multi_workflow_wait_failure_logs_and_long_running_poll(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GITHUB_PAT", "github_pat_test")
    monkeypatch.setenv("GITHUB_DEFAULT_OWNER", "alice")

    fake_clock = [0.0]

    async def fake_sleep(sec: float) -> None:
        fake_clock[0] += sec

    monkeypatch.setattr(github_personal, "_ci_poll_sleep", fake_sleep)
    monkeypatch.setattr(github_personal.time, "monotonic", lambda: fake_clock[0])

    list_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal list_calls
        if request.url.host == "pipelines.actions.githubusercontent.com":
            return httpx.Response(200, content=b"FAILED tests/test_app.py::test_x\nAssertionError: boom\n")

        path = request.url.path
        if request.method == "GET" and path == "/repos/alice/app/actions/runs":
            list_calls += 1
            # 1st call: startup grace (no runs yet)
            if list_calls == 1:
                return httpx.Response(200, json={"total_count": 0, "workflow_runs": []})
            # 2nd call: both CI and Deploy in_progress on same head_sha
            if list_calls == 2:
                return httpx.Response(
                    200,
                    json={
                        "total_count": 2,
                        "workflow_runs": [
                            {
                                "id": 501,
                                "name": "CI",
                                "head_branch": "feat",
                                "head_sha": "abc123",
                                "status": "in_progress",
                                "conclusion": None,
                                "html_url": _gh_url("/alice/app/actions/runs/501"),
                            },
                            {
                                "id": 502,
                                "name": "Deploy Preview",
                                "head_branch": "feat",
                                "head_sha": "abc123",
                                "status": "in_progress",
                                "conclusion": None,
                                "html_url": _gh_url("/alice/app/actions/runs/502"),
                            },
                        ],
                    },
                )
            # 3rd+ call: CI failed, Deploy succeeded
            return httpx.Response(
                200,
                json={
                    "total_count": 2,
                    "workflow_runs": [
                        {
                            "id": 501,
                            "name": "CI",
                            "head_branch": "feat",
                            "head_sha": "abc123",
                            "status": "completed",
                            "conclusion": "failure",
                            "html_url": _gh_url("/alice/app/actions/runs/501"),
                        },
                        {
                            "id": 502,
                            "name": "Deploy Preview",
                            "head_branch": "feat",
                            "head_sha": "abc123",
                            "status": "completed",
                            "conclusion": "success",
                            "html_url": _gh_url("/alice/app/actions/runs/502"),
                        },
                    ],
                },
            )
        if request.method == "GET" and path == "/repos/alice/app/actions/runs/501/jobs":
            return httpx.Response(
                200,
                json={
                    "total_count": 1,
                    "jobs": [
                        {
                            "id": 901,
                            "name": "pytest",
                            "status": "completed",
                            "conclusion": "failure",
                            "html_url": _gh_url("/alice/app/actions/runs/501/job/901"),
                            "steps": [{"number": 1, "name": "pytest", "status": "completed", "conclusion": "failure"}],
                        }
                    ],
                },
            )
        if request.method == "GET" and path == "/repos/alice/app/actions/jobs/901/logs":
            return httpx.Response(
                302,
                headers={"Location": _log_url("/logs/901")},
            )
        if request.method == "GET" and path == "/repos/alice/app/actions/runs/777":
            return httpx.Response(
                200,
                json={
                    "id": 777,
                    "name": "Production Deploy",
                    "head_branch": "main",
                    "head_sha": "def456",
                    "status": "in_progress",
                    "conclusion": None,
                    "html_url": _gh_url("/alice/app/actions/runs/777"),
                },
            )
        if request.method == "GET" and path == "/repos/alice/app/actions/runs/777/jobs":
            return httpx.Response(
                200,
                json={
                    "total_count": 1,
                    "jobs": [
                        {
                            "id": 977,
                            "name": "deploy",
                            "status": "in_progress",
                            "conclusion": None,
                            "html_url": _gh_url("/alice/app/actions/runs/777/job/977"),
                            "steps": [
                                {"number": 1, "name": "build", "status": "completed", "conclusion": "success"},
                                {"number": 2, "name": "rollout", "status": "in_progress", "conclusion": ""},
                            ],
                        }
                    ],
                },
            )
        return httpx.Response(404, json={"message": f"Unhandled {path}"})

    github_personal.set_test_transport(httpx.MockTransport(handler))
    try:
        async with Client(github_personal.mcp) as client:
            res = _parse_payload(
                await client.call_tool(
                    "gh_check_ci",
                    {
                        "owner": "alice",
                        "repo": "app",
                        "branch": "feat",
                        "head_sha": "abc123",
                        "wait_seconds": 30,
                    },
                )
            )
            assert res["overall_status"] == "failure"
            assert res["timed_out_waiting"] is False
            assert res["tracked_runs_count"] == 2
            assert len(res["inspected_runs"]) == 1
            assert "AssertionError: boom" in res["inspected_runs"][0]["jobs"][0]["log_tail"]

            # Long-running deploy workflow hits wait_seconds=10 and returns clean next_poll_hint
            long_res = _parse_payload(
                await client.call_tool(
                    "gh_check_ci",
                    {"owner": "alice", "repo": "app", "run_id": 777, "wait_seconds": 10},
                )
            )
            assert long_res["overall_status"] == "in_progress"
            assert long_res["timed_out_waiting"] is True
            assert "run_id=777" in long_res["next_poll_hint"]
    finally:
        github_personal.set_test_transport(None)


@pytest.mark.asyncio
async def test_syntax_precheck_across_languages_and_escape_hatch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_PAT", "github_pat_test")
    monkeypatch.setenv("GITHUB_ALLOWED_WRITE_OWNERS", "alice")

    # Unit-level checks across Python, JSON, JSONC, TOML, YAML, Jinja-YAML, Shell
    assert await github_personal._check_file_syntax("app.py", "def ok():\n    return 1\n") is None
    py_err = await github_personal._check_file_syntax("app.py", "def broken(:\n    pass\n")
    assert py_err is not None and py_err["language"] == "python" and py_err["line"] == 1

    assert await github_personal._check_file_syntax("package.json", '{"name": "ok"}') is None
    json_err = await github_personal._check_file_syntax("package.json", '{"name": }')
    assert json_err is not None and json_err["language"] == "json"

    # JSONC files with comments must NOT false-positive
    assert await github_personal._check_file_syntax(".vscode/settings.json", '// comment\n{"a": 1}\n') is None
    assert await github_personal._check_file_syntax("tsconfig.app.json", '/* c */\n{"compilerOptions": {}}\n') is None

    assert await github_personal._check_file_syntax("pyproject.toml", '[project]\nname = "x"\n') is None
    toml_err = await github_personal._check_file_syntax("pyproject.toml", "[project\nname = 'x'\n")
    assert toml_err is not None and toml_err["language"] == "toml"

    assert await github_personal._check_file_syntax("ci.yml", "name: CI\non: [push]\n") is None
    yml_err = await github_personal._check_file_syntax("ci.yml", "jobs:\n  - [unclosed\n")
    assert yml_err is not None and yml_err["language"] == "yaml"
    assert await github_personal._check_file_syntax("helm/values.yaml", "image: {{ .Values.tag }}\n") is None

    sh_err = await github_personal._check_file_syntax("deploy.sh", "if [ 1 -eq 1 ]; then\n  echo hi\n")
    if sh_err is not None:
        assert sh_err["language"] == "shell"

    # Tool-level block & skip_syntax_check=True override
    put_called = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal put_called
        if request.method == "GET":
            return httpx.Response(404, json={"message": "Not Found"})
        if request.method == "PUT":
            put_called += 1
            return httpx.Response(
                201,
                json={
                    "content": {"path": "bad.py", "html_url": _gh_url("/alice/app/blob/feat/bad.py")},
                    "commit": {"sha": "sha_override"},
                },
            )
        return httpx.Response(404)

    github_personal.set_test_transport(httpx.MockTransport(handler))
    try:
        async with Client(github_personal.mcp) as client:
            blocked = _parse_payload(
                await client.call_tool(
                    "gh_create_or_update_file",
                    {
                        "owner": "alice",
                        "repo": "app",
                        "branch": "feat",
                        "path": "bad.py",
                        "content": "def oops(:\n",
                        "message": "bad syntax",
                    },
                )
            )
            assert blocked["isError"] is True
            assert "Syntax pre-check failed" in blocked["error"]
            assert put_called == 0

            allowed = _parse_payload(
                await client.call_tool(
                    "gh_create_or_update_file",
                    {
                        "owner": "alice",
                        "repo": "app",
                        "branch": "feat",
                        "path": "bad.py",
                        "content": "def oops(:\n",
                        "message": "intentional fixture",
                        "skip_syntax_check": True,
                    },
                )
            )
            assert "isError" not in allowed
            assert put_called == 1
    finally:
        github_personal.set_test_transport(None)


@pytest.mark.asyncio
async def test_line_numbers_toggle_auto_strip_and_array_mismatch_diagnostics(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GITHUB_PAT", "github_pat_test")
    monkeypatch.setenv("GITHUB_ALLOWED_WRITE_OWNERS", "alice")

    sample_py = "x = 1\ny = 2\nz = 3\n"

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path == "/repos/alice/app/contents/sample.py":
            return httpx.Response(
                200,
                json={
                    "path": "sample.py",
                    "sha": "sha_sample",
                    "size": len(sample_py),
                    "encoding": "base64",
                    "content": base64.b64encode(sample_py.encode("utf-8")).decode("ascii"),
                    "html_url": _gh_url("/alice/app/blob/feat/sample.py"),
                },
            )
        if request.method == "GET" and path == "/repos/alice/app/git/ref/heads/feat":
            return httpx.Response(200, json={"object": {"sha": "head_1"}})
        if request.method == "GET" and path == "/repos/alice/app/git/commits/head_1":
            return httpx.Response(200, json={"tree": {"sha": "tree_1"}})
        if request.method == "GET" and path == "/repos/alice/app/git/trees/tree_1":
            return httpx.Response(
                200,
                json={
                    "truncated": False,
                    "tree": [{"path": "sample.py", "type": "blob", "mode": "100644", "size": len(sample_py)}],
                },
            )
        return httpx.Response(404)

    github_personal.set_test_transport(httpx.MockTransport(handler))
    try:
        async with Client(github_personal.mcp) as client:
            raw_read = _parse_payload(
                await client.call_tool(
                    "gh_get_file_contents",
                    {"owner": "alice", "repo": "app", "path": "sample.py", "include_line_numbers": False},
                )
            )
            assert raw_read["content"] == "x = 1\ny = 2\nz = 3"

            # Consecutive multi-line N: prefix auto-strips cleanly in dry_run with warning
            auto_stripped = _parse_payload(
                await client.call_tool(
                    "gh_patch_files",
                    {
                        "owner": "alice",
                        "repo": "app",
                        "branch": "feat",
                        "file_paths": ["sample.py"],
                        "old_strings": ["1: x = 1\n2: y = 2"],
                        "new_strings": ["x = 10\ny = 20"],
                        "message": "auto strip",
                        "dry_run": True,
                    },
                )
            )
            assert auto_stripped["dry_run"] is True
            assert "+x = 10" in auto_stripped["diff_preview"]
            assert auto_stripped["warnings"]

            # Detailed array length mismatch diagnostics
            mismatch = _parse_payload(
                await client.call_tool(
                    "gh_patch_files",
                    {
                        "owner": "alice",
                        "repo": "app",
                        "branch": "feat",
                        "file_paths": ["a.py", "b.py"],
                        "old_strings": ["x = 1", "y = 2"],
                        "new_strings": ["x = 2"],
                        "message": "mismatch",
                    },
                )
            )
            assert mismatch["isError"] is True
            assert mismatch["array_lengths"] == {"file_paths": 2, "old_strings": 2, "new_strings": 1}
            assert mismatch["last_items"]["file_paths"] == "b.py"
            assert mismatch["last_items"]["new_strings"] == "x = 2"
    finally:
        github_personal.set_test_transport(None)


@pytest.mark.asyncio
async def test_search_my_issues_and_prs_kind_all_concurrent_merge_dedup_sort(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GITHUB_PAT", "github_pat_test")
    monkeypatch.setenv("GITHUB_DEFAULT_OWNER", "alice")

    seen_queries: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/search/issues":
            q = request.url.params.get("q", "")
            seen_queries.append(q)
            if "is:pr" in q or "is:pull-request" in q:
                return httpx.Response(
                    200,
                    json={
                        "total_count": 2,
                        "items": [
                            {
                                "number": 10,
                                "title": "PR newest",
                                "state": "open",
                                "pull_request": {"url": "https://api.github.com/repos/alice/app/pulls/10"},
                                "repository_url": "https://api.github.com/repos/alice/app",
                                "user": {"login": "alice"},
                                "labels": [],
                                "comments": 1,
                                "updated_at": "2026-04-03T12:00:00Z",
                                "html_url": _gh_url("/alice/app/pull/10"),
                            },
                            {
                                "number": 11,
                                "title": "Duplicate item",
                                "state": "open",
                                "pull_request": {"url": "https://api.github.com/repos/alice/app/pulls/11"},
                                "repository_url": "https://api.github.com/repos/alice/app",
                                "user": {"login": "alice"},
                                "labels": [],
                                "comments": 0,
                                "updated_at": "2026-04-01T12:00:00Z",
                                "html_url": _gh_url("/alice/app/pull/11"),
                            },
                        ],
                    },
                )
            if "is:issue" in q:
                return httpx.Response(
                    200,
                    json={
                        "total_count": 2,
                        "items": [
                            {
                                "number": 5,
                                "title": "Issue middle",
                                "state": "open",
                                "repository_url": "https://api.github.com/repos/alice/app",
                                "user": {"login": "alice"},
                                "labels": [{"name": "bug"}],
                                "comments": 2,
                                "updated_at": "2026-04-02T12:00:00Z",
                                "html_url": _gh_url("/alice/app/issues/5"),
                            },
                            {
                                "number": 11,
                                "title": "Duplicate item",
                                "state": "open",
                                "pull_request": {"url": "https://api.github.com/repos/alice/app/pulls/11"},
                                "repository_url": "https://api.github.com/repos/alice/app",
                                "user": {"login": "alice"},
                                "labels": [],
                                "comments": 0,
                                "updated_at": "2026-04-01T12:00:00Z",
                                "html_url": _gh_url("/alice/app/pull/11"),
                            },
                        ],
                    },
                )
            return httpx.Response(
                422,
                json={"message": "Validation Failed: Query must include 'is:issue' or 'is:pull-request'"},
            )
        return httpx.Response(404)

    github_personal.set_test_transport(httpx.MockTransport(handler))
    try:
        async with Client(github_personal.mcp) as client:
            # kind="all" runs both is:pr and is:issue concurrently, deduplicates, sorts desc, slices to limit
            res_all = _parse_payload(
                await client.call_tool(
                    "call_tool",
                    {"name": "gh_search_my_issues_and_prs", "arguments": {"kind": "all", "limit": 2}},
                )
            )
            assert "isError" not in res_all
            assert len(seen_queries) == 2
            assert any("is:pr" in q for q in seen_queries)
            assert any("is:issue" in q for q in seen_queries)
            assert res_all["total_count"] == 4
            assert res_all["count"] == 2
            assert [it["number"] for it in res_all["items"]] == [10, 5]
            assert [it["kind"] for it in res_all["items"]] == ["pr", "issue"]

            # Full limit shows deduplication (3 unique items instead of 4)
            res_dedup = _parse_payload(
                await client.call_tool(
                    "call_tool",
                    {"name": "gh_search_my_issues_and_prs", "arguments": {"kind": "all", "limit": 10}},
                )
            )
            assert res_dedup["count"] == 3
            assert [it["number"] for it in res_dedup["items"]] == [10, 5, 11]

            # Explicit is:pull-request in query with kind="all" issues a single request
            seen_queries.clear()
            res_explicit = _parse_payload(
                await client.call_tool(
                    "call_tool",
                    {
                        "name": "gh_search_my_issues_and_prs",
                        "arguments": {"kind": "all", "query": "is:pull-request"},
                    },
                )
            )
            assert "isError" not in res_explicit
            assert len(seen_queries) == 1
            assert "is:pull-request" in seen_queries[0]

            # kind="issue" preserves single-query behavior
            seen_queries.clear()
            res_issue = _parse_payload(
                await client.call_tool(
                    "call_tool",
                    {"name": "gh_search_my_issues_and_prs", "arguments": {"kind": "issue"}},
                )
            )
            assert "isError" not in res_issue
            assert len(seen_queries) == 1
            assert "is:issue" in seen_queries[0]
    finally:
        github_personal.set_test_transport(None)


@pytest.mark.asyncio
async def test_hidden_cleanup_tools_delete_branch_update_issue_and_pr(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GITHUB_PAT", "github_pat_test")
    monkeypatch.setenv("GITHUB_DEFAULT_OWNER", "alice")
    monkeypatch.setenv("GITHUB_ALLOWED_WRITE_OWNERS", "alice")

    delete_paths: list[str] = []
    patch_calls: list[tuple[str, dict[str, Any]]] = []
    low_rate_headers = {
        "X-RateLimit-Remaining": "10",
        "X-RateLimit-Limit": "5000",
        "X-RateLimit-Reset": "1700000000",
        "X-RateLimit-Resource": "core",
    }

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        body = json.loads(request.content.decode("utf-8")) if request.content else {}
        if request.method == "GET" and path == "/repos/alice/app":
            return httpx.Response(200, json={"default_branch": "main"}, headers=low_rate_headers)
        if request.method == "DELETE" and path == "/repos/alice/app/git/refs/heads/test/foo":
            delete_paths.append(path)
            return httpx.Response(204, headers=low_rate_headers)
        if request.method == "DELETE" and path == "/repos/alice/app/git/refs/heads/missing-branch":
            return httpx.Response(422, json={"message": "Reference does not exist"}, headers=low_rate_headers)
        if request.method == "PATCH" and path == "/repos/alice/app/issues/42":
            patch_calls.append((path, body))
            return httpx.Response(
                200,
                json={
                    "number": 42,
                    "state": body.get("state", "closed"),
                    "state_reason": body.get("state_reason", "completed"),
                    "title": body.get("title", "Old title"),
                    "labels": [{"name": lb} for lb in body.get("labels", [])],
                    "html_url": _gh_url("/alice/app/issues/42"),
                },
                headers=low_rate_headers,
            )
        if request.method == "PATCH" and path == "/repos/alice/app/pulls/17":
            patch_calls.append((path, body))
            return httpx.Response(
                200,
                json={
                    "number": 17,
                    "state": body.get("state", "closed"),
                    "title": body.get("title", "Updated PR"),
                    "base": {"ref": body.get("base", "main")},
                    "html_url": _gh_url("/alice/app/pull/17"),
                },
                headers=low_rate_headers,
            )
        return httpx.Response(404, json={"message": f"Unhandled {request.method} {path}"})

    github_personal.set_test_transport(httpx.MockTransport(handler))
    try:
        async with Client(github_personal.mcp) as client:
            # Verify all 3 cleanup tools are hidden (not pinned in list_tools)
            visible_names = {t.name for t in await client.list_tools()}
            assert "gh_delete_branch" not in visible_names
            assert "gh_update_issue" not in visible_names
            assert "gh_update_pull_request" not in visible_names

            # 1) gh_delete_branch: owner guard fail-closed
            denied = _parse_payload(
                await client.call_tool(
                    "call_tool",
                    {
                        "name": "gh_delete_branch",
                        "arguments": {"owner": "other", "repo": "app", "branch": "test/foo"},
                    },
                )
            )
            assert denied["isError"] is True
            assert "GITHUB_ALLOWED_WRITE_OWNERS" in denied["error"]

            # 2) gh_delete_branch: strictly refuse default branch
            refused_default = _parse_payload(
                await client.call_tool(
                    "call_tool",
                    {
                        "name": "gh_delete_branch",
                        "arguments": {"owner": "alice", "repo": "app", "branch": "main"},
                    },
                )
            )
            assert refused_default["isError"] is True
            assert "default branch" in refused_default["error"].lower()
            assert delete_paths == []

            # 3) gh_delete_branch: non-existent branch returns clean error
            missing_res = _parse_payload(
                await client.call_tool(
                    "call_tool",
                    {
                        "name": "gh_delete_branch",
                        "arguments": {"owner": "alice", "repo": "app", "branch": "missing-branch"},
                    },
                )
            )
            assert missing_res["isError"] is True
            assert "does not exist" in missing_res["error"]

            # 4) gh_delete_branch: success on slash branch with receipt + rate_limit_warning
            del_ok = _parse_payload(
                await client.call_tool(
                    "call_tool",
                    {
                        "name": "gh_delete_branch",
                        "arguments": {"owner": "alice", "repo": "app", "branch": "test/foo"},
                    },
                )
            )
            assert "isError" not in del_ok
            assert del_ok["deleted"] is True
            assert delete_paths == ["/repos/alice/app/git/refs/heads/test/foo"]
            assert del_ok["change_receipt"]["action"] == "delete_branch"
            assert "deleted branch test/foo" in del_ok["change_receipt"]["summary_line"]
            assert "new_pr_url" not in del_ok["change_receipt"]
            assert "rate_limit_warning" in del_ok

            # 5) gh_update_issue: validation & success
            bad_state = _parse_payload(
                await client.call_tool(
                    "call_tool",
                    {
                        "name": "gh_update_issue",
                        "arguments": {"owner": "alice", "repo": "app", "issue_number": 42, "state": "merged"},
                    },
                )
            )
            assert bad_state["isError"] is True

            bad_reason = _parse_payload(
                await client.call_tool(
                    "call_tool",
                    {
                        "name": "gh_update_issue",
                        "arguments": {
                            "owner": "alice",
                            "repo": "app",
                            "issue_number": 42,
                            "state_reason": "wontfix",
                        },
                    },
                )
            )
            assert bad_reason["isError"] is True

            empty_issue = _parse_payload(
                await client.call_tool(
                    "call_tool",
                    {"name": "gh_update_issue", "arguments": {"owner": "alice", "repo": "app", "issue_number": 42}},
                )
            )
            assert empty_issue["isError"] is True

            issue_ok = _parse_payload(
                await client.call_tool(
                    "call_tool",
                    {
                        "name": "gh_update_issue",
                        "arguments": {
                            "owner": "alice",
                            "repo": "app",
                            "issue_number": 42,
                            "state": "closed",
                            "state_reason": "completed",
                            "labels": ["done"],
                        },
                    },
                )
            )
            assert "isError" not in issue_ok
            assert issue_ok["state"] == "closed"
            assert issue_ok["state_reason"] == "completed"
            assert issue_ok["labels"] == ["done"]
            assert issue_ok["change_receipt"]["action"] == "update_issue"
            assert "rate_limit_warning" in issue_ok

            # 6) gh_update_pull_request: validation & success (no merge)
            bad_pr_state = _parse_payload(
                await client.call_tool(
                    "call_tool",
                    {
                        "name": "gh_update_pull_request",
                        "arguments": {"owner": "alice", "repo": "app", "pull_number": 17, "state": "merged"},
                    },
                )
            )
            assert bad_pr_state["isError"] is True

            empty_pr = _parse_payload(
                await client.call_tool(
                    "call_tool",
                    {
                        "name": "gh_update_pull_request",
                        "arguments": {"owner": "alice", "repo": "app", "pull_number": 17},
                    },
                )
            )
            assert empty_pr["isError"] is True

            pr_ok = _parse_payload(
                await client.call_tool(
                    "call_tool",
                    {
                        "name": "gh_update_pull_request",
                        "arguments": {
                            "owner": "alice",
                            "repo": "app",
                            "pull_number": 17,
                            "state": "closed",
                            "title": "Close stale PR",
                            "base": "develop",
                        },
                    },
                )
            )
            assert "isError" not in pr_ok
            assert pr_ok["state"] == "closed"
            assert pr_ok["base"] == "develop"
            assert pr_ok["change_receipt"]["action"] == "update_pull_request"
            assert "rate_limit_warning" in pr_ok
            assert patch_calls[-1] == (
                "/repos/alice/app/pulls/17",
                {"state": "closed", "title": "Close stale PR", "base": "develop"},
            )
    finally:
        github_personal.set_test_transport(None)


@pytest.mark.asyncio
async def test_get_file_contents_occurrence_and_context_lines(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_PAT", "github_pat_test")

    lines = [f"line {i}" for i in range(1, 61)]
    lines[9] = "def needle_func_one():  # line 10"
    lines[29] = "def needle_func_two():  # line 30"
    lines[49] = "def needle_func_three():  # line 50"
    body_text = "\n".join(lines) + "\n"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/repos/alice/app/contents/multi.py":
            return httpx.Response(
                200,
                json={
                    "path": "multi.py",
                    "sha": "sha_multi",
                    "size": len(body_text),
                    "encoding": "base64",
                    "content": base64.b64encode(body_text.encode("utf-8")).decode("ascii"),
                    "html_url": _gh_url("/alice/app/blob/main/multi.py"),
                },
            )
        return httpx.Response(404)

    github_personal.set_test_transport(httpx.MockTransport(handler))
    try:
        async with Client(github_personal.mcp) as client:
            # 2nd occurrence with context_lines=2 -> lines 28..32
            res2 = _parse_payload(
                await client.call_tool(
                    "gh_get_file_contents",
                    {
                        "owner": "alice",
                        "repo": "app",
                        "path": "multi.py",
                        "find_keyword": "needle_func",
                        "occurrence": 2,
                        "context_lines": 2,
                    },
                )
            )
            assert "isError" not in res2
            assert res2["start_line"] == 28
            assert res2["end_line"] == 32
            assert res2["keyword_search"]["total_matches"] == 3
            assert res2["keyword_search"]["matched_occurrence"] == 2
            assert res2["keyword_search"]["matched_line"] == 30
            assert "30: def needle_func_two():" in res2["content"]

            # occurrence > total_matches clamps to last match with helpful note and context_lines=0
            res_clamp = _parse_payload(
                await client.call_tool(
                    "gh_get_file_contents",
                    {
                        "owner": "alice",
                        "repo": "app",
                        "path": "multi.py",
                        "find_keyword": "needle_func",
                        "occurrence": 9,
                        "context_lines": 0,
                    },
                )
            )
            assert res_clamp["start_line"] == 50
            assert res_clamp["end_line"] == 50
            assert res_clamp["keyword_search"]["matched_occurrence"] == 3
            assert res_clamp["keyword_search"]["matched_line"] == 50
            assert "exceeds 3 match(es)" in res_clamp["keyword_search"]["note"]

            # Invalid occurrence / context_lines rejected cleanly
            bad_occ = _parse_payload(
                await client.call_tool(
                    "gh_get_file_contents",
                    {
                        "owner": "alice",
                        "repo": "app",
                        "path": "multi.py",
                        "find_keyword": "needle_func",
                        "occurrence": 0,
                    },
                )
            )
            assert bad_occ["isError"] is True

            bad_ctx = _parse_payload(
                await client.call_tool(
                    "gh_get_file_contents",
                    {
                        "owner": "alice",
                        "repo": "app",
                        "path": "multi.py",
                        "find_keyword": "needle_func",
                        "context_lines": -1,
                    },
                )
            )
            assert bad_ctx["isError"] is True
    finally:
        github_personal.set_test_transport(None)


@pytest.mark.asyncio
async def test_change_receipt_summary_line_wording(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_PAT", "github_pat_test")
    monkeypatch.setenv("GITHUB_DEFAULT_OWNER", "alice")
    monkeypatch.setenv("GITHUB_ALLOWED_WRITE_OWNERS", "alice")

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path == "/repos/alice/app/contents/brand_new.py":
            return httpx.Response(404, json={"message": "Not Found"})
        if request.method == "GET" and path == "/repos/alice/app/contents/existing.py":
            raw = b"x = 1\n"
            return httpx.Response(
                200,
                json={
                    "path": "existing.py",
                    "sha": "old_blob_sha",
                    "size": len(raw),
                    "encoding": "base64",
                    "content": base64.b64encode(raw).decode("ascii"),
                },
            )
        if request.method == "PUT" and path.startswith("/repos/alice/app/contents/"):
            rel = path.removeprefix("/repos/alice/app/contents/")
            return httpx.Response(
                201,
                json={
                    "content": {"path": rel, "html_url": _gh_url(f"/alice/app/blob/feat/{rel}")},
                    "commit": {"sha": "1234567890abcdef"},
                },
            )
        if request.method == "GET" and path == "/repos/alice/app/git/ref/heads/feat":
            return httpx.Response(200, json={"object": {"sha": "head_sha_0"}})
        if request.method == "GET" and path == "/repos/alice/app/git/commits/head_sha_0":
            return httpx.Response(200, json={"tree": {"sha": "tree_sha_0"}})
        if request.method == "GET" and path == "/repos/alice/app/git/trees/tree_sha_0":
            return httpx.Response(
                200,
                json={
                    "truncated": False,
                    "tree": [
                        {"path": "old1.py", "type": "blob", "mode": "100644", "size": 10},
                        {"path": "old2.py", "type": "blob", "mode": "100644", "size": 10},
                    ],
                },
            )
        if request.method == "POST" and path == "/repos/alice/app/git/trees":
            return httpx.Response(201, json={"sha": "new_tree_sha"})
        if request.method == "POST" and path == "/repos/alice/app/git/commits":
            return httpx.Response(
                201, json={"sha": "fedcba9876543210", "html_url": _gh_url("/alice/app/commit/fedcba9876543210")}
            )
        if request.method == "PATCH" and path == "/repos/alice/app/git/refs/heads/feat":
            return httpx.Response(200, json={"object": {"sha": "fedcba9876543210"}})
        return httpx.Response(404, json={"message": f"Unhandled {request.method} {path}"})

    github_personal.set_test_transport(httpx.MockTransport(handler))
    try:
        async with Client(github_personal.mcp) as client:
            created = _parse_payload(
                await client.call_tool(
                    "gh_create_or_update_file",
                    {
                        "owner": "alice",
                        "repo": "app",
                        "branch": "feat",
                        "path": "brand_new.py",
                        "content": "y = 2\n",
                        "message": "create new file",
                    },
                )
            )
            assert created["change_receipt"]["action"] == "create_file"
            assert "created brand_new.py" in created["change_receipt"]["summary_line"]
            assert "updated brand_new.py" not in created["change_receipt"]["summary_line"]

            updated = _parse_payload(
                await client.call_tool(
                    "gh_create_or_update_file",
                    {
                        "owner": "alice",
                        "repo": "app",
                        "branch": "feat",
                        "path": "existing.py",
                        "content": "x = 2\n",
                        "message": "update existing file",
                    },
                )
            )
            assert updated["change_receipt"]["action"] == "update_file"
            assert "updated existing.py" in updated["change_receipt"]["summary_line"]

            deleted_only = _parse_payload(
                await client.call_tool(
                    "gh_push_multiple_files",
                    {
                        "owner": "alice",
                        "repo": "app",
                        "branch": "feat",
                        "file_paths": [],
                        "file_contents": [],
                        "delete_paths": ["old1.py", "old2.py"],
                        "message": "remove obsolete files",
                    },
                )
            )
            assert "isError" not in deleted_only
            assert deleted_only["change_receipt"]["summary_line"] == "alice/app@feat (fedcba9): deleted 2 file(s)"
            assert "updated 0" not in deleted_only["change_receipt"]["summary_line"]
    finally:
        github_personal.set_test_transport(None)


def test_sanitize_github_code_search_query_quotes_double_dash_tokens() -> None:
    fn = github_personal._sanitize_github_code_search_query
    assert fn("--card-bg") == '"--card-bg"'
    assert fn("color --card-bg --voyage-ease path:src") == 'color "--card-bg" "--voyage-ease" path:src'
    assert fn('"--card-bg"') == '"--card-bg"'
    assert fn("-path:tests foo-bar") == "-path:tests foo-bar"
    assert fn('"use --strict mode" --other') == '"use --strict mode" "--other"'


@pytest.mark.asyncio
async def test_search_code_sanitizes_double_dash_query_in_rest_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GITHUB_PAT", "github_pat_test")
    monkeypatch.setenv("GITHUB_DEFAULT_OWNER", "alice")
    seen_q: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/search/code":
            seen_q.append(request.url.params.get("q", ""))
            return httpx.Response(200, json={"total_count": 0, "items": []})
        return httpx.Response(404, json={"message": f"Unhandled {request.url.path}"})

    github_personal.set_test_transport(httpx.MockTransport(handler))
    try:
        async with Client(github_personal.mcp) as client:
            res = _parse_payload(await client.call_tool("gh_search_code", {"query": "--card-bg", "repo": "alice/app"}))
            assert "isError" not in res
            assert seen_q == ['"--card-bg" repo:alice/app']
    finally:
        github_personal.set_test_transport(None)


def test_trim_ci_post_failure_noise_preserves_errors_and_strips_cleanup() -> None:
    fn = github_personal._trim_ci_post_failure_noise

    # 1. Windows CRLF log with upload-artifact + Post job cleanup after ##[error]
    noisy = (
        "2026-12-16T12:57:32.100Z FAILED tests/navigation.spec.mjs\r\n"
        "2026-12-16T12:57:32.200Z ##[error]Process completed with exit code 1.\r\n"
        "2026-12-16T12:57:32.300Z ##[group]Run actions/upload-artifact@v4\r\n"
        + "".join(f"2026-12-16T12:57:33.{i:03d}Z Uploaded bytes {i * 1024}\r\n" for i in range(50))
        + "2026-12-16T12:57:35.000Z Post job cleanup.\r\n"
        "2026-12-16T12:57:36.000Z Cleaning up orphan processes\r\n"
    )
    trimmed = fn(noisy)
    assert "FAILED tests/navigation.spec.mjs" in trimmed
    assert "##[error]Process completed with exit code 1." in trimmed
    assert "Uploaded bytes" not in trimmed
    assert "Post job cleanup." not in trimmed
    assert "omitted 53 trailing artifact/cleanup log line(s)" in trimmed

    # 2. If upload-artifact itself fails, its ##[error] is preserved; only cleanup after it is stripped
    artifact_fail = (
        "2026-12-16T12:57:32.000Z ##[group]Run actions/upload-artifact@v4\n"
        "2026-12-16T12:57:32.500Z ##[error]Artifact upload failed: 503\n"
        "2026-12-16T12:57:33.000Z Post job cleanup.\n"
        "2026-12-16T12:57:34.000Z Cleaning up\n"
    )
    trimmed_af = fn(artifact_fail)
    assert "##[error]Artifact upload failed: 503" in trimmed_af
    assert "Post job cleanup." not in trimmed_af

    # 3. Log without ##[error] still strips Post job cleanup.
    no_error_marker = "line 1\nline 2\n2026-12-16T12:57:35.000Z Post job cleanup.\nbye\n"
    trimmed_no_err = fn(no_error_marker)
    assert "line 2" in trimmed_no_err
    assert "Post job cleanup." not in trimmed_no_err

    # 4. Plain short log without noise markers stays untouched
    plain = "step 1 ok\nAssertionError: boom\n"
    assert fn(plain) == plain


@pytest.mark.asyncio
async def test_check_ci_success_returns_compact_jobs_and_failure_trims_artifact_noise(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GITHUB_PAT", "github_pat_test")
    monkeypatch.setenv("GITHUB_DEFAULT_OWNER", "alice")

    log_requests = 0
    huge_artifact_noise = "".join(
        f"2026-12-16T12:57:33.{i:03d}Z Uploaded bytes {i * 8388608} {'x' * 60}\r\n" for i in range(250)
    )
    raw_failed_log = (
        "2026-12-16T12:57:32.100Z AssertionError: real root cause failure\r\n"
        "2026-12-16T12:57:32.200Z ##[error]Process completed with exit code 1.\r\n"
        "2026-12-16T12:57:32.300Z ##[group]Run actions/upload-artifact@v4\r\n"
        + huge_artifact_noise
        + "2026-12-16T12:57:35.000Z Post job cleanup.\r\n"
    ).encode("utf-8")

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal log_requests
        if request.url.host == "pipelines.actions.githubusercontent.com":
            return httpx.Response(200, content=raw_failed_log)
        path = request.url.path
        if request.method == "GET" and path == "/repos/alice/app/actions/runs":
            sha = request.url.params.get("head_sha")
            if sha == "ok123":
                return httpx.Response(
                    200,
                    json={
                        "total_count": 1,
                        "workflow_runs": [
                            {
                                "id": 801,
                                "name": "CI",
                                "head_branch": "main",
                                "head_sha": "ok123",
                                "status": "completed",
                                "conclusion": "success",
                                "html_url": _gh_url("/alice/app/actions/runs/801"),
                            }
                        ],
                    },
                )
            return httpx.Response(
                200,
                json={
                    "total_count": 1,
                    "workflow_runs": [
                        {
                            "id": 802,
                            "name": "CI",
                            "head_branch": "main",
                            "head_sha": "fail123",
                            "status": "completed",
                            "conclusion": "failure",
                            "html_url": _gh_url("/alice/app/actions/runs/802"),
                        }
                    ],
                },
            )
        if request.method == "GET" and path == "/repos/alice/app/actions/runs/801/jobs":
            return httpx.Response(
                200,
                json={
                    "total_count": 2,
                    "jobs": [
                        {
                            "id": 9801,
                            "name": "verify",
                            "status": "completed",
                            "conclusion": "success",
                            "html_url": _gh_url("/alice/app/actions/runs/801/job/9801"),
                            "steps": [{"number": 1, "name": "pytest", "status": "completed", "conclusion": "success"}],
                        },
                        {
                            "id": 9802,
                            "name": "release",
                            "status": "completed",
                            "conclusion": "skipped",
                            "html_url": _gh_url("/alice/app/actions/runs/801/job/9802"),
                            "steps": [],
                        },
                    ],
                },
            )
        if request.method == "GET" and path == "/repos/alice/app/actions/runs/802/jobs":
            return httpx.Response(
                200,
                json={
                    "total_count": 1,
                    "jobs": [
                        {
                            "id": 9803,
                            "name": "validate / checks",
                            "status": "completed",
                            "conclusion": "failure",
                            "html_url": _gh_url("/alice/app/actions/runs/802/job/9803"),
                            "steps": [{"number": 1, "name": "browser", "status": "completed", "conclusion": "failure"}],
                        }
                    ],
                },
            )
        if request.method == "GET" and path == "/repos/alice/app/actions/jobs/9803/logs":
            log_requests += 1
            return httpx.Response(302, headers={"Location": _log_url("/logs/9803")})
        return httpx.Response(404, json={"message": f"Unhandled {path}"})

    github_personal.set_test_transport(httpx.MockTransport(handler))
    try:
        async with Client(github_personal.mcp) as client:
            # 1) Completed success run in list/track mode still includes compact jobs (catching skipped release)
            ok_res = _parse_payload(
                await client.call_tool("gh_check_ci", {"owner": "alice", "repo": "app", "head_sha": "ok123"})
            )
            assert ok_res["overall_status"] == "success"
            assert len(ok_res["inspected_runs"]) == 1
            assert ok_res["inspected_runs"][0]["jobs"] == [
                {"name": "verify", "status": "completed", "conclusion": "success"},
                {"name": "release", "status": "completed", "conclusion": "skipped"},
            ]
            assert log_requests == 0

            # 2) Failed run with >20KB trailing artifact upload noise still surfaces real root cause in 12KB budget
            fail_res = _parse_payload(
                await client.call_tool("gh_check_ci", {"owner": "alice", "repo": "app", "head_sha": "fail123"})
            )
            assert fail_res["overall_status"] == "failure"
            tail = fail_res["inspected_runs"][0]["jobs"][0]["log_tail"]
            assert "AssertionError: real root cause failure" in tail
            assert "Uploaded bytes" not in tail
            assert log_requests == 1
    finally:
        github_personal.set_test_transport(None)


def test_parse_and_apply_unified_diff_helpers() -> None:
    """Verify unified diff parser handles multi-file ops, `---` lines inside hunks, EOF newlines, and binary guards."""
    from common.github_helpers import apply_unified_diff_hunks, parse_unified_diff

    # 1) Removing a Markdown `---` rule inside a hunk must NOT split file headers
    md_diff = (
        "diff --git a/README.md b/README.md\n"
        "--- a/README.md\n"
        "+++ b/README.md\n"
        "@@ -1,4 +1,3 @@\n"
        " # Title\n"
        "----\n"
        " \n"
        " Body\n"
    )
    ops, err = parse_unified_diff(md_diff)
    assert err is None
    assert len(ops) == 1
    assert ops[0]["action"] == "modify"
    new_md, applied, apply_err = apply_unified_diff_hunks("# Title\n---\n\nBody\n", ops[0]["hunks"], path="README.md")
    assert apply_err is None
    assert applied == 1
    assert new_md == "# Title\n\nBody\n"

    # 2) `\ No newline at end of file` preservation
    no_eol_diff = (
        "--- a/tiny.txt\n"
        "+++ b/tiny.txt\n"
        "@@ -1,2 +1,2 @@\n"
        " line1\n"
        "-old_last\n"
        "\\ No newline at end of file\n"
        "+new_last\n"
        "\\ No newline at end of file\n"
    )
    ops2, err2 = parse_unified_diff(no_eol_diff)
    assert err2 is None
    out2, applied2, apply_err2 = apply_unified_diff_hunks("line1\nold_last", ops2[0]["hunks"], path="tiny.txt")
    assert apply_err2 is None
    assert applied2 == 1
    assert out2 == "line1\nnew_last"

    # 3) Drifted line number falls back to unique exact match; ambiguous multi-match rejected
    drift_diff = "--- a/mod.py\n+++ b/mod.py\n@@ -1,2 +1,2 @@\n def target():\n-    return 1\n+    return 2\n"
    ops3, err3 = parse_unified_diff(drift_diff)
    assert err3 is None
    drifted_src = "# header\n# extra\ndef target():\n    return 1\n"
    out3, _, apply_err3 = apply_unified_diff_hunks(drifted_src, ops3[0]["hunks"], path="mod.py")
    assert apply_err3 is None
    assert "return 2" in out3

    ambiguous_src = "# header\ndef target():\n    return 1\ndef target():\n    return 1\n"
    _, _, ambig_err = apply_unified_diff_hunks(ambiguous_src, ops3[0]["hunks"], path="mod.py")
    assert ambig_err is not None
    assert "matched 2 locations" in ambig_err

    # 4) Binary patch is rejected cleanly
    bin_diff = "diff --git a/logo.png b/logo.png\nBinary files a/logo.png and b/logo.png differ\n"
    _, bin_err = parse_unified_diff(bin_diff)
    assert bin_err is not None
    assert "Binary" in bin_err


@pytest.mark.asyncio
async def test_gh_patch_files_broadcast_and_unified_diff(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify gh_patch_files single-file broadcast and atomic unified_diff (modify + create + delete + rename)."""
    monkeypatch.setenv("GITHUB_PAT", "ghp_test_token")
    monkeypatch.setenv("GITHUB_ALLOWED_WRITE_OWNERS", "alice")

    files_on_branch = {
        "app.py": b"def alpha():\r\n    return 1\r\n\r\ndef beta():\r\n    return 2\r\n",
        "legacy.py": b"OLD = True\n",
        "old_name.py": b"NAME = 'old'\n",
    }
    created_blobs: list[str] = []
    submitted_trees: list[list[dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        body = json.loads(request.content.decode("utf-8")) if request.content else {}

        if request.method == "GET" and path == "/repos/alice/demo/git/ref/heads/feat/diff":
            return httpx.Response(200, json={"object": {"sha": "base1111111111"}})
        if request.method == "GET" and path == "/repos/alice/demo/git/commits/base1111111111":
            return httpx.Response(200, json={"tree": {"sha": "tree1111111111"}})
        if request.method == "GET" and path == "/repos/alice/demo/git/trees/tree1111111111":
            return httpx.Response(
                200,
                json={
                    "truncated": False,
                    "tree": [
                        {"path": fp, "type": "blob", "mode": "100644", "sha": f"sha_{fp}"} for fp in files_on_branch
                    ],
                },
            )
        if request.method == "GET" and path.startswith("/repos/alice/demo/contents/"):
            rel = path.split("/contents/", 1)[1]
            if rel in files_on_branch:
                return httpx.Response(
                    200,
                    json={"encoding": "base64", "content": base64.b64encode(files_on_branch[rel]).decode("ascii")},
                )
            return httpx.Response(404, json={"message": "Not Found"})
        if request.method == "POST" and path == "/repos/alice/demo/git/blobs":
            created_blobs.append(body["content"])
            return httpx.Response(201, json={"sha": f"blob_{len(created_blobs)}"})
        if request.method == "POST" and path == "/repos/alice/demo/git/trees":
            submitted_trees.append(body["tree"])
            return httpx.Response(201, json={"sha": "newtree2222222"})
        if request.method == "POST" and path == "/repos/alice/demo/git/commits":
            return httpx.Response(201, json={"sha": "newcommit33333"})
        if request.method == "PATCH" and path == "/repos/alice/demo/git/refs/heads/feat/diff":
            return httpx.Response(200, json={"object": {"sha": "newcommit33333"}})
        return httpx.Response(404, json={"message": f"Unhandled {request.method} {path}"})

    github_personal.set_test_transport(httpx.MockTransport(handler))
    try:
        async with Client(github_personal.mcp) as client:
            # 1) Single-file broadcast: 1 file_paths entry + 2 old_strings + 2 new_strings
            r_bcast = _parse_payload(
                await client.call_tool(
                    "gh_patch_files",
                    {
                        "owner": "alice",
                        "repo": "demo",
                        "branch": "feat/diff",
                        "file_paths": ["app.py"],
                        "old_strings": ["return 1", "return 2"],
                        "new_strings": ["return 10", "return 20"],
                        "message": "test: single-file broadcast",
                        "dry_run": True,
                    },
                )
            )
            assert r_bcast["dry_run"] is True
            assert r_bcast["files_summary"][0]["edits_applied"] == 2
            assert "+    return 10" in r_bcast["diff_preview"]
            assert "+    return 20" in r_bcast["diff_preview"]

            # 2) Mutual exclusion guard: unified_diff + file_paths rejected
            r_mix = _parse_payload(
                await client.call_tool(
                    "gh_patch_files",
                    {
                        "owner": "alice",
                        "repo": "demo",
                        "branch": "feat/diff",
                        "file_paths": ["app.py"],
                        "old_strings": ["return 1"],
                        "new_strings": ["return 10"],
                        "unified_diff": "--- a/app.py\n+++ b/app.py\n@@ -1,2 +1,2 @@\n def alpha():\n-    return 1\n+    return 10\n",
                        "message": "bad mix",
                    },
                )
            )
            assert r_mix["isError"] is True
            assert "Cannot combine unified_diff" in r_mix["error"]

            # 3) Full atomic unified_diff: modify (preserving CRLF) + create + delete + rename
            full_diff = (
                "diff --git a/app.py b/app.py\n"
                "--- a/app.py\n"
                "+++ b/app.py\n"
                "@@ -1,5 +1,5 @@\n"
                " def alpha():\n"
                "-    return 1\n"
                "+    return 42\n"
                " \n"
                " def beta():\n"
                "     return 2\n"
                "diff --git a/new_mod.py b/new_mod.py\n"
                "new file mode 100644\n"
                "--- /dev/null\n"
                "+++ b/new_mod.py\n"
                "@@ -0,0 +1,2 @@\n"
                "+VALUE = 123\n"
                "+OK = True\n"
                "diff --git a/legacy.py b/legacy.py\n"
                "deleted file mode 100644\n"
                "--- a/legacy.py\n"
                "+++ /dev/null\n"
                "@@ -1 +0,0 @@\n"
                "-OLD = True\n"
                "diff --git a/old_name.py b/new_name.py\n"
                "similarity index 80%\n"
                "rename from old_name.py\n"
                "rename to new_name.py\n"
                "--- a/old_name.py\n"
                "+++ b/new_name.py\n"
                "@@ -1 +1 @@\n"
                "-NAME = 'old'\n"
                "+NAME = 'new'\n"
            )
            r_diff = _parse_payload(
                await client.call_tool(
                    "gh_patch_files",
                    {
                        "owner": "alice",
                        "repo": "demo",
                        "branch": "feat/diff",
                        "unified_diff": full_diff,
                        "message": "feat: apply atomic unified diff",
                    },
                )
            )
            assert r_diff.get("isError") is not True
            assert r_diff["commit_sha"] == "newcommit33333"
            actions = {item["path"]: item["action"] for item in r_diff["files_summary"]}
            assert actions["app.py"] == "modified"
            assert actions["new_mod.py"] == "created"
            assert actions["new_name.py"] == "renamed"
            assert actions["legacy.py"] == "deleted"
            assert actions["old_name.py"] == "deleted"
            # Verify CRLF was preserved on app.py blob
            assert any("return 42\r\n" in b for b in created_blobs)
            # Verify both legacy.py and old_name.py have sha=None delete entries in tree
            deleted_in_tree = {e["path"] for e in submitted_trees[-1] if e.get("sha") is None}
            assert deleted_in_tree == {"legacy.py", "old_name.py"}
    finally:
        github_personal.set_test_transport(None)


@pytest.mark.asyncio
async def test_gh_merge_pull_request_gates_and_branch_cleanup(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify gh_merge_pull_request stays BM25-hidden, enforces CI/SHA/state gates, and optionally cleans up branch."""
    monkeypatch.setenv("GITHUB_PAT", "ghp_test_token")
    monkeypatch.setenv("GITHUB_ALLOWED_WRITE_OWNERS", "alice")

    pr_state_map: dict[int, dict] = {
        10: {
            "number": 10,
            "state": "open",
            "merged": False,
            "draft": True,
            "mergeable": True,
            "mergeable_state": "clean",
            "head": {"sha": "aaa1111", "ref": "feat/draft", "repo": {"full_name": "alice/app"}},
            "base": {"ref": "main", "repo": {"default_branch": "main"}},
            "html_url": _gh_url("/alice/app/pull/10"),
        },
        11: {
            "number": 11,
            "state": "open",
            "merged": False,
            "draft": False,
            "mergeable": True,
            "mergeable_state": "clean",
            "head": {"sha": "bbb2222", "ref": "feat/ci-fail", "repo": {"full_name": "alice/app"}},
            "base": {"ref": "main", "repo": {"default_branch": "main"}},
            "html_url": _gh_url("/alice/app/pull/11"),
        },
        12: {
            "number": 12,
            "state": "open",
            "merged": False,
            "draft": False,
            "mergeable": True,
            "mergeable_state": "clean",
            "head": {"sha": "ccc3333", "ref": "feat/ship-it", "repo": {"full_name": "alice/app"}},
            "base": {"ref": "main", "repo": {"default_branch": "main"}},
            "html_url": _gh_url("/alice/app/pull/12"),
        },
    }
    runs_by_sha: dict[str, list[dict]] = {
        "bbb2222": [
            {"id": 101, "workflow_id": 1, "name": "CI", "status": "completed", "conclusion": "failure"},
        ],
        # Same workflow_id=1 had an older failure (id=201) and a newer retry success (id=202) -> must pass!
        "ccc3333": [
            {"id": 201, "workflow_id": 1, "name": "CI", "status": "completed", "conclusion": "failure"},
            {"id": 202, "workflow_id": 1, "name": "CI", "status": "completed", "conclusion": "success"},
        ],
    }
    merge_calls: list[dict] = []
    deleted_refs: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        body = json.loads(request.content.decode("utf-8")) if request.content else {}

        if request.method == "GET" and path.startswith("/repos/alice/app/pulls/"):
            num = int(path.rsplit("/", 1)[1])
            return httpx.Response(200, json=pr_state_map[num])
        if request.method == "GET" and path == "/repos/alice/app/actions/runs":
            sha = request.url.params.get("head_sha", "")
            return httpx.Response(200, json={"workflow_runs": runs_by_sha.get(sha, [])})
        if request.method == "PUT" and path == "/repos/alice/app/pulls/12/merge":
            merge_calls.append(body)
            return httpx.Response(200, json={"merged": True, "sha": "merge9999999", "message": "Merged"})
        if request.method == "DELETE" and path == "/repos/alice/app/git/refs/heads/feat/ship-it":
            deleted_refs.append(path)
            return httpx.Response(204)
        return httpx.Response(404, json={"message": f"Unhandled {request.method} {path}"})

    github_personal.set_test_transport(httpx.MockTransport(handler))
    try:
        async with Client(github_personal.mcp) as client:
            # 1) Must stay hidden from pinned list_tools (exposed count remains 15)
            visible = {t.name for t in await client.list_tools()}
            assert "gh_merge_pull_request" not in visible

            # 2) Owner write guard fail-closed
            r_owner = _parse_payload(
                await client.call_tool(
                    "call_tool",
                    {
                        "name": "gh_merge_pull_request",
                        "arguments": {"owner": "other", "repo": "app", "pull_number": 12},
                    },
                )
            )
            assert r_owner["isError"] is True
            assert "GITHUB_ALLOWED_WRITE_OWNERS" in r_owner["error"]

            # 3) Draft PR refused
            r_draft = _parse_payload(
                await client.call_tool(
                    "call_tool",
                    {
                        "name": "gh_merge_pull_request",
                        "arguments": {"owner": "alice", "repo": "app", "pull_number": 10},
                    },
                )
            )
            assert r_draft["isError"] is True
            assert "draft" in r_draft["error"].lower()

            # 4) Head SHA mismatch refused
            r_sha = _parse_payload(
                await client.call_tool(
                    "call_tool",
                    {
                        "name": "gh_merge_pull_request",
                        "arguments": {
                            "owner": "alice",
                            "repo": "app",
                            "pull_number": 12,
                            "expected_head_sha": "wrongsha",
                        },
                    },
                )
            )
            assert r_sha["isError"] is True
            assert "head SHA mismatch" in r_sha["error"]

            # 5) CI failure blocks merge when require_ci_success=True (default)
            r_ci_fail = _parse_payload(
                await client.call_tool(
                    "call_tool",
                    {
                        "name": "gh_merge_pull_request",
                        "arguments": {"owner": "alice", "repo": "app", "pull_number": 11},
                    },
                )
            )
            assert r_ci_fail["isError"] is True
            assert "require_ci_success" in r_ci_fail["error"]
            assert len(r_ci_fail["blocking_runs"]) == 1
            assert merge_calls == []

            # 6) Latest retry passed -> squash merge succeeds & deletes feature branch
            r_ok = _parse_payload(
                await client.call_tool(
                    "call_tool",
                    {
                        "name": "gh_merge_pull_request",
                        "arguments": {
                            "owner": "alice",
                            "repo": "app",
                            "pull_number": 12,
                            "expected_head_sha": "ccc3333",
                            "merge_method": "squash",
                            "delete_branch": True,
                        },
                    },
                )
            )
            assert r_ok.get("isError") is not True
            assert r_ok["merged"] is True
            assert r_ok["merge_commit_sha"] == "merge9999999"
            assert r_ok["ci_status"] == "passed"
            assert r_ok["checked_workflows"] == 1
            assert r_ok["branch_deleted"] is True
            assert r_ok["change_receipt"]["action"] == "merge_pull_request"
            assert merge_calls == [{"merge_method": "squash", "sha": "ccc3333"}]
            assert deleted_refs == ["/repos/alice/app/git/refs/heads/feat/ship-it"]
    finally:
        github_personal.set_test_transport(None)
