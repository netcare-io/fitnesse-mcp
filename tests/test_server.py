# Copyright (c) 2026 netcare GmbH. All rights reserved.
# SPDX-License-Identifier: MIT
"""
Behavioural tests for server.py.

Run with:  pytest tests/test_server.py -v
"""
import base64
import json
import importlib
import os
from unittest.mock import patch
from urllib.error import HTTPError

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

import server as my_server

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

class _FakeResponse:
    """Minimal urllib response stub."""
    status = 200

    def __init__(self, body: bytes = b'{"ok":true}', content_type: str = "application/json", chunk: int | None = None):
        self._body = body
        self._ct = content_type
        self._chunk = chunk  # at most this many bytes per read, as http.client may return

    @property
    def headers(self):
        ct = self._ct
        return type("H", (), {"get": lambda self, k, d="": ct})()

    def read(self, n: int) -> bytes:
        n = min(n, self._chunk or n)
        data, self._body = self._body[:n], self._body[n:]
        return data

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass


def _patch_urlopen(body: bytes = b'{"ok":true}', content_type: str = "application/json"):
    """Every request gets a fresh response with this body."""
    return patch("urllib.request.urlopen", side_effect=lambda *a, **k: _FakeResponse(body, content_type))


# ---------------------------------------------------------------------------
# Tool list and schema
# ---------------------------------------------------------------------------

@pytest.fixture
def clean_env():
    """Reload the server with every opt-in gate closed, whatever the ambient env."""
    gates = ("FITNESSE_FILES_ROOT", "FITNESSE_ALLOW_SHUTDOWN", "FITNESSE_TOOLSETS")
    previous = {k: os.environ.pop(k, None) for k in gates}
    os.environ["FITNESSE_TOOLSETS"] = "all"
    try:
        importlib.reload(my_server)
        yield
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        importlib.reload(my_server)


@pytest.mark.asyncio
async def test_tool_count_full(clean_env):
    async with Client(my_server.mcp) as c:
        tools = await c.list_tools()
    assert len(tools) == 20
    assert "fitnesse_search" in {t.name for t in tools}


@pytest.mark.asyncio
async def test_timeout_not_in_schema():
    async with Client(my_server.mcp) as c:
        tools = await c.list_tools()
    exposed = [t for t in tools if "timeout_seconds" in (getattr(t, "input_schema", {}).get("properties") or {})]
    assert exposed == [], f"timeout_seconds exposed on: {[t.name for t in exposed]}"


@pytest.mark.asyncio
async def test_page_path_description_in_schema():
    async with Client(my_server.mcp) as c:
        tools = await c.list_tools()
    get_page = next(t for t in tools if t.name == "fitnesse_get_page_data")
    schema = getattr(get_page, "input_schema", {})
    desc = schema["properties"]["page_path"]["description"]
    assert "FrontPage" in desc
    assert "No leading slash" in desc


# ---------------------------------------------------------------------------
# Read tool end-to-end
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_read_tool_returns_ok():
    with _patch_urlopen():
        async with Client(my_server.mcp) as c:
            result = await c.call_tool("fitnesse_get_page_data", {"page_path": "FrontPage"})
    assert result.data["ok"] is True
    assert "FrontPage" in result.data["url"]


@pytest.mark.asyncio
async def test_body_read_to_the_end_when_reads_come_short():
    body = b'{"ok": true, "items": [' + b",".join(b'"%d"' % i for i in range(200)) + b"]}"
    with patch("urllib.request.urlopen", side_effect=lambda *a, **k: _FakeResponse(body, chunk=7)):
        async with Client(my_server.mcp) as c:
            result = await c.call_tool("fitnesse_get_page_data", {"page_path": "FrontPage"})
    body_out = result.data["body"]
    assert (json.loads(body_out) if isinstance(body_out, str) else body_out)["items"][-1] == "199"
    assert result.data["truncated"] is False


class _CutResponse(_FakeResponse):
    """Announces the whole body in Content-Length but ends after `cut` bytes."""

    def __init__(self, body: bytes, cut: int):
        super().__init__(body[:cut])
        self._length = str(len(body))

    @property
    def headers(self):
        length, ct = self._length, self._ct
        return type("H", (), {"get": lambda self, k, d="": length if k == "Content-Length" else ct})()


@pytest.mark.asyncio
async def test_answer_that_ends_early_is_fetched_again_for_get_only():
    body = b'{"ok": true, "pad": "' + b"x" * 300 + b'"}'
    answers = iter([_CutResponse(body, 50), _FakeResponse(body)])
    with patch("urllib.request.urlopen", side_effect=lambda *a, **k: next(answers)) as urlopen:
        result = my_server._request("GET", "FrontPage")
    assert result["ok"] is True and result["body"]["ok"] is True and urlopen.call_count == 2

    with patch("urllib.request.urlopen", side_effect=lambda *a, **k: _CutResponse(body, 50)) as urlopen:
        result = my_server._request("GET", "FrontPage")
    assert result["ok"] is False and urlopen.call_count == 3
    assert result["error"] == f"FitNesse closed the connection after 50 of {len(body)} bytes; tried 3 times"

    with patch("urllib.request.urlopen", side_effect=lambda *a, **k: _CutResponse(body, 50)) as urlopen:
        result = my_server._request("POST", "FrontPage", body="x")
    assert result["ok"] is False and urlopen.call_count == 1 and "may have taken effect" in result["error"]


def test_get_that_runs_tests_is_never_repeated():
    body = b'{"ok": true, "pad": "' + b"x" * 300 + b'"}'
    for responder in ("suite", "test", "deletePage", "purgeHistory"):
        with patch("urllib.request.urlopen", side_effect=lambda *a, **k: _CutResponse(body, 50)) as urlopen:
            result = my_server._request("GET", "S", params={"responder": responder, "format": "xml"})
        assert urlopen.call_count == 1, responder
        assert "may have taken effect" in result["error"] and "fitnesse_get_page_history" in result["error"]
    with patch("urllib.request.urlopen", side_effect=lambda *a, **k: _CutResponse(body, 50)) as urlopen:
        my_server._request("GET", "S", [("responder", "names"), ("format", "json")])
    assert urlopen.call_count == 3  # params as a list of pairs, a responder that only reads


def test_connection_closed_before_the_status_line():
    import http.client
    with patch("urllib.request.urlopen", side_effect=http.client.BadStatusLine("")) as urlopen:
        result = my_server._request("GET", "S", params={"responder": "suite"})
    assert urlopen.call_count == 1 and result["ok"] is False
    assert result["error"].startswith("FitNesse closed the connection without a complete answer (BadStatusLine)")
    with patch("urllib.request.urlopen", side_effect=ConnectionResetError("reset")) as urlopen:
        result = my_server._request_bytes("GET", "S", params={"responder": "pageHistory"})
    assert urlopen.call_count == 3 and "(ConnectionResetError: reset); tried 3 times" in result["error"]


@pytest.mark.asyncio
async def test_timeout_resolved_to_float():
    """Depends injection must resolve timeout to a float before urlopen is called."""
    captured = {}

    def spy(*_, timeout=None):
        captured["timeout"] = timeout
        return _FakeResponse()

    with patch("urllib.request.urlopen", side_effect=spy):
        async with Client(my_server.mcp) as c:
            await c.call_tool("fitnesse_get_page_data", {"page_path": "FrontPage"})

    assert isinstance(captured["timeout"], float), f"expected float, got {type(captured['timeout'])}"
    assert captured["timeout"] == 30.0


@pytest.mark.parametrize("tool", ["fitnesse_run_test", "fitnesse_run_suite"])
@pytest.mark.parametrize("configured", [120.0, 14400.0, None])
@pytest.mark.asyncio
async def test_run_timeout_configurable(tool, configured):
    """FITNESSE_RUN_TIMEOUT_SECONDS sets the run tools' timeout; None disables it."""
    captured = {}

    def spy(*_, timeout="unset"):
        captured["timeout"] = timeout
        return _FakeResponse()

    with (
        patch.object(my_server, "RUN_TIMEOUT_SECONDS", configured),
        patch("urllib.request.urlopen", side_effect=spy),
    ):
        async with Client(my_server.mcp) as c:
            await c.call_tool(tool, {"page_path": "FrontPage"})

    assert captured["timeout"] == configured


@pytest.mark.parametrize("tool", ["fitnesse_run_test", "fitnesse_run_suite"])
@pytest.mark.asyncio
async def test_run_flags_forwarded(tool):
    captured = {}

    def spy(req, timeout=None):
        captured["url"] = req.full_url
        return _FakeResponse()

    with patch("urllib.request.urlopen", side_effect=spy):
        async with Client(my_server.mcp) as c:
            await c.call_tool(
                tool,
                {"page_path": "FrontPage", "debug": True, "nochunk": True},
            )
            # remote_debug is gone: it makes the test process wait for a Java debugger to attach
            with pytest.raises(ToolError, match="remote_debug"):
                await c.call_tool(tool, {"page_path": "FrontPage", "remote_debug": True})

    query = captured["url"].split("?", 1)[1].split("&")
    assert {"debug", "nochunk"} <= set(query)


# ---------------------------------------------------------------------------
# Security: path validation
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_query_injection_rejected():
    async with Client(my_server.mcp) as c:
        with pytest.raises(ToolError, match="Invalid path"):
            await c.call_tool("fitnesse_get_page_data", {"page_path": "FrontPage?responder=deletePage"})


@pytest.mark.asyncio
async def test_path_traversal_rejected():
    async with Client(my_server.mcp) as c:
        with pytest.raises(ToolError, match="Invalid path"):
            await c.call_tool("fitnesse_get_page_data", {"page_path": "../../etc/passwd"})


@pytest.mark.asyncio
async def test_reserved_param_injection_rejected():
    async with Client(my_server.mcp) as c:
        with pytest.raises(ToolError, match="Reserved query parameters"):
            await c.call_tool(
                "fitnesse_run_test",
                {"page_path": "FrontPage", "variables": {"responder": "deletePage"}},
            )


# ---------------------------------------------------------------------------
# Security: files section confinement
# ---------------------------------------------------------------------------

