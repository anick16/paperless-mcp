import asyncio
from pathlib import Path
import sys
from typing import Any, Callable, Optional

import httpx
import pytest


PROJECT_ROOT = Path(__file__).resolve().parent.parent

SERVER_ENV_KEYS = (
    "PAPERLESS_URL",
    "PAPERLESS_API_TOKEN",
    "PAPERLESS_API_TOKEN_FILE",
    "MCP_AUTH_TOKEN",
    "MCP_AUTH_TOKEN_FILE",
    "MCP_INSTRUCTIONS",
    "PAPERLESS_API_VERSION",
    "MAX_SNIPPET_CHARS",
    "MAX_RESULTS",
    "HTTP_TIMEOUT_SECONDS",
)


def _load_server(
    monkeypatch: pytest.MonkeyPatch,
    env_overrides: Optional[dict[str, Optional[str]]] = None,
):
    """Import `server` cleanly with isolated environment variables."""
    if str(PROJECT_ROOT) not in sys.path:
        sys.path.insert(0, str(PROJECT_ROOT))

    for key in SERVER_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)

    monkeypatch.setenv("PAPERLESS_URL", "http://paperless.test:8000")
    monkeypatch.setenv("PAPERLESS_API_TOKEN", "secret-paperless-token")

    if env_overrides:
        for key, value in env_overrides.items():
            if value is None:
                monkeypatch.delenv(key, raising=False)
            else:
                monkeypatch.setenv(key, value)

    sys.modules.pop("server", None)
    import server  # noqa: WPS433

    return server


