import asyncio
import logging
import os
from pathlib import Path
import time
from typing import Any, Optional

from fastmcp import FastMCP
import httpx
from starlette.requests import Request
from starlette.responses import JSONResponse

try:
    from fastmcp.server.auth import StaticTokenVerifier
except ImportError:  # pragma: no cover - FastMCP 2.11+ fallback
    from fastmcp.server.auth.providers.jwt import StaticTokenVerifier

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger("paperless-mcp")

DEFAULT_MCP_INSTRUCTIONS = (
    "Read-only Paperless-ngx archive tools. "
    "Always cite document IDs, titles, snippet and dates."
)


def _load_secret(env_var: str, *, required: bool = True) -> Optional[str]:
    """Load a secret from `<env_var>_FILE` first, then `<env_var>`."""
    file_env = f"{env_var}_FILE"
    secret_path = os.getenv(file_env, "").strip()
    if secret_path:
        path = Path(secret_path)
        if not path.is_file():
            raise RuntimeError(f"{file_env} points to a missing file: {secret_path}")
        value = path.read_text(encoding="utf-8").strip()
        if not value and required:
            raise RuntimeError(f"Secret file referenced by {file_env} is empty.")
        return value or None

    value = os.getenv(env_var, "").strip()
    if not value:
        if required:
            raise RuntimeError(
                f"Missing required secret: set {env_var} or {file_env}."
            )
        return None
    return value


def _load_paperless_url() -> str:
    """Validate and normalize the Paperless-ngx base URL."""
    url = os.getenv("PAPERLESS_URL", "").strip().rstrip("/")
    if not url:
        raise RuntimeError(
            "Missing required environment variable: PAPERLESS_URL "
            "(e.g. http://paperless-webserver:8000)."
        )
    if not (url.startswith("http://") or url.startswith("https://")):
        raise RuntimeError(
            "PAPERLESS_URL must include an http:// or https:// scheme."
        )
    return url


PAPERLESS_URL = _load_paperless_url()
PAPERLESS_TOKEN = _load_secret("PAPERLESS_API_TOKEN", required=True)
PAPERLESS_API_VERSION = os.getenv("PAPERLESS_API_VERSION", "").strip()
HARD_CHAR_CAP = max(200, int(os.getenv("MAX_SNIPPET_CHARS", "2000")))
HARD_RESULT_CAP = max(1, int(os.getenv("MAX_RESULTS", "5")))
HTTP_TIMEOUT_SECONDS = max(1.0, float(os.getenv("HTTP_TIMEOUT_SECONDS", "15")))
MCP_INSTRUCTIONS = (
    os.getenv("MCP_INSTRUCTIONS", "").strip() or DEFAULT_MCP_INSTRUCTIONS
)


def _build_auth() -> Optional[StaticTokenVerifier]:
    """Configure optional Bearer authentication for the MCP transport."""
    mcp_token = _load_secret("MCP_AUTH_TOKEN", required=False)
    if not mcp_token:
        logger.warning(
            "MCP_AUTH_TOKEN is not set; /mcp is unauthenticated. "
            "Bind to 127.0.0.1 or an internal Docker network only."
        )
        return None

    logger.info("Bearer token authentication enabled for /mcp endpoint.")
    return StaticTokenVerifier(
        tokens={
            mcp_token: {
                "client_id": "mcp-client",
                "scopes": ["paperless:read"],
            }
        }
    )


mcp = FastMCP(
    name="paperless-readonly",
    instructions=MCP_INSTRUCTIONS,
    auth=_build_auth(),
)


@mcp.custom_route("/health", methods=["GET"])
async def health_check(_request: Request) -> JSONResponse:
    """Lightweight liveness endpoint for Docker healthchecks."""
    return JSONResponse({"status": "ok"})


def _headers() -> dict[str, str]:
    accept = "application/json"
    if PAPERLESS_API_VERSION:
        accept = f"{accept}; version={PAPERLESS_API_VERSION}"
    return {
        "Authorization": f"Token {PAPERLESS_TOKEN}",
        "Accept": accept,
    }


async def _paperless_get(
    client: httpx.AsyncClient,
    path: str,
    params: Optional[dict[str, Any]] = None,
) -> tuple[Optional[dict[str, Any]], Optional[dict[str, Any]]]:
    """Perform a read-only GET against Paperless-ngx without leaking secrets."""
    try:
        resp = await client.get(
            f"{PAPERLESS_URL}{path}",
            headers=_headers(),
            params=params,
        )
        resp.raise_for_status()
        return resp.json(), None
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        logger.warning("Paperless GET %s failed with HTTP %d", path, status)
        return None, {
            "error": f"Paperless API returned HTTP {status}",
            "status_code": status,
        }
    except httpx.RequestError as exc:
        logger.warning("Paperless GET %s network error: %s", path, type(exc).__name__)
        return None, {"error": "Unable to reach Paperless-ngx server"}