@pytest.fixture
def files_env():
    """Reload the server with every files tool registered.

    FITNESSE_FILES_ROOT names the resource root on the *remote* FitNesse
    instance ("files"); neither download nor upload touches local disk.
    """
    gates = ("FITNESSE_FILES_ROOT", "FITNESSE_ALLOW_SHUTDOWN", "FITNESSE_TOOLSETS")
    previous = {k: os.environ.pop(k, None) for k in gates}
    os.environ["FITNESSE_FILES_ROOT"] = "files"
    os.environ["FITNESSE_TOOLSETS"] = "all,complete"
    try:
        importlib.reload(my_server)
        yield
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        importlib.reload(my_server)


@pytest.mark.parametrize("files_path", ["FrontPage", "", "/", "files/../FrontPage", "notfiles"])
@pytest.mark.asyncio
async def test_files_path_outside_section_rejected(files_env, files_path):
    async with Client(my_server.mcp) as c:
        with pytest.raises(ToolError, match="must stay below"):
            await c.call_tool("fitnesse_list_files", {"files_path": files_path})


@pytest.mark.parametrize(
    "tool,args",
    [
        ("fitnesse_create_dir", {"files_path": "FrontPage", "dirname": "d"}),
        ("fitnesse_delete_file", {"files_path": "FrontPage", "filename": "f.txt"}),
        ("fitnesse_download_file", {"files_path": "FrontPage", "filename": "f.txt"}),
        ("fitnesse_rename_file", {"files_path": "FrontPage", "filename": "f.txt", "new_name": "g.txt"}),
        ("fitnesse_upload_file", {"files_path": "FrontPage", "filename": "f.txt", "content": "x"}),
    ],
)
@pytest.mark.asyncio
async def test_every_files_tool_confined_to_section(files_env, tool, args):
    async with Client(my_server.mcp) as c:
        with pytest.raises(ToolError, match="must stay below"):
            await c.call_tool(tool, args)


@pytest.mark.parametrize("filename", ["../f.txt", "sub/f.txt", "..", "", 'a"b'])
@pytest.mark.asyncio
async def test_filename_must_be_plain_name(files_env, filename):
    async with Client(my_server.mcp) as c:
        with pytest.raises(ToolError, match="plain name without separators"):
            await c.call_tool(
                "fitnesse_delete_file", {"files_path": "files", "filename": filename}
            )


@pytest.mark.asyncio
async def test_files_path_inside_section_allowed(files_env):
    with _patch_urlopen():
        async with Client(my_server.mcp) as c:
            result = await c.call_tool("fitnesse_list_files", {"files_path": "/files/images/"})
    assert result.data["ok"] is True
    assert result.data["url"].endswith("/files/images?responder=files&format=json")


@pytest.mark.asyncio
async def test_files_root_is_configurable_per_instance(files_env):
    """FITNESSE_FILES_ROOT names the root segment on THIS FitNesse instance,
    which can differ from the FitNesse default of 'files'."""
    os.environ["FITNESSE_FILES_ROOT"] = "assets"
    importlib.reload(my_server)
    async with Client(my_server.mcp) as c:
        with pytest.raises(ToolError, match="must stay below 'assets/'"):
            await c.call_tool("fitnesse_list_files", {"files_path": "files/images"})
        with _patch_urlopen():
            result = await c.call_tool("fitnesse_list_files", {"files_path": "assets/images"})
    assert result.data["ok"] is True


@pytest.mark.parametrize(
    "tool",
    ["fitnesse_list_files", "fitnesse_create_dir", "fitnesse_upload_file", "fitnesse_download_file", "fitnesse_delete_file", "fitnesse_rename_file"],
)
@pytest.mark.asyncio
async def test_files_tools_hidden_without_files_root(tool):
    previous = os.environ.pop("FITNESSE_FILES_ROOT", None)
    try:
        importlib.reload(my_server)
        async with Client(my_server.mcp) as c:
            tools = {t.name for t in await c.list_tools()}
        assert tool not in tools
        assert "fitnesse_delete_page" in tools
    finally:
        if previous is not None:
            os.environ["FITNESSE_FILES_ROOT"] = previous
        importlib.reload(my_server)


@pytest.mark.asyncio
async def test_rename_file_needs_only_files_root():
    """fitnesse_rename_file must not require the complete toolset."""
    gates = ("FITNESSE_FILES_ROOT", "FITNESSE_TOOLSETS")
    previous = {k: os.environ.pop(k, None) for k in gates}
    os.environ["FITNESSE_FILES_ROOT"] = "files"
    os.environ["FITNESSE_TOOLSETS"] = "all"
    try:
        importlib.reload(my_server)
        async with Client(my_server.mcp) as c:
            tools = {t.name for t in await c.list_tools()}
        assert "fitnesse_rename_file" in tools
        assert "fitnesse_get_page" not in tools  # a genuine complete-toolset tool
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        importlib.reload(my_server)


@pytest.mark.asyncio
async def test_download_html_file_returns_text_content(files_env):
    html = b"<html><body>hi</body></html>"
    with _patch_urlopen(body=html, content_type="text/html"):
        async with Client(my_server.mcp) as c:
            result = await c.call_tool(
                "fitnesse_download_file",
                {"files_path": "files", "filename": "page.html"},
            )
    assert result.data["ok"] is True
    assert result.data["content_type"] == "text/html"
    assert result.data["bytes"] == len(html)
    [block] = result.content
    assert block.resource.text == html.decode()


@pytest.mark.asyncio
async def test_download_image_file_returns_image_content(files_env):
    png = b"\x89PNG\r\n\x1a\n" + b"0" * 16
    with _patch_urlopen(body=png, content_type="image/png"):
        async with Client(my_server.mcp) as c:
            result = await c.call_tool(
                "fitnesse_download_file",
                {"files_path": "files", "filename": "shot.png"},
            )
    assert result.data["ok"] is True
    [block] = result.content
    assert block.type == "image"
    assert block.mime_type == "image/png"
    assert base64.b64decode(block.data) == png


@pytest.mark.asyncio
async def test_download_file_exceeding_transfer_limit_rejected(files_env, monkeypatch):
    monkeypatch.setattr(my_server, "MAX_TRANSFER_BYTES", 4)
    with _patch_urlopen(body=b"toolong", content_type="text/plain"):
        async with Client(my_server.mcp) as c:
            result = await c.call_tool(
                "fitnesse_download_file",
                {"files_path": "files", "filename": "big.txt"},
            )
    assert result.data["ok"] is False
    assert "transfer limit" in result.data["error"]


@pytest.mark.asyncio
async def test_upload_file_with_text_content(files_env):
    with _patch_urlopen():
        async with Client(my_server.mcp) as c:
            result = await c.call_tool(
                "fitnesse_upload_file",
                {"files_path": "files", "filename": "note.html", "content": "<p>hi</p>"},
            )
    assert result.data["ok"] is True


@pytest.mark.asyncio
async def test_upload_file_with_base64_content(files_env):
    payload = b"\x89PNG\r\n\x1a\n"
    with _patch_urlopen():
        async with Client(my_server.mcp) as c:
            result = await c.call_tool(
                "fitnesse_upload_file",
                {
                    "files_path": "files",
                    "filename": "shot.png",
                    "content_base64": base64.b64encode(payload).decode(),
                },
            )
    assert result.data["ok"] is True


@pytest.mark.asyncio
async def test_upload_file_requires_exactly_one_content_source(files_env):
    async with Client(my_server.mcp) as c:
        with pytest.raises(ToolError, match="exactly one of content or content_base64"):
            await c.call_tool(
                "fitnesse_upload_file", {"files_path": "files", "filename": "note.txt"}
            )
        with pytest.raises(ToolError, match="exactly one of content or content_base64"):
            await c.call_tool(
                "fitnesse_upload_file",
                {
                    "files_path": "files",
                    "filename": "note.txt",
                    "content": "a",
                    "content_base64": "YQ==",
                },
            )


@pytest.mark.asyncio
async def test_upload_file_rejects_invalid_base64(files_env):
    async with Client(my_server.mcp) as c:
        with pytest.raises(ToolError, match="not valid base64"):
            await c.call_tool(
                "fitnesse_upload_file",
                {"files_path": "files", "filename": "note.txt", "content_base64": "not-valid-base64!!"},
            )


@pytest.mark.asyncio
async def test_upload_file_exceeding_transfer_limit_rejected(files_env, monkeypatch):
    monkeypatch.setattr(my_server, "MAX_TRANSFER_BYTES", 4)
    async with Client(my_server.mcp) as c:
        result = await c.call_tool(
            "fitnesse_upload_file",
            {"files_path": "files", "filename": "big.txt", "content": "toolong"},
        )
    assert result.data["ok"] is False
    assert "limit is 4" in result.data["error"]


# ---------------------------------------------------------------------------
# FITNESSE_TOOLSETS
# ---------------------------------------------------------------------------

_TOOLSET_GATES = (
    "FITNESSE_TOOLSETS", "FITNESSE_FILES_ROOT",
    "FITNESSE_ALLOW_SHUTDOWN", "FITNESSE_ALLOW_ACCOUNT_ADMIN", "FITNESSE_ALLOW_ADOPT",
)
_OTHER_GATES_OPEN = {
    "FITNESSE_FILES_ROOT": "files", "FITNESSE_ALLOW_SHUTDOWN": "1",
    "FITNESSE_ALLOW_ACCOUNT_ADMIN": "1",
}


@pytest.fixture
def toolsets_env():
    """Reload the server with every other gate open and the given FITNESSE_TOOLSETS."""
    previous = {k: os.environ.pop(k, None) for k in _TOOLSET_GATES}

    async def load(toolsets: str | None) -> set[str]:
        for key in _TOOLSET_GATES:
            os.environ.pop(key, None)
        os.environ.update(_OTHER_GATES_OPEN)
        if toolsets is not None:
            os.environ["FITNESSE_TOOLSETS"] = toolsets
        importlib.reload(my_server)
        async with Client(my_server.mcp) as c:
            return {t.name for t in await c.list_tools()}

    try:
        yield load
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        importlib.reload(my_server)


def _modes_of(tool) -> set[str]:
    return {
        mode
        for mode in my_server.MODES
        if tool.tags & my_server.MODE_TAGS[mode] or tool.name in my_server.MODE_NAMES[mode]
    }


