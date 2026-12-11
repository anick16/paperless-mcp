# Paperless-ngx Read-Only MCP Server

Independent **Streamable HTTP** [Model Context Protocol (MCP)](https://modelcontextprotocol.io/) server for querying a [Paperless-ngx](https://docs.paperless-ngx.com/) archive from Open WebUI (with local models such as `gemma4:12b` in Ollama) or any MCP-compatible client.

All secrets, URLs, and custom instructions are decoupled from source code via environment variables or Docker secret files so this repository is safe to push to Git.

## Available Tools (Read-Only)

1. `list_paperless_taxonomy` — Lists correspondents, tags, and document types with their IDs.
2. `search_paperless_documents` — Searches OCR content and filters by `query`, `correspondent_id`, `tag_id`, `document_type_id`, `created_after` (`YYYY-MM-DD`), and `created_before` (`YYYY-MM-DD`), returning bounded OCR excerpts.
3. `get_document_by_id` — Fetches full metadata and paginated OCR text slices (`offset`, `max_chars`) for large multi-page documents.

---

## 1. Create a Dedicated Read-Only Paperless-ngx User

Especially for financial records, do **not** use an admin API token:

1. In Paperless-ngx, open **Settings → Users & Groups** (or Django Admin) and create a dedicated user (e.g., `mcp-reader`).
2. Grant **view-only** permissions (`view_document`, `view_correspondent`, `view_tag`, `view_documenttype`) and no add/change/delete permissions.
3. Log in as that user (or open its profile in Admin) and generate an **API Auth Token**.

---

## 2. Configure Secrets Safely on Ubuntu

### Option A: `.env` file (recommended for single-host Compose)

```bash
cp .env.example .env
chmod 600 .env
```

Edit `.env`:
- `PAPERLESS_URL`: Full HTTP/HTTPS URL to Paperless-ngx (e.g., `http://host.docker.internal:8000` or your internal LAN URL). Make sure the hostname/IP is listed in Paperless-ngx's `PAPERLESS_ALLOWED_HOSTS` (otherwise Django returns HTTP `400`).
- `PAPERLESS_API_TOKEN`: The read-only Paperless token from Step 1.
- `MCP_AUTH_TOKEN`: A strong random Bearer token (e.g. `openssl rand -hex 32`) required by clients connecting to `/mcp`.
- `MCP_INSTRUCTIONS` *(optional)*: Custom instructions for the LLM (for example, how to distinguish personal vs. corporate documents).

### Option B: Docker Compose File Secrets (`/run/secrets/`)

1. Create a `secrets/` directory (already ignored in `.gitignore` and `.dockerignore`):
   ```bash
   mkdir -p secrets && chmod 700 secrets
   printf '%s' 'YOUR_PAPERLESS_TOKEN' > secrets/paperless_api_token.txt
   openssl rand -hex 32 | tr -d '\n' > secrets/mcp_auth_token.txt
   chmod 600 secrets/*.txt
   ```
2. In `compose.yml`, uncomment the `PAPERLESS_API_TOKEN_FILE` / `MCP_AUTH_TOKEN_FILE` variables, the service-level `secrets:` list, and the top-level `secrets:` block, and remove `PAPERLESS_API_TOKEN` / `MCP_AUTH_TOKEN` from `environment:`.

---

## 3. Start and Verify

```bash
docker compose up -d --build
```

Check container health and logs:

```bash
docker compose ps
curl -fsS http://127.0.0.1:8015/health
# Expected: {"status":"ok"}
```

---

## 4. Connect Open WebUI + Ollama (`gemma4:12b`)

1. Sign in to **Open WebUI** as an Administrator.
2. Go to **Admin Panel → Settings → Integrations** (or **External Tools**).
3. Under **External Tool Servers**, click **Add Connection**:
   - **Type:** `MCP (Streamable HTTP)`
   - **URL:**
     - If Open WebUI runs on the same host via `open-webui_default` (recommended): `http://paperless-mcp:8000/mcp`
     - If fronted by Caddy: `https://mcp.example.com/mcp`
     - If Open WebUI runs on the **host** (`127.0.0.1`): `http://127.0.0.1:8015/mcp`
   - **Auth:** `Bearer`
   - **API Key / Token:** Paste the `MCP_AUTH_TOKEN` value from `.env`.
4. Save the connection, select your `gemma4:12b` Ollama model in a chat, and enable the `paperless-readonly` tool server in the chat's **Tools / Integrations** menu.

### Reverse Proxy (Caddy)

When exposing `/mcp` behind Caddy on the same host, disable response buffering with `flush_interval -1`:

```caddyfile
mcp.example.com {
    reverse_proxy 127.0.0.1:8015 {
        flush_interval -1
    }
}
```

### Claude Code / Antigravity

- **Claude Code:** copy `.mcp.example.json` to `.mcp.json` in your project (Claude Code expands `${MCP_AUTH_TOKEN}` from the environment), or run:
  ```bash
  claude mcp add --transport http paperless https://mcp.example.com/mcp \
    --header "Authorization: Bearer $MCP_AUTH_TOKEN"
  ```
- **Antigravity:** use `mcp_config.example.json` (`serverUrl` key).
- **Caddy `tls internal`:** Node-based clients do not trust Caddy's local CA. Copy `pki/authorities/local/root.crt` from Caddy's data directory to the client machine and set `NODE_EXTRA_CA_CERTS=/path/to/root.crt` before launching the client.

### Tips for Gemma 4 12B Context & Accuracy
- Keep `MAX_SNIPPET_CHARS=2000` and `MAX_RESULTS=5` (defaults) so tool outputs fit comfortably in local 12B context alongside conversation history.
- If a bank or tax PDF is truncated (`"truncated": true`), the model can call `get_document_by_id` with `offset=2000`, `4000`, etc. to read subsequent pages.

---

## 5. Running Tests

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/pytest -v
```
