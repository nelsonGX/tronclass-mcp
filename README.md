# TronClass MCP Server

A local [Model Context Protocol (MCP)](https://modelcontextprotocol.io/) server for TronClass. It logs in with TronClass/CAS credentials, keeps an authenticated API session, and exposes course, homework, todo, grade, resource, calendar, submission, and peer-review tools to MCP clients such as Codex, Claude Desktop, and Hermes Agent.

> **Security note**: this repository does **not** include credentials. Pass `TRONCLASS_USERNAME` and `TRONCLASS_PASSWORD` through your MCP client environment or shell.

## Features

- CAS login flow for TronClass/FJU eLearn (`https://elearn2.fju.edu.tw` by default).
- Automatic session reuse and one retry after HTTP 401.
- Session tokens never appear in tool results: response headers are stripped server-side.
- Toolsets: `read`, `student` (default) or `all`, so a student server does not carry instructor/admin write tools.
- A "what's due" view across courses (homework, forums, questionnaires, exams), forum reading, course bulletins and read status.
- Slim, paginated results with plain-text descriptions, plus an explicit notice instead of silent truncation for oversized output.
- `download_file` returns text, xlsx rows per sheet, rendered PDF pages, pictures from PPTX slides, real base64 in chunks, or (over HTTP) a temporary link to the raw file.
- `raw_api` escape hatch for authenticated `/api/*` calls: GET/POST/PUT/PATCH/DELETE with JSON (object or list) or form bodies in the `student` toolset, GET-only in `read`. Accepts full TronClass URLs, never leaves the TronClass host, and never follows a redirect elsewhere with the session.
- Built-in frontend-discovered endpoint catalog: 248 endpoint patterns across 107 groups.
- File upload and homework submission helpers, including one-time upload links (`create_upload_link`) so a remote client can send large files with `curl` instead of base64.
- Peer-review / mutual-evaluation helpers.
- Unit tests for login/session behavior, catalog helpers, and MCP tool routing.

## Requirements

- [uv](https://docs.astral.sh/uv/) (it installs Python 3.11+ for you if needed)
- TronClass account credentials
- Python packages, installed by `uv sync` from `uv.lock`:
  - `mcp>=1,<2` (the server currently uses the MCP Python SDK v1 FastMCP API)
  - `pypdf` (PDF text extraction) and `pypdfium2` + `Pillow` (PDF page rendering)
  - `openpyxl` (xlsx rows)
  - `requests`

## Quick start

```bash
git clone git@github.com:JasonWu55/tronclass-mcp.git
cd tronclass-mcp
uv sync

export TRONCLASS_USERNAME='YOUR_STUDENT_ID'
export TRONCLASS_PASSWORD='YOUR_PASSWORD'
uv run tronclass_mcp.py
```

The server speaks MCP over stdio, so it is normally launched by an MCP client instead of run directly in a terminal.
For claude.ai on the web, run it over HTTP instead. See [claude.ai (web)](#claudeai-web).

## Configuration

Settings can come from the environment or from a `.env` file (copy `.env.example`). The file is read from the current directory or the folder containing `tronclass_mcp.py`, and real environment variables take precedence. On Windows PowerShell, set variables with `$env:TRONCLASS_USERNAME = 'YOUR_STUDENT_ID'` instead of `export`.

| Environment variable | Required | Default | Description |
|---|---:|---|---|
| `TRONCLASS_USERNAME` | Yes | — | TronClass/CAS username or student ID. |
| `TRONCLASS_PASSWORD` | Yes | — | TronClass/CAS password. |
| `TRONCLASS_BASE_URL` | No | `https://elearn2.fju.edu.tw` | TronClass base URL. |
| `TRONCLASS_TIMEOUT` | No | `30` | HTTP request timeout in seconds. |
| `TRONCLASS_VERIFY_TLS` | No | `true` | Set to `false`, `0`, `no`, or `off` to disable TLS verification. |
| `TRONCLASS_LOGIN_USER_AGENT` | No | mobile app UA | User-Agent for CAS login requests. |
| `TRONCLASS_API_USER_AGENT` | No | mobile/common UA | User-Agent for TronClass API requests. |
| `TRONCLASS_DOWNLOAD_DIR` | No | — | Folder where `download_file` may save files. Saving is disabled when unset. |
| `TRONCLASS_TOOLSET` | No | `student` | `read` (read-only tools), `student` (adds upload/submit homework, peer review, notes, personal calendar, mark read) or `all` (adds instructor/admin tools and unrestricted `raw_api`). Also `--toolset`. |
| `TRONCLASS_RAW_API_READ_ONLY` | No | `false` | Set to `true` to make `raw_api` GET-only in the `student` toolset too. |
| `TRONCLASS_RAW_API_WRITE_ALLOW` | No | — | For GET-only setups (`read` toolset or `TRONCLASS_RAW_API_READ_ONLY`): comma-separated `METHOD /api/path` patterns (`*` wildcard) that `raw_api` may still call, e.g. `POST /api/topics/*/replies`. |
| `TRONCLASS_DOWNLOAD_HOSTS` | No | TronClass host + `*.` its institution domain | Hosts `download_file(url=...)` may fetch, comma-separated; `*.example.edu` matches subdomains. |
| `TRONCLASS_DOWNLOAD_CACHE_SECONDS` | No | `600` | How long `download_file` keeps a fetched file in memory. The cache and the download links each hold up to 200 MB; the oldest entries are dropped first. `0` disables the cache. |
| `TRONCLASS_DOWNLOAD_LINK_SECONDS` | No | `900` | How long a `download_file(mode="link")` URL works. `0` disables links. |
| `TRONCLASS_UPLOAD_LINK_SECONDS` | No | `900` | How long a `create_upload_link` URL works. Each link takes one upload. `0` disables upload links. |
| `TRONCLASS_UPLOAD_MAX_MB` | No | `100` | Largest file an upload link accepts. The whole file is held in memory while it is passed on to TronClass. |
| `TRONCLASS_PUBLIC_URL` | No | from the request's `Host` / `X-Forwarded-Proto` | Public origin used in download and upload links, e.g. `https://my-tunnel.example.com`. Set it if your proxy rewrites the Host header. |
| `TRONCLASS_MAX_OUTPUT_CHARS` | No | `90000` | Results larger than this are replaced by an `output_truncated` notice with a preview. |
| `TRONCLASS_MCP_TRANSPORT` | No | `stdio` | `stdio` for local clients, `http` for remote clients such as claude.ai. |
| `TRONCLASS_MCP_HOST` | No | `127.0.0.1` | HTTP bind address. |
| `TRONCLASS_MCP_PORT` | No | `8000` | HTTP port. |
| `TRONCLASS_MCP_TOKEN` | HTTP only | — | Secret path segment. The endpoint is served at `/<token>/mcp`. |

## MCP client setup

Every client below starts the server with `uv run --directory /absolute/path/to/tronclass-mcp tronclass_mcp.py`, which uses the project's locked environment. If the client cannot find `uv` on its `PATH`, use the full path to the `uv` executable (`which uv`, or `where uv` on Windows). `--directory` also makes the server pick up the project's `.env` file.

### Codex CLI

```bash
codex mcp add tronclass \
  --env TRONCLASS_USERNAME=YOUR_STUDENT_ID \
  --env TRONCLASS_PASSWORD=YOUR_PASSWORD \
  -- uv run --directory /absolute/path/to/tronclass-mcp tronclass_mcp.py
```

Check the registration:

```bash
codex mcp list
codex mcp get tronclass
```

Remove it:

```bash
codex mcp remove tronclass
```

### Claude Desktop / generic MCP JSON

```json
{
  "mcpServers": {
    "tronclass": {
      "command": "uv",
      "args": ["run", "--directory", "/absolute/path/to/tronclass-mcp", "tronclass_mcp.py"],
      "env": {
        "TRONCLASS_USERNAME": "YOUR_STUDENT_ID",
        "TRONCLASS_PASSWORD": "YOUR_PASSWORD"
      }
    }
  }
}
```

### claude.ai (web)

claude.ai connects to remote MCP servers over Streamable HTTP, so the server has to be reachable at a public HTTPS URL.

1. Generate a secret token. Anyone with the URL can act as your TronClass account, so treat it like a password:

   ```bash
   python -c "import secrets; print(secrets.token_urlsafe(32))"
   ```

2. Start the server over HTTP:

   ```bash
   export TRONCLASS_USERNAME='YOUR_STUDENT_ID'
   export TRONCLASS_PASSWORD='YOUR_PASSWORD'
   export TRONCLASS_MCP_TOKEN='THE_TOKEN_FROM_STEP_1'
   uv run tronclass_mcp.py --transport http --port 8000
   ```

3. Expose it over HTTPS, for example with a Cloudflare quick tunnel:

   ```bash
   cloudflared tunnel --url http://127.0.0.1:8000
   ```

   A VPS behind a reverse proxy (Caddy or nginx with TLS) works too. For that setup, bind with `--host 0.0.0.0` or keep `127.0.0.1` and proxy to it.

4. In claude.ai, open **Settings → Connectors → Add custom connector** and enter:

   ```
   https://YOUR-TUNNEL-HOST/THE_TOKEN_FROM_STEP_1/mcp
   ```

   Leave the OAuth fields empty.

Files on your computer are not visible to a remote server, so `upload_file` (a path on the server) does not work from a remote client. Use one of these instead:

- `create_upload_link` (recommended, any size): returns a one-time URL under `/ul/...`. Send the raw file to it, then pass the returned `upload_id` to `submit_homework_uploads`:

  ```bash
  curl --fail-with-body -T ./answer.pdf "https://YOUR-TUNNEL-HOST/ul/<ticket>"
  ```

  The response is JSON with `upload_id`. If it gets lost, `get_upload_link_status` returns the result. This needs a client that can run `curl` or make an HTTP request (Claude Code, Codex, Claude with a code sandbox).
- `upload_file_content`: base64 content inside the tool call. Only practical for files of a few KB, because the whole file has to be written out as text by the model.

How upload links are protected: each link is a 256-bit random ticket, works for one successful upload, expires after `TRONCLASS_UPLOAD_LINK_SECONDS`, and is bound to the file name and parent chosen when it was created, so the uploader only sends bytes. A link only stores a file in your TronClass storage; it never submits homework. At most 20 unused links exist at once. Uploads over `TRONCLASS_UPLOAD_MAX_MB` are refused while streaming. If an upload to TronClass fails, the same link can be retried until it expires. Like download links, the URL does not contain your MCP token.

If a reverse proxy forwards only `/<token>/mcp`, also forward `/ul/` (PUT and POST), and raise its request body limit (nginx defaults to 1 MB: set `client_max_body_size 100m;`). Cloudflare's free plan caps a request at 100 MB, which matches the default limit.

To get a course file as-is, call `download_file` with `mode="link"`. It returns a URL under `/dl/...` on the same public host. The link expires after 15 minutes and does not contain your MCP token. If a reverse proxy forwards only `/<token>/mcp`, also forward `/dl/`. A Cloudflare quick tunnel forwards everything.

### Hermes Agent

Add a server entry to `~/.hermes/config.yaml`, then restart Hermes:

```yaml
mcp_servers:
  tronclass:
    command: "uv"
    args: ["run", "--directory", "/absolute/path/to/tronclass-mcp", "tronclass_mcp.py"]
    env:
      TRONCLASS_USERNAME: "YOUR_STUDENT_ID"
      TRONCLASS_PASSWORD: "YOUR_PASSWORD"
    timeout: 120
```

Hermes registers tools with the prefix `mcp_tronclass_`, for example `mcp_tronclass_list_todos`.

## Available tools

The toolset decides which tools are registered. Tools marked **student** need `TRONCLASS_TOOLSET=student` (the default) or `all`; tools marked **all** need `all`. To run a read-only server and a separate write server, start two instances with different `TRONCLASS_TOOLSET` values.

### Server and discovery

| Tool | Description |
|---|---|
| `server_info` | Version, changelog, toolset, tool count and configuration status. A version change means the client should reconnect. |
| `auth_status` | Log in if needed and return the authenticated session summary. |
| `resolve_url` | Turn a pasted TronClass link into course/activity/topic/exam/file IDs and look them up. |
| `endpoint_catalog` / `endpoint_groups` | Browse the frontend-discovered endpoint catalog. |
| `raw_api` | Call an authenticated `/api` endpoint no named tool covers: `path` (or a full TronClass URL), `method`, `params` (booleans sent as `true`/`false`, objects JSON-encoded), `json_body` (object or list) or `form_body`. Writes in the `student`/`all` toolsets; login, logout, session and password endpoints are refused. A 404 comes with a hint (most items live at `/api/activities/{id}`). |

### What's due, courses and activities

| Tool | Description |
|---|---|
| `list_due` | Due in the next N days across current courses: todo list + homework, forums, questionnaires and exams, each with a status (`todo`, `open`, `partial`, `done`). |
| `list_todos` | TronClass' own todo list (mostly unsubmitted homework), slim. |
| `list_my_courses` | Current-semester courses by default (`all_semesters`, `semester_id` to widen). |
| `get_course`, `list_semesters`, `list_recently_visited_courses` | Course and term metadata. |
| `list_course_activities` | Slim, paginated activities with exams merged in; `types`, `include_details`, `include_read_status`. |
| `list_activity_reads` | Your completion status per activity. |
| `get_activity`, `get_homework`, `list_exams`, `list_questionnaires`, `list_submissions` | Details. `list_exams(course_id=...)` lists a course's quizzes. |
| `mark_activity_read` (**student**) | Mark activities as read. |
| `list_courses_page`, `create_activity`, `update_activity`, `delete_activity`, `check_activity_delete`, `get_activity_dependencies`, `update_homework`, `create_exam`, `delete_exam`, `batch_delete_exams`, `create_submission` (**all**) | Instructor/admin operations. |

### Bulletins and forums

| Tool | Description |
|---|---|
| `list_course_bulletins` | Course announcements as plain text, newest first; one course or all current courses; `days` filter. |
| `list_forum_categories` | A course's discussion boards with topic IDs and reply counts. |
| `list_forum_topics` | Topics in a board, plain text, with unread counts. |
| `get_forum_topic` | A topic and a page of its replies (author, role, time, attachments); the class roster and student numbers are dropped. |
| `list_org_bulletins`, `list_org_bulletin_classifications` | Organization-wide bulletins. Create/update/delete are **all**. |

Posting forum replies has no named tool yet; see [Known gaps](#known-gaps).

### Files, uploads and submission

| Tool | Description |
|---|---|
| `list_activity_files` / `list_course_files` | Attached files. Pass an entry's `download_file_args` straight to `download_file`. |
| `download_file` | Fetch by `reference_id`, `upload_id` or `url` (signed links such as `mediaelearn2`); the server downloads the bytes itself. `mode`: `auto` (text; xlsx rows per sheet; images), `text`, `pages` (PDF pages rendered as images, PPTX slide pictures; up to 8 per call via `pages="1-4"`), `base64` (byte ranges via `byte_offset`/`next_offset`), `link` (HTTP transport only: a temporary URL that serves the raw file; anyone with the URL can download it until it expires). Fetched files are cached for a few minutes, so later chunks and modes don't download them again. |
| `upload_file` / `upload_file_content` (**student**) | Upload a file from the server's disk, or small base64 content; returns `upload.id`. |
| `create_upload_link` / `get_upload_link_status` (**student**) | HTTP transport only: a one-time URL that takes a file of any size by `curl -T FILE URL` and returns `upload_id`; the status tool reads the result back. |
| `submit_homework_uploads` (**student**) | Submit upload IDs to a homework activity (the activity ID from `list_course_activities`). |

### Peer review, calendar, notes, grades, resources

| Tool family | Tools |
|---|---|
| Peer review | `list_peer_review_todos`, `get_peer_submission`, `submit_peer_review_score` (**student**) |
| Calendar events | `list_calendar_events`; `create_calendar_event`, `update_calendar_event`, `delete_calendar_event` (**student**) |
| Calendar timetables (**all**) | `list_calendar_timetables`, `create_calendar_timetable`, `update_calendar_timetable` |
| Notes | `list_notes`; `create_note`, `update_note`, `delete_note` (**student**) |
| Grades | `list_grades` |
| Resource groups | `list_resource_groups`, `get_resource_group`, `list_resource_group_folders`, `list_resource_group_resources`; create/update/delete (**all**) |
| Entries | `list_entries` |

## Known gaps

- **Forum replies:** the reply endpoint has not been verified, so there is no `post_forum_reply` tool. Post through `raw_api` (the `student` toolset allows writes; on a GET-only setup allow exactly that call with `TRONCLASS_RAW_API_WRITE_ALLOW`). `POST /api/topics/*/replies` is a likely pattern but unverified; use the method and path that actually worked.
- **Class timetable:** `/api/calendar-timetables` returns 404 for FJU student accounts and courses carry no schedule (`classroom_schedule` is null), so there is no timetable tool.
- **`list_course_activities` 404s:** TronClass has intermittently returned 404 for valid courses. The tool retries once and returns a clear error with a hint.

## Examples

Call a raw endpoint through an MCP client:

```json
{
  "path": "/api/todos",
  "method": "GET"
}
```

List a course's homework and forums with descriptions:

```json
{
  "course_id": 123456,
  "types": ["homework", "forum"],
  "include_details": true
}
```

See slides with diagrams:

```json
{
  "reference_id": 32759416,
  "mode": "pages",
  "pages": "1-4"
}
```

Upload then submit homework:

1. Local server: call `upload_file` with the file path. Remote server: call `create_upload_link` with the file name, then `curl --fail-with-body -T ./file.pdf "<upload_url>"`.
2. Read the upload ID (`upload.id` from `upload_file`, `upload_id` from the curl response).
3. Call `submit_homework_uploads` with `activity_id` and `upload_ids`.

## Development

```bash
uv sync          # installs runtime + dev dependencies from uv.lock
uv run pytest -q
```

Add or upgrade dependencies with `uv add <package>` / `uv lock --upgrade-package <package>` and commit `uv.lock`.

The tests use fake sessions and do not contact TronClass.

## Documentation

- [`docs/tronclass-mcp-connection-guide.md`](docs/tronclass-mcp-connection-guide.md) — connection examples for MCP clients.
- [`docs/tronclass-api-complete.md`](docs/tronclass-api-complete.md) — generated endpoint notes and frontend-discovered API catalog summary.

## Troubleshooting

### Missing credentials

Set `TRONCLASS_USERNAME` and `TRONCLASS_PASSWORD` in your MCP client configuration or shell.

### MCP client cannot start the server

Verify that:

- The client can find `uv` (use its full path if not).
- `uv sync` completed successfully in the project folder.
- The `--directory` path is absolute and correct.
- Credentials are present in the MCP client environment.

### Login succeeds but API calls fail

The server retries once on HTTP 401. If failures continue, confirm that the account can log in through the TronClass web/mobile interface and that `TRONCLASS_BASE_URL` is correct.

### Some endpoints return 403, 404, or 500

The catalog includes frontend-discovered endpoints. Some are role-specific, require exact UI payloads, or are unavailable to student accounts. Use `endpoint_catalog` and `raw_api` to inspect and test the exact request shape.

### New tools do not show up

Remote clients cache the tool list. Compare `server_info.version` with the version you deployed and reconnect the connector if it is older.