@pytest.mark.asyncio
async def test_every_tool_needs_exactly_one_mode(toolsets_env):
    await toolsets_env("all,debug,complete")
    tools = await my_server.mcp.list_tools()
    assert len(tools) == 62
    assert {t.name: _modes_of(t) for t in tools if len(_modes_of(t)) != 1} == {}
    debug = {t.name: _modes_of(t).pop() for t in tools if "debug" in t.tags}
    assert debug == {
        "fitnesse_debug_status": "read", "fitnesse_debug_page_tables": "read", "fitnesse_debug_read_link": "read", "fitnesse_debug_steps": "read",
        "fitnesse_debug_inspect": "read", "fitnesse_table_source": "read",
        "fitnesse_debug_defined_action_source": "read",
        "fitnesse_table_edit": "write", "fitnesse_table_edit_text": "write",
        "fitnesse_debug_start": "test", "fitnesse_debug_run_wiki": "test",
        "fitnesse_debug_run_page": "test", "fitnesse_debug_end": "test",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "toolsets",
    ["read", "write", "test", "read,test", "read,write", "write,test", "read,debug", "test,debug",
     "write,debug", "read,complete", "read,test,debug,complete", "read,write,test"],
)
async def test_toolsets_show_exactly_the_matching_tools(toolsets_env, toolsets):
    everything = await toolsets_env("all,debug,complete")
    tools = {t.name: t for t in await my_server.mcp.list_tools()}
    complete_only = everything - await toolsets_env("read,write,test,debug")
    visible = await toolsets_env(toolsets)
    chosen = set(toolsets.split(","))
    expected = {
        name for name in everything
        if _modes_of(tools[name]) <= chosen
        and ("debug" in chosen or "debug" not in tools[name].tags)
        and ("complete" in chosen or name not in complete_only)
    }
    assert visible == expected


@pytest.mark.asyncio
async def test_toolsets_examples(toolsets_env):
    read = await toolsets_env("read")
    assert {"fitnesse_get_page_data", "fitnesse_search"} <= read
    assert not {"fitnesse_save_page_content", "fitnesse_run_suite", "fitnesse_stop_test"} & read
    assert not any("debug" in n or "table" in n for n in read)
    assert "fitnesse_get_raw" not in read
    assert "fitnesse_get_raw" in await toolsets_env("read,complete")
    debug_read = await toolsets_env("read,debug")
    assert {"fitnesse_debug_status", "fitnesse_debug_inspect", "fitnesse_table_source"} <= debug_read
    assert not {"fitnesse_debug_start", "fitnesse_table_edit", "fitnesse_run_test"} & debug_read
    debug_test = await toolsets_env("test,debug")
    assert {"fitnesse_debug_start", "fitnesse_debug_run_wiki", "fitnesse_run_suite"} <= debug_test
    assert not {"fitnesse_debug_status", "fitnesse_table_source"} & debug_test
    write = await toolsets_env("read,write")
    assert {"fitnesse_shutdown", "fitnesse_save_account"} <= write
    assert not {"fitnesse_table_edit", "fitnesse_run_test"} & write
    assert "fitnesse_table_edit" in await toolsets_env("write,debug")


@pytest.mark.asyncio
async def test_toolsets_default_all_and_spelling(toolsets_env):
    default = await toolsets_env("read,write,test,debug")
    assert default == await toolsets_env(" Read , WRITE,test,DEBUG ")
    assert len(default) == 41  # 62 minus the 21 complete tools
    assert await toolsets_env("all,debug") == default  # all leaves the areas out
    assert await toolsets_env("read,all,debug") == default
    assert len(await toolsets_env("all")) == 28  # minus 21 complete and 13 debug tools
    assert len(await toolsets_env("all,debug,complete")) == 62
    assert len(await toolsets_env("read,write,test,debug,complete")) == 62
    assert len(await toolsets_env("read,write,test,complete")) == 49  # minus 13 debug tools


@pytest.mark.parametrize("value", [None, "", "  "])
def test_toolsets_required(monkeypatch, value):
    if value is None:
        monkeypatch.delenv("FITNESSE_TOOLSETS", raising=False)
    else:
        monkeypatch.setenv("FITNESSE_TOOLSETS", value)
    with pytest.raises(RuntimeError, match="FITNESSE_TOOLSETS is required"):
        my_server._toolsets_from_env()


@pytest.mark.parametrize("value", ["readonly", "read,admin", ",", "read;write", "everything"])
def test_toolsets_reject_unknown_values(monkeypatch, value):
    monkeypatch.setenv("FITNESSE_TOOLSETS", value)
    with pytest.raises(RuntimeError, match="FITNESSE_TOOLSETS="):
        my_server._toolsets_from_env()


@pytest.mark.parametrize("value", ["debug", "complete", "debug,complete"])
def test_toolsets_reject_area_without_mode(monkeypatch, value):
    monkeypatch.setenv("FITNESSE_TOOLSETS", value)
    with pytest.raises(RuntimeError, match="need at least one of read, write, test"):
        my_server._toolsets_from_env()


# ---------------------------------------------------------------------------
# Shutdown gate
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_shutdown_hidden_by_default():
    async with Client(my_server.mcp) as c:
        tools = {t.name for t in await c.list_tools()}
    assert "fitnesse_shutdown" not in tools


@pytest.mark.asyncio
async def test_shutdown_exposed_when_flagged():
    os.environ["FITNESSE_ALLOW_SHUTDOWN"] = "1"
    try:
        importlib.reload(my_server)
        async with Client(my_server.mcp) as c:
            tools = {t.name for t in await c.list_tools()}
        assert "fitnesse_shutdown" in tools
    finally:
        del os.environ["FITNESSE_ALLOW_SHUTDOWN"]
        importlib.reload(my_server)


# ---------------------------------------------------------------------------
# Complete toolset gate
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_complete_toolset_hidden_by_default():
    async with Client(my_server.mcp) as c:
        tools = {t.name for t in await c.list_tools()}
    assert "fitnesse_get_page" not in tools
    assert "fitnesse_get_raw" not in tools
    assert not {"fitnesse_get_rss", "fitnesse_import_pages", "fitnesse_import_and_view",
                "fitnesse_manage_symlink", "fitnesse_purge_history"} & tools


@pytest.mark.asyncio
async def test_complete_toolset_exposed_when_flagged(clean_env):
    os.environ["FITNESSE_TOOLSETS"] = "all,complete"
    importlib.reload(my_server)
    async with Client(my_server.mcp) as c:
        tools = await c.list_tools()
    names = {t.name for t in tools}
    assert "fitnesse_get_page" in names
    assert "fitnesse_get_raw" in names
    assert "fitnesse_publish" in names
    assert {"fitnesse_get_rss", "fitnesse_import_pages", "fitnesse_import_and_view",
            "fitnesse_manage_symlink", "fitnesse_purge_history"} <= names
    assert len(tools) == 41


@pytest.mark.asyncio
async def test_files_root_adds_files_tools(files_env):
    """FITNESSE_FILES_ROOT plus the complete toolset exposes all six files tools."""
    async with Client(my_server.mcp) as c:
        tools = await c.list_tools()
    names = {t.name for t in tools}
    assert {
        "fitnesse_list_files",
        "fitnesse_download_file",
        "fitnesse_upload_file",
        "fitnesse_delete_file",
        "fitnesse_rename_file",
        "fitnesse_create_dir",
    } <= names
    assert len(tools) == 47


# ---------------------------------------------------------------------------
# Page history executionLog filtering
# ---------------------------------------------------------------------------

_HISTORY_XML = (
    b"<?xml version='1.0' encoding='utf-8'?><suiteResults><executionLog>"
    b"<testSystem>slim</testSystem><command>java -jar x</command><exitCode>0</exitCode>"
    b"<stdOut>lots of output</stdOut><stdErr>warn</stdErr></executionLog>"
    b"<finalCounts><right>1</right></finalCounts></suiteResults>"
)


@pytest.mark.asyncio
async def test_page_history_strips_execution_log_by_default():
    with _patch_urlopen(body=_HISTORY_XML, content_type="text/xml"):
        async with Client(my_server.mcp) as c:
            result = await c.call_tool("fitnesse_get_page_history", {"page_path": "SuiteA", "raw": True})
    body = result.data["body"]
    assert "<testSystem>slim</testSystem>" in body
    assert "<exitCode>0</exitCode>" in body
    assert "<finalCounts>" in body
    for tag in ("command", "stdOut", "stdErr"):
        assert f"<{tag}>" not in body


@pytest.mark.asyncio
async def test_page_history_include_flags_keep_elements():
    with _patch_urlopen(body=_HISTORY_XML, content_type="text/xml"):
        async with Client(my_server.mcp) as c:
            result = await c.call_tool(
                "fitnesse_get_page_history",
                {"page_path": "SuiteA", "include_stdout": True, "include_stderr": True, "raw": True},
            )
    body = result.data["body"]
    assert "<stdOut>lots of output</stdOut>" in body
    assert "<stdErr>warn</stdErr>" in body
    assert "<command>" not in body


@pytest.mark.asyncio
async def test_page_history_non_xml_passed_through(monkeypatch):
    monkeypatch.setattr(my_server, "MAX_BYTES", 5)
    with _patch_urlopen(body=b"<html>not xml", content_type="text/html"):
        async with Client(my_server.mcp) as c:
            result = await c.call_tool("fitnesse_get_page_history", {"page_path": "SuiteA"})
    assert result.data["body"] == "<html"
    assert result.data["truncated"] is True


@pytest.mark.asyncio
async def test_page_history_logs_when_truncated(monkeypatch, caplog):
    monkeypatch.setattr(my_server, "MAX_BYTES", 20)
    with _patch_urlopen(body=_HISTORY_XML, content_type="text/xml"):
        async with Client(my_server.mcp) as c:
            result = await c.call_tool("fitnesse_get_page_history", {"page_path": "SuiteA", "raw": True})
    assert result.data["truncated"] is True
    assert "FITNESSE_MAX_RESPONSE_BYTES=20" in caplog.text