@mcp.tool()
async def search_paperless_documents(
    query: Optional[str] = None,
    max_results: int = 5,
    max_chars_per_doc: int = 2000,
    correspondent_id: Optional[int] = None,
    tag_id: Optional[int] = None,
    document_type_id: Optional[int] = None,
    created_after: Optional[str] = None,
    created_before: Optional[str] = None,
) -> dict[str, Any]:
    """
    Search OCR-indexed documents in Paperless-ngx and return metadata plus bounded OCR excerpts.
    Filter by keywords, tax years, vendor names, taxonomy IDs, or YYYY-MM-DD dates.
    """
    t0 = time.perf_counter()
    limit = max(1, min(max_results, HARD_RESULT_CAP))
    char_cap = max(200, min(max_chars_per_doc, HARD_CHAR_CAP))

    params: dict[str, str | int] = {
        "page_size": limit,
        "ordering": "-created",
    }
    clean_query = (query or "").strip()
    if clean_query:
        params["query"] = clean_query
    if correspondent_id is not None:
        params["correspondent__id"] = correspondent_id
    if tag_id is not None:
        params["tags__id__all"] = tag_id
    if document_type_id is not None:
        params["document_type__id"] = document_type_id
    if created_after and created_after.strip():
        params["created__date__gte"] = created_after.strip()
    if created_before and created_before.strip():
        params["created__date__lte"] = created_before.strip()

    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT_SECONDS) as client:
        payload, err = await _paperless_get(client, "/api/documents/", params=params)
        if err is not None or payload is None:
            return err or {"error": "Empty response from Paperless-ngx"}

    results = []
    total_chars = 0
    for doc in payload.get("results", [])[:limit]:
        raw_content = (doc.get("content") or "").strip()
        truncated = len(raw_content) > char_cap
        excerpt = raw_content[:char_cap]
        total_chars += len(excerpt)
        results.append(
            {
                "id": doc.get("id"),
                "title": doc.get("title"),
                "created": doc.get("created"),
                "correspondent_id": doc.get("correspondent"),
                "document_type_id": doc.get("document_type"),
                "tag_ids": doc.get("tags", []),
                "archive_serial_number": doc.get("archive_serial_number"),
                "truncated": truncated,
                "excerpt": excerpt,
            }
        )

    elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
    logger.info(
        "tool=search_paperless_documents query=%r returned=%d chars=%d latency_ms=%.1f",
        clean_query or None,
        len(results),
        total_chars,
        elapsed_ms,
    )
    return {
        "count": payload.get("count", len(results)),
        "returned": len(results),
        "char_cap_applied": char_cap,
        "documents": results,
    }


@mcp.tool()
async def get_document_by_id(
    document_id: int,
    offset: int = 0,
    max_chars: int = 2000,
) -> dict[str, Any]:
    """
    Fetch full metadata and a windowed OCR slice for a specific Paperless-ngx document ID.
    Use offset to paginate safely through longer multi-page statements without blowing context.
    """
    t0 = time.perf_counter()
    char_cap = max(200, min(max_chars, HARD_CHAR_CAP))
    safe_offset = max(0, offset)

    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT_SECONDS) as client:
        doc, err = await _paperless_get(client, f"/api/documents/{document_id}/")
        if err is not None or doc is None:
            return err or {"error": "Empty response from Paperless-ngx"}

    raw_content = (doc.get("content") or "").strip()
    slice_text = raw_content[safe_offset : safe_offset + char_cap]
    elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)

    logger.info(
        "tool=get_document_by_id id=%d offset=%d chars=%d latency_ms=%.1f",
        document_id,
        safe_offset,
        len(slice_text),
        elapsed_ms,
    )
    return {
        "id": doc.get("id"),
        "title": doc.get("title"),
        "created": doc.get("created"),
        "correspondent_id": doc.get("correspondent"),
        "document_type_id": doc.get("document_type"),
        "tag_ids": doc.get("tags", []),
        "archive_serial_number": doc.get("archive_serial_number"),
        "total_chars": len(raw_content),
        "offset": safe_offset,
        "has_more": (safe_offset + char_cap) < len(raw_content),
        "excerpt": slice_text,
    }


@mcp.tool()
async def list_paperless_taxonomy() -> dict[str, Any]:
    """
    List available correspondents, tags, and document types with their IDs so searches can filter precisely.
    """
    t0 = time.perf_counter()
    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT_SECONDS) as client:
        (
            (corr_payload, corr_err),
            (tag_payload, tag_err),
            (type_payload, type_err),
        ) = await asyncio.gather(
            _paperless_get(client, "/api/correspondents/", params={"page_size": 200}),
            _paperless_get(client, "/api/tags/", params={"page_size": 200}),
            _paperless_get(client, "/api/document_types/", params={"page_size": 200}),
        )

    for err in (corr_err, tag_err, type_err):
        if err is not None:
            return err

    elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
    logger.info("tool=list_paperless_taxonomy latency_ms=%.1f", elapsed_ms)
    return {
        "correspondents": [
            {"id": c["id"], "name": c["name"]}
            for c in (corr_payload or {}).get("results", [])
        ],
        "tags": [
            {"id": t["id"], "name": t["name"]}
            for t in (tag_payload or {}).get("results", [])
        ],
        "document_types": [
            {"id": d["id"], "name": d["name"]}
            for d in (type_payload or {}).get("results", [])
        ],
    }


if __name__ == "__main__":
    mcp.run(
        transport="streamable-http",
        host=os.getenv("MCP_HOST", "0.0.0.0"),
        port=int(os.getenv("MCP_PORT", "8000")),
        path=os.getenv("MCP_PATH", "/mcp"),
    )