def _patch_paperless_transport(
    monkeypatch: pytest.MonkeyPatch,
    server: Any,
    handler: Callable[[httpx.Request], httpx.Response],
) -> None:
    """Route `server.httpx.AsyncClient` calls to an in-memory MockTransport."""
    real_async_client = httpx.AsyncClient
    mock_transport = httpx.MockTransport(handler)

    def _client_factory(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs.setdefault("transport", mock_transport)
        return real_async_client(*args, **kwargs)

    monkeypatch.setattr(server.httpx, "AsyncClient", _client_factory)


def test_load_secret_prefers_file_over_env(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    secret_file = tmp_path / "paperless_token.txt"
    secret_file.write_text("file-token-123\n", encoding="utf-8")

    server = _load_server(
        monkeypatch,
        {
            "PAPERLESS_API_TOKEN": "env-token-ignored",
            "PAPERLESS_API_TOKEN_FILE": str(secret_file),
        },
    )

    assert server.PAPERLESS_TOKEN == "file-token-123"


def test_missing_or_empty_secret_file_raises(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    missing_path = tmp_path / "does_not_exist.txt"
    with pytest.raises(RuntimeError, match="PAPERLESS_API_TOKEN_FILE"):
        _load_server(monkeypatch, {"PAPERLESS_API_TOKEN_FILE": str(missing_path)})

    empty_file = tmp_path / "empty_token.txt"
    empty_file.write_text("   \n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="empty"):
        _load_server(monkeypatch, {"PAPERLESS_API_TOKEN_FILE": str(empty_file)})


def test_startup_validation_for_url_and_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(RuntimeError, match="PAPERLESS_URL"):
        _load_server(monkeypatch, {"PAPERLESS_URL": None})

    with pytest.raises(RuntimeError, match="http:// or https://"):
        _load_server(monkeypatch, {"PAPERLESS_URL": "paperless.example.local:8000"})

    with pytest.raises(RuntimeError, match="PAPERLESS_API_TOKEN"):
        _load_server(monkeypatch, {"PAPERLESS_API_TOKEN": None})


def test_url_normalization_and_custom_instructions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = _load_server(
        monkeypatch,
        {
            "PAPERLESS_URL": "https://paperless.example.com///",
            "MCP_INSTRUCTIONS": "Custom archive instructions.",
        },
    )

    assert server.PAPERLESS_URL == "https://paperless.example.com"
    assert server.MCP_INSTRUCTIONS == "Custom archive instructions."
    assert server.mcp.instructions == "Custom archive instructions."


def test_headers_include_api_version_only_when_configured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    default_server = _load_server(monkeypatch)
    assert default_server._headers()["Accept"] == "application/json"

    pinned_server = _load_server(monkeypatch, {"PAPERLESS_API_VERSION": "9"})
    assert pinned_server._headers()["Accept"] == "application/json; version=9"


def test_health_route_and_bearer_auth_enforcement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = _load_server(monkeypatch, {"MCP_AUTH_TOKEN": "top-secret-bearer"})
    app = server.mcp.http_app(path="/mcp")
    real_async_client = httpx.AsyncClient

    async def _exercise() -> None:
        async with real_async_client(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
        ) as client:
            health_resp = await client.get("/health")
            assert health_resp.status_code == 200
            assert health_resp.json() == {"status": "ok"}

            unauth_resp = await client.post("/mcp", json={})
            assert unauth_resp.status_code == 401

            bad_auth_resp = await client.post(
                "/mcp",
                headers={"Authorization": "Bearer wrong-token"},
                json={},
            )
            assert bad_auth_resp.status_code == 401

    asyncio.run(_exercise())


def test_mcp_registers_three_readonly_tools(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fastmcp import Client

    server = _load_server(monkeypatch)

    async def _list_tools() -> set[str]:
        async with Client(server.mcp) as client:
            tools = await client.list_tools()
            return {tool.name for tool in tools}

    tool_names = asyncio.run(_list_tools())
    assert tool_names == {
        "search_paperless_documents",
        "get_document_by_id",
        "list_paperless_taxonomy",
    }


def test_search_paperless_documents_filters_headers_and_truncation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fastmcp import Client

    server = _load_server(
        monkeypatch,
        {
            "MAX_SNIPPET_CHARS": "250",
            "MAX_RESULTS": "2",
        },
    )
    captured: dict[str, Any] = {}

    def _handler(request: httpx.Request) -> httpx.Response:
        captured["path"] = request.url.path
        captured["params"] = dict(request.url.params)
        captured["headers"] = dict(request.headers)
        return httpx.Response(
            200,
            json={
                "count": 3,
                "results": [
                    {
                        "id": 101,
                        "title": "Tax Assessment 2025",
                        "created": "2025-04-15",
                        "correspondent": 3,
                        "document_type": 2,
                        "tags": [7],
                        "archive_serial_number": 55,
                        "content": "A" * 400,
                    },
                    {
                        "id": 102,
                        "title": "Bank Statement",
                        "created": "2025-03-01",
                        "correspondent": 3,
                        "document_type": 2,
                        "tags": [7],
                        "archive_serial_number": None,
                        "content": "Short text",
                    },
                    {
                        "id": 103,
                        "title": "Should Be Clamped",
                        "created": "2025-02-01",
                        "correspondent": 3,
                        "document_type": 2,
                        "tags": [7],
                        "archive_serial_number": None,
                        "content": "Ignored",
                    },
                ],
            },
        )

    _patch_paperless_transport(monkeypatch, server, _handler)

    async def _call() -> dict[str, Any]:
        async with Client(server.mcp) as client:
            result = await client.call_tool(
                "search_paperless_documents",
                {
                    "query": "tax",
                    "max_results": 10,
                    "max_chars_per_doc": 5000,
                    "correspondent_id": 3,
                    "tag_id": 7,
                    "document_type_id": 2,
                    "created_after": "2025-01-01",
                    "created_before": "2025-12-31",
                },
            )
            return result.data

    data = asyncio.run(_call())

    assert captured["path"] == "/api/documents/"
    assert captured["headers"]["authorization"] == "Token secret-paperless-token"
    assert captured["headers"]["accept"] == "application/json"
    assert captured["params"] == {
        "page_size": "2",
        "ordering": "-created",
        "query": "tax",
        "correspondent__id": "3",
        "tags__id__all": "7",
        "document_type__id": "2",
        "created__date__gte": "2025-01-01",
        "created__date__lte": "2025-12-31",
    }

    assert data["count"] == 3
    assert data["returned"] == 2
    assert data["char_cap_applied"] == 250
    assert len(data["documents"]) == 2
    assert data["documents"][0]["id"] == 101
    assert data["documents"][0]["document_type_id"] == 2
    assert data["documents"][0]["truncated"] is True
    assert len(data["documents"][0]["excerpt"]) == 250
    assert data["documents"][1]["truncated"] is False
    assert data["documents"][1]["excerpt"] == "Short text"


def test_search_paperless_documents_omits_blank_query(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fastmcp import Client

    server = _load_server(monkeypatch)
    captured_params: dict[str, str] = {}

    def _handler(request: httpx.Request) -> httpx.Response:
        captured_params.update(dict(request.url.params))
        return httpx.Response(200, json={"count": 0, "results": []})

    _patch_paperless_transport(monkeypatch, server, _handler)

    async def _call() -> dict[str, Any]:
        async with Client(server.mcp) as client:
            result = await client.call_tool(
                "search_paperless_documents",
                {"query": "   "},
            )
            return result.data

    data = asyncio.run(_call())
    assert "query" not in captured_params
    assert data["returned"] == 0


def test_get_document_by_id_pagination_and_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fastmcp import Client

    server = _load_server(monkeypatch)
    full_text = "".join(str(i % 10) for i in range(600))

    def _handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/documents/42/"
        return httpx.Response(
            200,
            json={
                "id": 42,
                "title": "Annual Brokerage Statement",
                "created": "2025-12-31",
                "correspondent": 9,
                "document_type": 4,
                "tags": [1, 5],
                "archive_serial_number": 120,
                "content": full_text,
            },
        )

    _patch_paperless_transport(monkeypatch, server, _handler)

    async def _call() -> dict[str, Any]:
        async with Client(server.mcp) as client:
            result = await client.call_tool(
                "get_document_by_id",
                {"document_id": 42, "offset": 200, "max_chars": 250},
            )
            return result.data

    data = asyncio.run(_call())
    assert data["id"] == 42
    assert data["title"] == "Annual Brokerage Statement"
    assert data["correspondent_id"] == 9
    assert data["document_type_id"] == 4
    assert data["tag_ids"] == [1, 5]
    assert data["archive_serial_number"] == 120
    assert data["total_chars"] == 600
    assert data["offset"] == 200
    assert data["has_more"] is True
    assert len(data["excerpt"]) == 250
    assert data["excerpt"] == full_text[200:450]


def test_get_document_by_id_handles_http_error_without_leaking_secret(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fastmcp import Client

    server = _load_server(monkeypatch)

    def _handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"detail": "Not found."})

    _patch_paperless_transport(monkeypatch, server, _handler)

    async def _call() -> dict[str, Any]:
        async with Client(server.mcp) as client:
            result = await client.call_tool("get_document_by_id", {"document_id": 999})
            return result.data

    data = asyncio.run(_call())
    assert data == {
        "error": "Paperless API returned HTTP 404",
        "status_code": 404,
    }
    assert "secret-paperless-token" not in str(data)


def test_list_paperless_taxonomy_and_network_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fastmcp import Client

    server = _load_server(monkeypatch)

    def _ok_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/correspondents/":
            return httpx.Response(
                200,
                json={"results": [{"id": 1, "name": "Acme Bank"}]},
            )
        if request.url.path == "/api/tags/":
            return httpx.Response(
                200,
                json={"results": [{"id": 2, "name": "Taxes"}]},
            )
        if request.url.path == "/api/document_types/":
            return httpx.Response(
                200,
                json={"results": [{"id": 3, "name": "Monthly Statement"}]},
            )
        return httpx.Response(404)

    _patch_paperless_transport(monkeypatch, server, _ok_handler)

    async def _call_taxonomy() -> dict[str, Any]:
        async with Client(server.mcp) as client:
            result = await client.call_tool("list_paperless_taxonomy", {})
            return result.data

    data = asyncio.run(_call_taxonomy())
    assert data == {
        "correspondents": [{"id": 1, "name": "Acme Bank"}],
        "tags": [{"id": 2, "name": "Taxes"}],
        "document_types": [{"id": 3, "name": "Monthly Statement"}],
    }

    def _error_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    _patch_paperless_transport(monkeypatch, server, _error_handler)
    err_data = asyncio.run(_call_taxonomy())
    assert err_data == {"error": "Unable to reach Paperless-ngx server"}