_RUNS_XML = (
    b"<?xml version='1.0'?><PageHistory><Page><Name>S.T</Name>"
    b"<TestResult><Date>Fri Nov 06 22:59:35 GMT 2026</Date>"
    b"<ResultLink>S.T?pageHistory&amp;resultDate=20261106225935&amp;format=xml</ResultLink>"
    b"<Pass>3</Pass><Fail>1</Fail></TestResult></Page></PageHistory>"
)
_SUITE_RUN_XML = (
    b"<?xml version='1.0'?><suiteResults><rootPath>S</rootPath><date>2026-11-06T22:59:35Z</date>"
    b"<pageHistoryReference><name>S.A</name><pageHistoryLink>S.A?pageHistory&amp;resultDate=20261106225946</pageHistoryLink>"
    b"<counts><right>9</right><wrong>3</wrong><ignores>0</ignores><exceptions>2</exceptions></counts>"
    b"<runTimeInMillis>16011</runTimeInMillis></pageHistoryReference>"
    b"<pageHistoryReference><name>S.B</name><pageHistoryLink>S.B?pageHistory&amp;resultDate=20261106230022</pageHistoryLink>"
    b"<counts><right>11</right><wrong>0</wrong><ignores>0</ignores><exceptions>0</exceptions></counts>"
    b"<runTimeInMillis>4061</runTimeInMillis></pageHistoryReference>"
    b"<executionLog><command>java</command><exitCode>1</exitCode><stdOut>out</stdOut><stdErr></stdErr></executionLog>"
    b"<finalCounts><right>1</right><wrong>1</wrong><ignores>0</ignores><exceptions>0</exceptions></finalCounts></suiteResults>"
)
_TEST_RUN_XML = (
    b"<?xml version='1.0'?><testResults><rootPath>S.A</rootPath><result>"
    b"<counts><right>1</right><wrong>1</wrong><ignores>0</ignores><exceptions>0</exceptions></counts>"
    b"<date>2026-11-06T23:00:26Z</date><runTimeInMillis>22914</runTimeInMillis><content>"
    b"&lt;table&gt;&lt;tr&gt;&lt;td class=\"pass\"&gt;open&lt;/td&gt;&lt;/tr&gt;&lt;/table&gt;"
    b"&lt;table&gt;&lt;tr&gt;&lt;td&gt;url&lt;/td&gt;&lt;td class=\"fail\"&gt;x expected&lt;/td&gt;&lt;/tr&gt;&lt;/table&gt;"
    b"</content><relativePageName>A</relativePageName></result>"
    b"<executionLog><exitCode>0</exitCode></executionLog></testResults>"
)


async def _history(body, **args):
    with _patch_urlopen(body=body, content_type="text/xml"):
        async with Client(my_server.mcp) as c:
            return (await c.call_tool("fitnesse_get_page_history", {"page_path": "S", **args})).data


@pytest.mark.asyncio
async def test_page_history_condensed_by_default():
    data = await _history(_RUNS_XML)
    assert "body" not in data
    assert data["runs"] == [{"page": "S.T", "date": "Fri Nov 06 22:59:35 GMT 2026",
                             "result_date": "20261106225935", "pass": 3, "fail": 1}]

    data = await _history(_SUITE_RUN_XML, result_date="latest")
    assert data["failed_pages"] == ["S.A"] and data["exit_code"] == 1
    assert data["pages"][0] == {"page": "S.A", "outcome": "error", "result_date": "20261106225946",
                                "counts": {"right": 9, "wrong": 3, "ignores": 0, "exceptions": 2}, "run_time_ms": 16011}
    assert data["pages"][1]["outcome"] == "pass" and data["final_counts"]["wrong"] == 1
    assert "stdout" not in data and "command" not in data  # dropped unless asked for
    assert (await _history(_SUITE_RUN_XML, include_stdout=True))["stdout"] == "out"
    secret = _SUITE_RUN_XML.replace(b"<stdOut>out</stdOut>", b"<stdOut>Authorization=Bearer abc\nAccept=*/*</stdOut>")
    assert (await _history(secret, include_stdout=True))["stdout"] == "Authorization=Bearer ***\nAccept=*/*"

    data = await _history(_TEST_RUN_XML, result_date="20261106230026")
    assert data["page"] == "S.A" and data["outcome"] == "fail" and data["run_time_ms"] == 22914
    assert data["tables"] == "Table 1:\n| url | [fail] x expected |"  # only failing tables, page numbers
    assert data["tables_without_failures"] == 1 and "exit_code" not in data


_OVERVIEW_HTML = (
    '<body class="suiteOverview"><table><tr><td class="passed_tests"/><td>1 </td><td>(50%)</td>'
    "<td> Test(s) Passed </td></tr><tr><td class=\"unrun_tests\"/><td>0</td><td>(0%)</td><td> Test(s) Not Run </td></tr>"
    '<tr><td class="failed_tests"/><td>  1 </td><td> (50%)</td><td>Test(s) Failed </td></tr></table><ul>'
    '<li class="completion_test"><a href="S.A?pageHistory&resultDate=20261106225946" class="fail">A</a></li>'
    '<li class="completion_test"><a href="S.B?pageHistory&amp;resultDate=20261106230022" class="done">B</a></li>'
    "</ul></body>"
).encode()


@pytest.mark.asyncio
async def test_suite_overview_condensed_by_default():
    with _patch_urlopen(body=_OVERVIEW_HTML, content_type="text/html"):
        async with Client(my_server.mcp) as c:
            data = (await c.call_tool("fitnesse_get_suite_overview", {"page_path": "S"})).data
            raw = (await c.call_tool("fitnesse_get_suite_overview", {"page_path": "S", "raw": True})).data
    assert data["summary"] == {"passed": 1, "not_run": 0, "failed": 1} and "body" not in data
    assert data["failed_pages"] == ["S.A"]
    assert data["pages"][1] == {"page": "S.B", "outcome": "pass", "result_date": "20261106230022"}
    assert "suiteOverview" in raw["body"]


@pytest.mark.asyncio
async def test_read_tool_logs_when_truncated(monkeypatch, caplog):
    monkeypatch.setattr(my_server, "MAX_BYTES", 4)
    with _patch_urlopen():
        async with Client(my_server.mcp) as c:
            result = await c.call_tool("fitnesse_get_page_data", {"page_path": "FrontPage"})
    assert result.data["truncated"] is True
    assert "truncated to FITNESSE_MAX_RESPONSE_BYTES=4" in caplog.text


# ---------------------------------------------------------------------------
# saveData / saveProperties keep what FitNesse would otherwise remove
# ---------------------------------------------------------------------------

_PROPS = (
    b'{"Help": "Old help", "Suites": ["smoke", "nightly"], "Test": true, "Suite": false,'
    b' "Edit": true, "Versions": false, "secure-write": true, "Prune": false}'
)


def _spy_requests(properties: bytes = _PROPS):
    """Record (method, url, form) of each request; answer properties with `properties`."""
    calls: list[tuple[str, str, dict]] = []

    def spy(req, timeout=None):
        from urllib.parse import parse_qs
        form = parse_qs(req.data.decode()) if req.data else {}
        calls.append((req.get_method(), req.full_url, {k: v[0] for k, v in form.items()}))
        if "properties" in req.full_url and "format=json" in req.full_url:
            return _FakeResponse(properties)
        return _FakeResponse(b"saved", "text/html")

    return calls, patch("urllib.request.urlopen", side_effect=spy)


@pytest.mark.asyncio
async def test_save_page_content_keeps_help_text_and_tags():
    calls, p = _spy_requests()
    with p:
        async with Client(my_server.mcp) as c:
            await c.call_tool("fitnesse_save_page_content", {"page_path": "SuiteA.TestB", "page_content": "x"})
    method, url, form = calls[-1]
    assert method == "POST" and "saveData" in url
    assert form == {
        "pageContent": "x",
        "editTime": str(2**63 - 1),
        "helpText": "Old help",
        "suites": "smoke,nightly",
    }


@pytest.mark.asyncio
async def test_save_page_content_explicit_values_skip_lookup_and_empty_clears():
    calls, p = _spy_requests()
    with p:
        async with Client(my_server.mcp) as c:
            await c.call_tool(
                "fitnesse_save_page_content",
                {"page_path": "A", "page_content": "x", "help_text": "", "suites": "new"},
            )
    assert len(calls) == 1
    assert calls[0][2] == {"pageContent": "x", "editTime": str(2**63 - 1), "suites": "new"}


_MERGE_FORM = (
    b'<form method="post"><input type="hidden" name="responder" value="saveData"/>'
    b'<fieldset id="merge-new"></fieldset><fieldset id="merge-old">'
    b'<textarea id="oldContent" name="oldContent" readonly="readonly">theirs</textarea>'
    b"</fieldset></form>"
)


@pytest.mark.asyncio
async def test_save_page_content_with_edit_time_reports_conflict():
    calls: list[dict] = []

    def spy(req, timeout=None):
        from urllib.parse import parse_qs
        calls.append({k: v[0] for k, v in parse_qs(req.data.decode()).items()})
        return _FakeResponse(_MERGE_FORM, "text/html")

    with patch("urllib.request.urlopen", side_effect=spy):
        async with Client(my_server.mcp) as c:
            with pytest.raises(ToolError, match="Not saved: A was changed by someone else"):
                await c.call_tool(
                    "fitnesse_save_page_content",
                    {
                        "page_path": "A",
                        "page_content": "mine",
                        "edit_time": "1730000000000",
                        "ticket_id": "-42",
                        "help_text": "",
                        "suites": "",
                    },
                )
    assert calls == [{"pageContent": "mine", "editTime": "1730000000000", "ticketId": "-42"}]


@pytest.mark.asyncio
async def test_save_page_content_rejects_non_numeric_edit_time():
    async with Client(my_server.mcp) as c:
        with pytest.raises(ToolError):
            await c.call_tool(
                "fitnesse_save_page_content",
                {"page_path": "A", "page_content": "x", "edit_time": "yesterday"},
            )


_EDIT_FORM = (
    b'<form method="post"><input type="hidden" name="responder" value="saveData"/>\n'
    b' <input type="hidden" name="editTime" value="1793983817067"/>\n'
    b' <input type="hidden" name="ticketId" value="-5646912860185278610"/>\n</form>'
)


def _page_data_server(edit_form: bytes | None = _EDIT_FORM):
    calls: list[str] = []

    def spy(req, timeout=None):
        calls.append(req.full_url)
        if "responder=edit" in req.full_url:
            if edit_form is None:
                raise HTTPError(req.full_url, 403, "Forbidden", {}, None)
            return _FakeResponse(edit_form, "text/html")
        return _FakeResponse(b"!1 Title\n|table|", "text/plain")

    return calls, patch("urllib.request.urlopen", side_effect=spy)


@pytest.mark.asyncio
async def test_get_page_data_returns_edit_session_for_conflict_check():
    calls, p = _page_data_server()
    with p:
        async with Client(my_server.mcp) as c:
            result = await c.call_tool("fitnesse_get_page_data", {"page_path": "A"})
    assert result.data["body"] == "!1 Title\n|table|"
    assert result.data["edit_time"] == "1793983817067"
    assert result.data["ticket_id"] == "-5646912860185278610"
    # editTime is taken before the content is read.
    assert ["responder=edit" in u for u in calls] == [True, False]


@pytest.mark.asyncio
async def test_get_page_data_without_edit_form_still_returns_text():
    _, p = _page_data_server(edit_form=None)
    with p:
        async with Client(my_server.mcp) as c:
            result = await c.call_tool("fitnesse_get_page_data", {"page_path": "A"})
    assert result.data["ok"] is True and result.data["body"] == "!1 Title\n|table|"
    assert result.data["edit_time"] is None and result.data["ticket_id"] is None


@pytest.mark.asyncio
async def test_save_page_content_aborts_when_properties_unreadable():
    calls, p = _spy_requests(properties=b"<html>login</html>")
    with p:
        async with Client(my_server.mcp) as c:
            with pytest.raises(ToolError, match="nothing was saved"):
                await c.call_tool("fitnesse_save_page_content", {"page_path": "A", "page_content": "x"})
    assert all(method == "GET" for method, _, _ in calls)


@pytest.mark.asyncio
async def test_save_properties_merges_onto_current():
    calls, p = _spy_requests()
    with p:
        async with Client(my_server.mcp) as c:
            await c.call_tool("fitnesse_save_properties", {"page_path": "A", "help_text": "New"})
    assert calls[-1][2] == {
        "PageType": "Test",
        "Suites": "smoke,nightly",
        "HelpText": "New",
        "Edit": "on",
        "secure-write": "on",
    }


@pytest.mark.asyncio
async def test_save_properties_explicit_attributes_replace():
    calls, p = _spy_requests()
    with p:
        async with Client(my_server.mcp) as c:
            await c.call_tool(
                "fitnesse_save_properties",
                {
                    "page_path": "A",
                    "page_type": "Static",
                    "suites": "",
                    "help_text": "",
                    "attributes": ["DisableTestHistory", "secure-read"],
                },
            )
    assert len(calls) == 1
    assert calls[0][2] == {"PageType": "Static", "DisableTestHistory": "on", "secure-read": "on"}


@pytest.mark.parametrize("bad", [{"page_type": "Normal"}, {"attributes": ["Secure-Edit"]}, {"attributes": ["Test"]}])
@pytest.mark.asyncio
async def test_save_properties_rejects_outdated_names(bad):
    async with Client(my_server.mcp) as c:
        with pytest.raises(ToolError):
            await c.call_tool("fitnesse_save_properties", {"page_path": "A", **bad})


# ---------------------------------------------------------------------------
# Parameters and responders of the RestfulServices documentation (20261101)
# ---------------------------------------------------------------------------

@pytest.fixture
def complete_env(clean_env):
    os.environ["FITNESSE_TOOLSETS"] = "all,complete"
    importlib.reload(my_server)
    yield


async def _query(tool: str, args: dict) -> list[str]:
    """Call tool against a stub and return the query items of the single GET it sent."""
    calls, p = _spy_requests()
    with p:
        async with Client(my_server.mcp) as c:
            await c.call_tool(tool, args)
    assert len(calls) == 1
    return calls[0][1].split("?", 1)[1].split("&")


@pytest.mark.asyncio
async def test_search_scope_and_method_search():
    q = await _query(
        "fitnesse_search",
        {"search_string": "|click|x|", "method_search": True, "search_scope": "root"},
    )
    assert {"responder=search", "searchType=content", "isMethodSearch", "searchScope=root"} <= set(q)
    assert "isTextSearch" not in q


@pytest.mark.asyncio
async def test_search_asks_for_the_results_not_the_form():
    q = await _query("fitnesse_search", {"search_string": "x", "search_type": "title"})
    assert {"searchType=title", "isTextSearch"} <= set(q)


_SEARCH_HTML = (
    '<table id="searchResultsTable"><thead><tr><th>Type</th></tr></thead><tbody>'
    '<tr><td><a href="A.T">Test</a></td><td><a href="A.T">A.T</a></td><td><label>x, y</label></td><td>2026-01-02</td></tr>'
    '<tr><td></td><td><a href="A.S">A.S</a></td><td></td><td>2026-01-03</td></tr>'
    '</tbody></table>'
)


def test_search_matches_are_parsed():
    out = my_server._search_matches({"ok": True, "status": 200, "body": _SEARCH_HTML})
    assert out["count"] == 2
    assert out["matches"][0]["page"] == "A.T" and out["matches"][0]["type"] == "Test"
    assert out["matches"][1]["page"] == "A.S"


def test_search_without_results_says_so_and_drops_unknown_html():
    none = '<table id="searchResultsTable"><tbody></tbody></table>'
    assert my_server._search_matches({"ok": True, "status": 200, "body": none})["count"] == 0
    odd = my_server._search_matches({"ok": True, "status": 200, "body": "<html>no table</html>"})
    assert "body" not in odd and odd["count"] == 0 and odd["matches"] == [] and odd["note"]


def test_search_crash_is_an_error_without_html():
    # netcare's FitNesse breaks off the page with a stack trace, e.g. on a title search with searchScope
    crashed = (
        '<p id="feedback">Searching...</p><table id="searchResultsTable"><thead></thead>\n <tbody>\n\n'
        'java.lang.NullPointerException\n\tfitnesse.wiki.search.WikiPageFinder.search(WikiPageFinder.java:20)\n'
    )
    out = my_server._search_matches({"ok": True, "status": 200, "body": crashed})
    assert out["ok"] is False and "body" not in out
    assert "java.lang.NullPointerException" in out["error"] and out["matches"] == []


def test_search_truncated_answer_is_dropped():
    out = my_server._search_matches({"ok": True, "status": 200, "truncated": True, "body": "<html>" + "x" * 100})
    assert "body" not in out and "search_scope" in out["note"]


def _names_stub(names):
    def fake(method, path, params=None, timeout_seconds=30.0, **kw):
        return {"ok": True, "status": 200, "body": list(names), "truncated": False}
    return patch.object(my_server, "_request", side_effect=fake)


@pytest.mark.asyncio
async def test_list_names_filter_is_case_insensitive():
    with _names_stub(["FrontPage", "Training", "KdtaTrainingSuite", "FIT"]):
        async with Client(my_server.mcp) as c:
            res = await c.call_tool("fitnesse_list_names", {"name_filter": "training"})
    out = res.structured_content
    assert out["body"] == ["Training", "KdtaTrainingSuite"] and out["count"] == 2 and out["total"] == 4


@pytest.mark.asyncio
async def test_list_names_without_filter_is_unchanged():
    with _names_stub(["A", "B"]):
        async with Client(my_server.mcp) as c:
            res = await c.call_tool("fitnesse_list_names", {})
    assert res.structured_content["body"] == ["A", "B"] and "count" not in res.structured_content


@pytest.mark.asyncio
async def test_method_search_needs_content():
    async with Client(my_server.mcp) as c:
        with pytest.raises(ToolError, match="content"):
            await c.call_tool("fitnesse_search", {"search_string": "x", "search_type": "title", "method_search": True})


@pytest.mark.asyncio
async def test_run_suite_selection_partition_and_format():
    q = await _query(
        "fitnesse_run_suite",
        {
            "page_path": "S",
            "run_tests_matching_any_tag": "a,b",
            "run_tests_matching_all_tags": "c",
            "partition_count": 3,
            "partition_index": 2,
            "format": "junit",
        },
    )
    assert {"format=junit", "runTestsMatchingAnyTag=a%2Cb", "runTestsMatchingAllTags=c",
            "partitionCount=3", "partitionIndex=2"} <= set(q)


@pytest.mark.parametrize("args", [{"partition_count": 2}, {"partition_count": 2, "partition_index": 2}])
@pytest.mark.asyncio
async def test_run_suite_rejects_bad_partition(args):
    async with Client(my_server.mcp) as c:
        with pytest.raises(ToolError, match="partition"):
            await c.call_tool("fitnesse_run_suite", {"page_path": "S", **args})


@pytest.mark.asyncio
async def test_run_test_nohistory_and_text_format():
    q = await _query("fitnesse_run_test", {"page_path": "T", "nohistory": True, "format": "text"})
    assert {"nohistory", "format=text"} <= set(q)


@pytest.mark.asyncio
async def test_add_child_page_posts_the_form_like_the_browser():
    calls, p = _spy_requests()
    long = "line\n" * 5000
    with p:
        async with Client(my_server.mcp) as c:
            await c.call_tool("fitnesse_add_child_page", {
                "parent_page_path": "A", "page_name": "B", "page_content": long,
                "help_text": "h", "suites": "t", "page_template": ".T.P"})
    method, url, form = calls[-1]
    assert method == "POST" and url.endswith("/A") and "pageContent" not in url
    assert form["responder"] == "addChild" and form["pageName"] == "B"
    assert form["pageContent"] == long.rstrip("\n") + "\n" or form["pageContent"].startswith("line")
    assert (form["helpText"], form["suites"], form["pageTemplate"]) == ("h", "t", ".T.P")


@pytest.mark.asyncio
async def test_page_changes_answer_short():
    big = {"ok": True, "status": 200, "url": "u", "body": "<html>" + "x" * 50000 + "</html>"}
    with patch.object(my_server, "_request", return_value=big):
        async with Client(my_server.mcp) as c:
            for tool, args in [
                ("fitnesse_add_child_page", {"parent_page_path": "A", "page_name": "B"}),
                ("fitnesse_delete_page", {"page_path": "A.B"}),
                ("fitnesse_rename_page", {"page_path": "A.B", "new_name": "C"}),
                ("fitnesse_move_page", {"page_path": "A.B", "new_location": "D"}),
            ]:
                d = (await c.call_tool(tool, args)).data
                assert d["ok"] and "body" not in d and len(str(d)) < 300, tool
    failed = {"ok": False, "status": 404, "error": "HTTP error: Not Found",
              "body": "<html><title>Not Found</title><body><script>var a=1</script>No such page</body></html>"}
    with patch.object(my_server, "_request", return_value=failed):
        async with Client(my_server.mcp) as c:
            d = (await c.call_tool("fitnesse_delete_page", {"page_path": "Z"})).data
    assert d["status"] == 404 and "No such page" in d["message"] and "var a" not in d["message"]


@pytest.mark.parametrize(
    "tool,args,expected",
    [
        ("fitnesse_move_page", {"page_path": "A.B", "new_location": "C", "refactor_references": True}, {"refactorReferences"}),
        ("fitnesse_rename_page", {"page_path": "A.B", "new_name": "D", "refactor_references": True}, {"refactorReferences"}),
        ("fitnesse_delete_page", {"page_path": "A", "delete_versions": True}, {"deleteVersions=yes"}),
        ("fitnesse_page_versions", {"page_path": "A"}, {"responder=versions"}),
        ("fitnesse_page_versions", {"page_path": "A", "version": "v1"}, {"responder=viewVersion", "version=v1"}),
        ("fitnesse_page_versions", {"page_path": "A", "version": "v1", "compare_to": "latest"},
         {"responder=compareVersions", "Version_v1"}),
        ("fitnesse_get_suite_overview", {"page_path": "S", "suite_filter": "x"}, {"responder=overview", "suiteFilter=x"}),
        ("fitnesse_page_versions", {"page_path": "A", "version": "v1", "compare_to": "v2"},
         {"responder=compareVersions", "Version_v1", "Version_v2"}),
        ("fitnesse_replace", {"page_path": "A", "search_string": "a+", "replacement_string": "b", "method_replace": True},
         {"responder=replace", "searchString=a%2B", "replacementString=b", "isMethodReplace"}),
    ],
)
@pytest.mark.asyncio
async def test_documented_inputs_forwarded(tool, args, expected):
    assert expected <= set(await _query(tool, args))


@pytest.mark.asyncio
async def test_purge_history_forwards_its_inputs(complete_env):
    assert {"purgeGlobal=true"} <= set(await _query("fitnesse_purge_history", {"days": 7, "purge_global": True}))


async def _call(tool: str, body: str, **args):
    with _patch_urlopen(body=body.encode(), content_type="text/html"):
        async with Client(my_server.mcp) as c:
            return (await c.call_tool(tool, args)).data


_VERSIONS_HTML = """<article><p>Current: Last modified by jane on Nov 06, 2026 at 10:26:01 AM</p>
<table><thead><tr><th>Compare</th><th>Name</th><th>Author</th><th>Age</th></tr></thead><tbody>
<tr><td><input type="checkbox" name="Version_jane@x.de-20261105204144"/></td>
 <td>jane@x.de-20261105204144</td><td>jane@x.de</td><td>4 days</td>
 <td><a href="?responder=viewVersion&amp;version=jane@x.de-20261105204144">view</a></td></tr>
<tr><td><input type="checkbox" name="Version_joe-20220411142456"/></td>
 <td>joe-20220411142456</td><td>joe</td><td>4 years</td><td><a href="?x">view</a></td></tr>
</tbody></table></article>"""
_VERSION_HTML = """<html><head><script>var a = 1;</script></head><body><nav>Menu</nav><article>
<h1>Title</h1><table><tr><td>click</td><td>a &amp; b</td></tr><tr><td>check</td></tr></table>
<div id="-shortcut-keys" class="modal-dialog"><h4>Keyboard Shortcuts</h4></div>
<script>Mousetrap.bind('?');</script></article></body></html>"""
_VERSION_DIFF_HTML = """<article><h2>Comparing version v1 to latest</h2><table>
<tr><td class="diff_line diff_chunk_header">--- v1</td></tr>
<tr><td class="diff_line diff_chunk_header">+++ latest</td></tr>
<tr><td class="diff_line diff_chunk_header">@@ -1,2 +1,2 @@</td></tr>
<tr><td class="diff_line"> |click|a|</td></tr>
<tr><td class="diff_line diff_line_removed">-|check|&lt;b&gt;|</td></tr>
<tr><td class="diff_line diff_line_added">+|check|c|</td></tr></table></article>"""


@pytest.mark.asyncio
async def test_page_versions_lists_shows_and_compares():
    """One tool for the versions, viewVersion and compareVersions responders, each condensed from
    FitNesse's HTML; HTML it does not recognise is passed on as body."""
    data = await _call("fitnesse_page_versions", _VERSIONS_HTML, page_path="A")
    assert data["current"] == "Last modified by jane on Nov 06, 2026 at 10:26:01 AM" and "body" not in data
    assert data["versions"] == [
        {"version": "jane@x.de-20261105204144", "author": "jane@x.de", "age": "4 days"},
        {"version": "joe-20220411142456", "author": "joe", "age": "4 years"},
    ]
    data = await _call("fitnesse_page_versions", _VERSION_HTML, page_path="A", version="v1")
    assert data["content"] == "Title\nclick | a & b |\ncheck |" and data["version"] == "v1"
    data = await _call("fitnesse_page_versions", _VERSION_DIFF_HTML, page_path="A", version="v1", compare_to="latest")
    assert data["diff"] == "--- v1\n+++ latest\n@@ -1,2 +1,2 @@\n |click|a|\n-|check|<b>|\n+|check|c|"
    same = "<article><h2>Comparing version v1 to latest</h2><table></table></article>"
    data = await _call("fitnesse_page_versions", same, page_path="A", version="v1", compare_to="latest")
    assert data["diff"] == "" and "same" in data["note"]
    for args in ({}, {"version": "v1"}, {"version": "v1", "compare_to": "v2"}):
        data = await _call("fitnesse_page_versions", "<html>Login</html>", page_path="A", **args)
        assert data["body"] == "<html>Login</html>"
    async with Client(my_server.mcp) as c:
        with pytest.raises(ToolError, match="compare_to needs version"):
            await c.call_tool("fitnesse_page_versions", {"page_path": "A", "compare_to": "latest"})


@pytest.mark.asyncio
async def test_variables_condensed_and_secrets_masked():
    html = """<article><table id="definedVariables" class="dirListing"><thead><tr><th>Variable name</th>
    <th>Variable value</th><th>Variable location</th></tr></thead><tbody>
    <tr><td>browser</td><td>Chrome &amp; co</td><td><a href="S.Win">S.Win</a></td></tr>
    <tr><td>API_TOKEN</td><td>abc123</td><td><a href="S">S</a></td></tr>
    <tr><td>TEST_SYSTEM</td><td>fit</td><td><a href=""></a></td></tr></tbody></table></article>"""
    data = await _call("fitnesse_get_variables", html, page_path="S.Win.T")
    assert "body" not in data
    assert data["variables"] == [
        {"name": "browser", "value": "Chrome & co", "location": "S.Win"},
        {"name": "API_TOKEN", "value": "***", "location": "S"},
        {"name": "TEST_SYSTEM", "value": "fit"},
    ]
    assert (await _call("fitnesse_get_variables", "<html>Login</html>", page_path="S"))["body"] == "<html>Login</html>"


def _run_xml(*tables: str, date: str = "2026-11-06T23:00:26Z") -> bytes:
    from html import escape
    content = "".join(f"<table>{''.join(f'<tr>{row}</tr>' for row in t.split(chr(10)))}</table>" for t in tables)
    return (f"<?xml version='1.0'?><testResults><rootPath>S.A</rootPath><result><counts><right>1</right>"
            f"<wrong>0</wrong><ignores>0</ignores><exceptions>0</exceptions></counts><date>{date}</date>"
            f"<content>{escape(content)}</content></result></testResults>").encode()


async def _compare(bodies: dict[str, bytes], **args):
    """Call fitnesse_get_page_history with one stored answer per resultDate."""
    asked = []

    def answer(req, timeout=None):
        date = req.full_url.split("resultDate=")[1].split("&")[0]
        asked.append(date)
        if date not in bodies:
            raise HTTPError(req.full_url, 400, "Bad Request", {}, None)
        return _FakeResponse(bodies[date], "text/xml")

    with patch("urllib.request.urlopen", side_effect=answer):
        async with Client(my_server.mcp) as c:
            data = (await c.call_tool("fitnesse_get_page_history", {"page_path": "S.A", **args})).data
    return data, asked


@pytest.mark.asyncio
async def test_page_history_compares_two_test_runs():
    """compare_to replaces fitnesse_compare_history, whose answer is both reports as HTML: only
    the tables whose rows differ come back, as a diff."""
    new = _run_xml('<td class="pass">open</td>', '<td>url</td><td class="fail">x expected</td>\n<td>same</td>',
                   "<td>extra</td>", "<td>end</td>")
    old = _run_xml('<td class="pass">open</td>', '<td>url</td><td class="pass">x</td>\n<td>same</td>',
                   "<td>end</td>", date="2026-11-05T23:00:26Z")
    data, asked = await _compare({"latest": new, "20261105230026": old}, compare_to="20261105230026")
    assert asked == ["latest", "20261105230026"]  # result_date defaults to the latest run
    assert "result_date" not in data["run"]  # "latest" is not an id worth echoing
    assert data["run"]["date"] == "2026-11-06T23:00:26Z" and data["compared_to"]["result_date"] == "20261105230026"
    assert data["tables_same"] == 2
    assert data["differences"] == [
        {"table": 1, "diff": "@@ -1,2 +1,2 @@\n-| url | [pass] x |\n+| url | [fail] x expected |\n | same |"},
        {"table": 2, "only_in": "run", "text": "Table 2:\n| extra |"},
    ]
    data, _ = await _compare({"1": new, "2": new}, result_date="1", compare_to="2")
    assert data["differences"] == [] and data["tables_same"] == 4


@pytest.mark.asyncio
async def test_page_history_compare_caps_the_differences():
    new = _run_xml(*[f"<td>a{i}</td>" for i in range(13)])
    old = _run_xml(*[f"<td>b{i}</td>" for i in range(13)])
    data, _ = await _compare({"1": new, "2": old}, result_date="1", compare_to="2")
    assert len(data["differences"]) == 10 and data["differences_left_out"] == 3


@pytest.mark.asyncio
async def test_page_history_compares_two_suite_runs():
    other = (_SUITE_RUN_XML.replace(b"<wrong>3</wrong><ignores>0</ignores><exceptions>2</exceptions>",
                                    b"<wrong>0</wrong><ignores>0</ignores><exceptions>0</exceptions>")
             .replace(b"<name>S.B</name>", b"<name>S.C</name>"))
    data, _ = await _compare({"1": _SUITE_RUN_XML, "2": other}, result_date="1", compare_to="2")
    assert data["pages_same"] == 0
    assert data["differences"] == [
        {"page": "S.A", "run": "error", "compared_to": "pass",
         "run_result_date": "20261106225946", "compared_to_result_date": "20261106225946"},
        {"page": "S.B", "run": "pass", "compared_to": "not in this run", "run_result_date": "20261106230022"},
        {"page": "S.C", "run": "not in this run", "compared_to": "pass", "compared_to_result_date": "20261106230022"},
    ]
    data, _ = await _compare({"1": _SUITE_RUN_XML, "2": _SUITE_RUN_XML}, result_date="1", compare_to="2")
    assert data["pages_same"] == 2 and data["differences"] == []


@pytest.mark.asyncio
async def test_page_history_compare_says_what_cannot_be_compared():
    with pytest.raises(ToolError, match="No stored run of S.A with result_date '3'.*fitnesse_get_page_history"):
        await _compare({"1": _TEST_RUN_XML}, result_date="1", compare_to="3")
    with pytest.raises(ToolError, match="cannot be compared"):
        await _compare({"1": _TEST_RUN_XML, "2": _SUITE_RUN_XML}, result_date="1", compare_to="2")


@pytest.mark.asyncio
async def test_descriptions_stay_short(toolsets_env):
    """Every client loads all descriptions and the instructions: keep them from growing back.
    Explanations needed only sometimes belong in the result (note, hint), not here."""
    await toolsets_env("all,debug,complete")
    tools = await my_server.mcp.list_tools()
    assert {t.name: len(t.description) for t in tools if len(t.description) > 1700} == {}
    assert sum(len(t.description) for t in tools) < 23100  # +100 for fitnesse_running_tests
    assert len(my_server.mcp.instructions) < 3300


@pytest.mark.asyncio
async def test_execution_log_rejects_bad_date(complete_env):
    async with Client(my_server.mcp) as c:
        with pytest.raises(ToolError):
            await c.call_tool("fitnesse_get_execution_log", {"page_path": "A", "result_date": "yesterday"})


@pytest.mark.asyncio
async def test_search_properties_uses_compatible_names(complete_env):
    q = await _query(
        "fitnesse_search_properties",
        {
            "page_path": "A",
            "page_types": ["Test", "Suite"],
            "actions": ["Edit"],
            "security": ["Any", "secure-read"],
            "special": ["SetUp"],
            "prune": True,
            "search_scope": "root",
        },
    )
    assert {"responder=searchProperties", "PageType=Test%2CSuite", "Action=Edit", "Security=Any",
            "Special=SetUp", "Prune", "searchScope=root"} <= set(q)


@pytest.mark.parametrize(
    "tool,args,expected",
    [
        ("fitnesse_partition_preview", {"page_path": "S", "partition_count": 4}, {"responder=partition", "partitionCount=4", "format=tsv"}),
        ("fitnesse_get_execution_log", {"page_path": "A"}, {"responder=executionLog", "resultDate=latest"}),
        ("fitnesse_get_proxy_data", {"page_path": "A", "type": "meat", "version": "v1"}, {"type=meat", "version=v1"}),
        ("fitnesse_get_refactor_screen", {"page_path": "A", "refactor_type": "move"}, {"type=move"}),
        ("fitnesse_get_test_history", {"format": "html", "results": 5, "trim": "Suite."}, {"results=5", "trim=Suite."}),
    ],
)
@pytest.mark.asyncio
async def test_complete_toolset_documented_inputs(complete_env, tool, args, expected):
    assert expected <= set(await _query(tool, args))


@pytest.mark.parametrize("line,masked", [
    ("Authorization=Bearer mcp-token-123", "Authorization=Bearer ***"),
    ("[INFO ] 2026-11-09 18:54:34.345 [main] FITLIBRARYWEB - Authorization=Bearer t", "[INFO ] 2026-11-09 18:54:34.345 [main] FITLIBRARYWEB - Authorization=Bearer ***"),
    ("X-Api-Key=k-456", "X-Api-Key=***"),
    ('    "Authorization": "Basic dXNlcjpwdw==",', '    "Authorization": "Basic ***",'),
    ('"client_secret": "a b c", "x": 1', '"client_secret": "***", "x": 1'),
    ("&quot;password&quot;: &quot;two words&quot;, &quot;user&quot;: &quot;u&quot;", "&quot;password&quot;: &quot;***&quot;, &quot;user&quot;: &quot;u&quot;"),
    ("mcpcookie:value", "mcpcookie:***"),
    ("Cookie=a=1; b=2", "Cookie=***"),
    ("set-cookie=JSESSIONID=abc; Path=/; HttpOnly", "set-cookie=***"),
    ("GET https://x/api?access_token=abc&y=1", "GET https://x/api?access_token=***&y=1"),
    ("Command: java -Ddb.password=xyz -cp a.jar", "Command: java -Ddb.password=*** -cp a.jar"),
    # no secrets: unchanged
    ("Accept=*/*", "Accept=*/*"),
    ("content-type=application/json", "content-type=application/json"),
    ("FITLIBRARYWEB - Response Headers:", "FITLIBRARYWEB - Response Headers:"),
    ("Authorization failed for user", "Authorization failed for user"),
    ("token count 5", "token count 5"),
    ("access-control-allow-credentials=true", "access-control-allow-credentials=true"),  # CORS, no secret
])
def test_mask_secrets_in_logs(line, masked):
    assert my_server._mask_secrets(line) == masked


@pytest.mark.asyncio
async def test_execution_log_masks_secrets(complete_env):
    with _patch_urlopen(body=b"<pre>Authorization=Bearer abc\nX-Api-Key=k</pre>", content_type="text/html"):
        async with Client(my_server.mcp) as c:
            data = (await c.call_tool("fitnesse_get_execution_log", {"page_path": "A"})).data
    assert data["body"] == "<pre>Authorization=Bearer ***\nX-Api-Key=***</pre>"


@pytest.mark.asyncio
async def test_test_history_results_need_html(complete_env):
    async with Client(my_server.mcp) as c:
        with pytest.raises(ToolError, match="html"):
            await c.call_tool("fitnesse_get_test_history", {"results": 5})


@pytest.mark.asyncio
async def test_save_account_gated_and_posts_form(clean_env):
    async with Client(my_server.mcp) as c:
        assert "fitnesse_save_account" not in {t.name for t in await c.list_tools()}
    os.environ["FITNESSE_ALLOW_ACCOUNT_ADMIN"] = "1"
    try:
        importlib.reload(my_server)
        calls, p = _spy_requests()
        with p:
            async with Client(my_server.mcp) as c:
                await c.call_tool("fitnesse_save_account", {"action": "delete_user", "user_name": "bob"})
                with pytest.raises(ToolError):
                    await c.call_tool("fitnesse_save_account", {"action": "create_user", "user_name": "x"})
        method, url, form = calls[0]
        assert method == "POST" and "responder=saveAccount" in url
        assert form == {"deleteUser": "yes", "UserNameText": "bob"}
    finally:
        os.environ.pop("FITNESSE_ALLOW_ACCOUNT_ADMIN", None)


def test_fresh_import_with_every_gate_open():
    """importlib.reload keeps old globals, so only a fresh process catches definition-order bugs."""
    import subprocess
    import sys
    gates = {
        "FITNESSE_TOOLSETS": "all,debug,complete", "FITNESSE_FILES_ROOT": "files", "FITNESSE_ALLOW_SHUTDOWN": "1",
        "FITNESSE_ALLOW_ACCOUNT_ADMIN": "1",
    }
    result = subprocess.run(
        [sys.executable, "-c", "import server"],
        cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        env={**os.environ, **gates},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr


# ---------------------------------------------------------------------------
# FITNESSE_AUTH_MODE
# ---------------------------------------------------------------------------

def _basic(user: str, password: str) -> str:
    return "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()


@pytest.fixture
def auth_env(monkeypatch):
    """Reload the server with the given FITNESSE_AUTH_MODE and a server account in the env."""
    monkeypatch.setenv("FITNESSE_USERNAME", "server-account")
    monkeypatch.setenv("FITNESSE_PASSWORD", "server-secret")

    def load(mode: str | None):
        if mode is None:
            monkeypatch.delenv("FITNESSE_AUTH_MODE", raising=False)
        else:
            monkeypatch.setenv("FITNESSE_AUTH_MODE", mode)
        importlib.reload(my_server)

    yield load
    monkeypatch.delenv("FITNESSE_AUTH_MODE", raising=False)
    monkeypatch.undo()
    importlib.reload(my_server)


async def _call_over_http(headers: dict[str, str], urls: list[str] | None = None) -> list[str | None]:
    """Call one tool through the real HTTP stack; return the Authorization headers sent to FitNesse
    (and collect the URLs called into urls)."""
    import asyncio
    import socket

    import uvicorn
    from fastmcp.client.transports import StreamableHttpTransport

    sent: list[str | None] = []

    def spy(req, timeout=None):
        sent.append(req.get_header("Authorization"))
        if urls is not None:
            urls.append(req.full_url)
        return _FakeResponse()

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(my_server.mcp.http_app(), port=port, log_level="error"))
    task = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.01)
    try:
        with patch("urllib.request.urlopen", side_effect=spy):
            async with Client(StreamableHttpTransport(f"http://127.0.0.1:{port}/mcp", headers=headers)) as c:
                await c.call_tool("fitnesse_get_properties", {"page_path": "FrontPage"})
    finally:
        server.should_exit = True
        await task
    return sent


@pytest.mark.asyncio
async def test_auth_env_mode_uses_server_account(auth_env):
    auth_env(None)
    sent = await _call_over_http({my_server.HEADER_USERNAME: "bob", my_server.HEADER_PASSWORD: "pw"})
    assert sent == [_basic("server-account", "server-secret")]


@pytest.mark.asyncio
async def test_auth_headers_mode_uses_each_callers_login(auth_env):
    auth_env("headers")
    for user, password in (("alice", "a-pw"), ("bob", "b-pw")):
        sent = await _call_over_http({my_server.HEADER_USERNAME: user, my_server.HEADER_PASSWORD: password})
        assert sent == [_basic(user, password)]


@pytest.mark.asyncio
@pytest.mark.parametrize("headers", [{}, {"X-FitNesse-Username": "bob"}])
async def test_auth_headers_mode_never_falls_back_to_server_account(auth_env, headers):
    auth_env("headers")
    with pytest.raises(ToolError, match="X-FitNesse-Username and X-FitNesse-Password"):
        await _call_over_http(headers)
    with _patch_urlopen() as urlopen, pytest.raises(ToolError, match="FITNESSE_AUTH_MODE=headers"):
        async with Client(my_server.mcp) as c:  # in-memory: no HTTP request, no headers
            await c.call_tool("fitnesse_get_properties", {"page_path": "FrontPage"})
    urlopen.assert_not_called()


def _jwt(claims: dict) -> str:
    """An unsigned JWT with the given claims (this server reads them, FitNesse's proxy checks them)."""
    def part(data: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(data).encode()).decode().rstrip("=")
    return f"{part({'alg': 'RS256'})}.{part(claims)}.sig"


@pytest.mark.asyncio
async def test_auth_bearer_mode_passes_each_callers_token_on(auth_env):
    auth_env("bearer")
    for sub in ("alice", "bob"):
        token = _jwt({"iss": "https://sso.example/realms/r", "sub": sub})
        sent = await _call_over_http({"Authorization": f"Bearer {token}"})
        assert sent == [f"Bearer {token}"]


@pytest.mark.asyncio
@pytest.mark.parametrize("headers", [
    {},
    {"Authorization": "Basic Ym9iOnB3"},
    {"Authorization": "Token abc"},
    {"X-FitNesse-Username": "bob", "X-FitNesse-Password": "pw"},
])
async def test_auth_bearer_mode_never_falls_back(auth_env, headers):
    auth_env("bearer")
    with pytest.raises(ToolError, match="Authorization: Bearer"):
        await _call_over_http(headers)
    with _patch_urlopen() as urlopen, pytest.raises(ToolError, match="FITNESSE_AUTH_MODE=bearer"):
        async with Client(my_server.mcp) as c:  # in-memory: no HTTP request, no headers
            await c.call_tool("fitnesse_get_properties", {"page_path": "FrontPage"})
    urlopen.assert_not_called()


def test_auth_bearer_mode_keeps_debug_sessions_apart_per_user(auth_env):
    auth_env("bearer")

    def state(token: str):
        with patch.object(my_server, "get_http_headers", return_value={"authorization": f"Bearer {token}"}):
            return my_server._debug_state()

    iss = "https://sso.example/realms/r"
    alice = state(_jwt({"iss": iss, "sub": "alice", "jti": "1"}))
    assert state(_jwt({"iss": iss, "sub": "alice", "jti": "2"})) is alice  # refreshed token, same user
    assert state(_jwt({"iss": iss, "sub": "bob"})) is not alice
    assert state(_jwt({"iss": "https://other.example", "sub": "alice"})) is not alice
    opaque = state("not-a-jwt")
    assert opaque is not alice and state("not-a-jwt") is opaque and state("other-opaque") is not opaque


def test_auth_headers_mode_keeps_debug_sessions_apart(auth_env):
    auth_env("headers")
    with patch.object(my_server, "get_http_headers", return_value={"x-fitnesse-username": "alice", "x-fitnesse-password": "a"}):
        alice = my_server._debug_state()
    with patch.object(my_server, "get_http_headers", return_value={"x-fitnesse-username": "bob", "x-fitnesse-password": "b"}):
        bob = my_server._debug_state()
    assert alice is not bob


@pytest.mark.asyncio
async def test_url_header_picks_the_instance(auth_env, monkeypatch):
    auth_env(None)
    monkeypatch.setenv("FITNESSE_BASE_URL", "http://default:8080")
    urls: list[str] = []
    await _call_over_http({}, urls)
    await _call_over_http({my_server.HEADER_BASE_URL: "https://other.example.com:8443/"}, urls)
    assert urls[0].startswith("http://default:8080/FrontPage?")
    assert urls[1].startswith("https://other.example.com:8443/FrontPage?")


@pytest.mark.parametrize("url", ["file:///etc/passwd", "ftp://x", "other.example.com", "http://x/?a=1", "http://"])
def test_url_header_must_be_http(url):
    with patch.object(my_server, "get_http_headers", return_value={"x-fitnesse-url": url}):
        with pytest.raises(ToolError, match="must be an http"):
            my_server._base_url()


def test_url_header_keeps_debug_sessions_apart(auth_env):
    auth_env(None)
    with patch.object(my_server, "get_http_headers", return_value={"x-fitnesse-url": "http://a:8080"}):
        a = my_server._debug_state()
    with patch.object(my_server, "get_http_headers", return_value={"x-fitnesse-url": "http://b:8080/"}):
        b = my_server._debug_state()
    with patch.object(my_server, "get_http_headers", return_value={}):
        default = my_server._debug_state()
    assert len({id(a), id(b), id(default)}) == 3


def test_auth_mode_rejects_unknown_value(monkeypatch):
    monkeypatch.setenv("FITNESSE_AUTH_MODE", "basic")
    with pytest.raises(RuntimeError, match="FITNESSE_AUTH_MODE='basic'"):
        my_server._auth_mode_from_env()


@pytest.mark.parametrize("mode", ["headers", "bearer"])
def test_auth_headers_mode_refuses_stdio(auth_env, monkeypatch, mode):
    import fastmcp

    auth_env(mode)
    monkeypatch.setattr(fastmcp.settings, "transport", "stdio")
    with patch.object(my_server.mcp, "run") as run, pytest.raises(SystemExit, match="HTTP transport"):
        my_server.main()
    run.assert_not_called()


_SEARCH_HTML_SYMLINKS = (
    '<table id="searchResultsTable"><thead><tr><th>Type</th><th>Page</th><th>Tags</th>'
    '<th>Via SymLink</th><th>LastModified</th></tr></thead><tbody>\n'
    '<tr>\n<td><a href="R.Execute.Dev.Tests.T?test">Test</a></td>\n'
    '<td><a href="R.Execute.Dev.Tests.T">R.Execute.<span class="symlink" title="symbolic link">Dev</span>.'
    '<span class="symlink" title="symbolic link">Tests</span>.T</a></td>\n'
    '<td style="text-align: right;"><label>LI,WIP</label></td>\n<td>yes</td>\n<td>Tue Dec 15 11:18:02 CET 2026\n</td>\n</tr>\n'
    '<tr>\n<td><a href="R.Definitions.Tests.T?test">Test</a></td>\n<td><a href="R.Definitions.Tests.T">R.Definitions.Tests.T</a></td>\n'
    '<td style="text-align: right;"></td>\n<td>no</td>\n<td>Mon Dec 14 10:00:00 CET 2026</td>\n</tr>\n'
    '</tbody></table>'
)


def test_search_matches_with_symlink_column():
    out = my_server._search_matches({"ok": True, "status": 200, "body": _SEARCH_HTML_SYMLINKS})
    assert out["count"] == 2
    linked, physical = out["matches"]
    # the path comes from the link, not from the marked-up text
    assert linked == {"page": "R.Execute.Dev.Tests.T", "type": "Test", "tags": "LI,WIP",
                      "via_symlink": True, "last_modified": "Tue Dec 15 11:18:02 CET 2026"}
    assert physical["page"] == "R.Definitions.Tests.T" and "via_symlink" not in physical
    assert physical["last_modified"] == "Mon Dec 14 10:00:00 CET 2026"


def test_search_matches_without_symlink_column_keep_last_modified():
    out = my_server._search_matches({"ok": True, "status": 200, "body": _SEARCH_HTML})
    assert out["matches"][0]["last_modified"] == "2026-01-02" and out["matches"][0]["tags"] == "x, y"


@pytest.mark.asyncio
@pytest.mark.parametrize("value,expected", [(True, "includeSymLinks=true"), (False, "includeSymLinks=false")])
async def test_search_include_symlinks(value, expected):
    q = await _query("fitnesse_search", {"search_string": "x", "search_type": "title", "include_symlinks": value})
    assert expected in q


@pytest.mark.asyncio
async def test_search_leaves_symlinks_to_the_server_by_default():
    q = await _query("fitnesse_search", {"search_string": "x"})
    assert not any(item.startswith("includeSymLinks") for item in q)


@pytest.mark.asyncio
async def test_search_properties_include_symlinks(complete_env):
    q = await _query("fitnesse_search_properties", {"page_path": "A", "include_symlinks": True})
    assert "includeSymLinks=true" in q


def _answer(body: bytes, content_type: str = "application/json"):
    calls: list[str] = []

    def fake(req, timeout=None):
        calls.append(req.full_url)
        return _FakeResponse(body, content_type)

    return calls, patch("urllib.request.urlopen", side_effect=fake)


@pytest.mark.asyncio
async def test_running_tests_lists_the_runs():
    body = b'{"running":[{"id":"55","path":"A.Suite","type":"suite"}]}'
    calls, p = _answer(body)
    with p:
        async with Client(my_server.mcp) as c:
            res = await c.call_tool("fitnesse_running_tests", {})
    assert "responder=runningTests" in calls[0] and "id=" not in calls[0]
    assert res.structured_content["body"]["running"][0]["id"] == "55"


@pytest.mark.asyncio
async def test_running_tests_for_one_id():
    calls, p = _answer(b'{"running":false,"id":"9"}')
    with p:
        async with Client(my_server.mcp) as c:
            res = await c.call_tool("fitnesse_running_tests", {"test_process_id": "9"})
    assert "id=9" in calls[0] and res.structured_content["body"]["running"] is False


@pytest.mark.asyncio
async def test_running_tests_on_an_older_fork_says_so():
    calls, p = _answer(b"<html>FrontPage</html>", "text/html")
    with p:
        async with Client(my_server.mcp) as c:
            with pytest.raises(ToolError, match="no runningTests responder"):
                await c.call_tool("fitnesse_running_tests", {})
