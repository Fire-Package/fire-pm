# Fire PM (`OgonLabs/fire-pm`)

Fire PM is a lightweight, Linux-native process and application management platform providing a fast CLI, an interactive Terminal UI (TUI), a modern developer Web Dashboard, encrypted public HTTPS tunnels, and a persistent browser-based remote Web Terminal (`fire ssh`).

## Repository Architecture

```text
fire-pm/
├── app/                  # Core Bash Process Manager & CLI
│   ├── fire              # Main executable CLI engine
│   ├── ff-service        # Service status helper
│   └── fire_ssh.py       # Remote Web Terminal (PTY/WebSocket) persistent engine
│
├── web/                  # Full-stack Next.js Web UI & REST/SSE API
│   ├── src/              # React 19 UI, Next.js 15 App Router, Tailwind v4
│   │   ├── app/          # App routes, pages & API endpoints (/api/*)
│   │   ├── components/   # UI components (ProcessTable, LogViewer, etc.)
│   │   ├── hooks/        # SWR live polling and SSE log streaming hooks
│   │   └── lib/          # Services (Process, Log, Tunnel, System, Config, Auth)
│   ├── package.json
│   └── start.sh          # Standalone production runner
│
├── tui/                  # Python Textual Interactive Terminal Dashboard
│   ├── fire_tui.py       # Full-screen terminal dashboard
│   └── requirements.txt  # Python dependencies (textual)
│
├── assets/               # Screenshots across TUI, fire ssh, IDE, tunnels & web UI
├── tools/                # Developer utilities (upload_assets.py, etc.)
├── tests/                # Pytest & Node behavioral test suite
├── shared/               # Shared templates and configurations
│   ├── units/            # Systemd templates (e.g. fire-reload@.service)
│   ├── nginx/            # Nginx map & tunnel virtualhost configuration
│   └── config.example.json
│
├── install.sh            # Multi-distro atomic Linux installer
└── README.md             # Complete user guide & visual showcase
```

## Core Subsystems & Components

### 1. Process Management (`app/fire`, `systemd`)
- **Source of Truth:** All process state is managed directly by Linux `systemd`. The CLI, TUI, and Web backend never maintain duplicate state machines.
- **Unit Files:** Automatically generated and placed in `/etc/systemd/system/fire-<name>.service` (`0600`).
- **Interpreters & Resource Controls:** Built-in automatic runtime detection for Python (`venv` aware), Node.js, and Shell scripts, alongside `cgroups v2` limits (`--memory`, `--cpu`, `fire limit`), `--watch`/`--no-watch`, and `.path` hot-reloading (`--reload`).
- **Atomic Updates & Self-Repair (`fire update` / `fire repair`):** `fire update` defaults to `--no-web` unless `--with-web` is passed or `web/.next` already exists; `fire repair [--force] [--with-web]` (`fix` alias) cleans `.git` locks/broken rebases, stages atomic installs via `_atomic_install_file`, and restores completions.

### 2. Remote Web Terminal & Browser IDE (`app/fire_ssh.py`)
- **HTTP Transport & Batching:** Keeps `ThreadingHTTPServer` (`request_queue_size = 128`) standard HTTP endpoints cleanly separated from `/ws` binary/text PTY frames, using `POST /api/stat/batch` (`compute_path_stat_batch`), `compute_dir_suggest`, in-flight deduplication, and 10-second `cwdEntriesCache` to avoid request storms over reverse proxies.
- **Persistent PTY Engine & Multi-Tab Multiplexing:** PTY lifecycle is decoupled from WebSocket connections via `TerminalSession` and `TerminalSessionManager`. Supports independent PTY tabs (`token:tab_id`), multi-pane split layouts (`Alt+V`, `Alt+H`, `Alt+3`, `Alt+C`, `Alt+G`, `Alt+S`, `Alt+O`), process-aware title badges (`/proc/{fg_pgid}/comm`), locked `nano` titles (`lockedTitle`), `F12` browser DevTools pass-through, Asciinema `.cast` session recording, and 128 KB scrollback replay.
- **File Transfer & Selection Quick-Exec:** Drag-and-drop uploads directly into active `$PWD` (streamed multipart up to 500 MB) and text-selection non-PTY command runner (`POST /api/quick-exec`, `POST /api/quick-exec/kill`).
- **Terminal Links, Browser IDE & Previewers:** Detects local file paths, bare CWD entries, `file:line:col` stack traces, and `file://` URIs. Includes `#file-content-modal` with Highlight.js syntax highlighting, dual-layer editor (`Ctrl+S` atomic `POST /api/save`), IDE variable/identifier autocomplete (`Ctrl+Space` / typing), a draggable/resizable floating interactive terminal (`Alt+\`` with `float-*` session isolation excluded from `list_tabs()` and tab broadcasts), dedicated `nano` button, live `Follow` tailing, line-windowed pagination, HTML sandbox preview, GitHub Flavored Markdown + Mermaid diagram rendering (`Show Images`, `Hide Headers`, collapsible `Referenced Files & Media` strip), and interactive directory browser.
- **SQLite Database Explorer:** Automatically intercepts SQLite database files (`.db`, `.sqlite`, `.sqlite3`, `.db3`, etc.) to prevent raw binary dumping, providing an interactive database explorer (`#file-modal-db-wrap`) with table selector pills, schema inspection, tabular row viewer, and read-only SQL query runner powered by backend endpoints (`GET /api/db/tables`, `POST /api/db/query`).
- **PDF Document Viewer:** Intercepts `.pdf` documents in terminal stdout and file modals, routing to an in-tab PDF viewer (`#file-modal-pdf-wrap`). Streams document data via chunked `ReadableStream` tracking real-time byte progress against `Content-Length`, rendering from an in-memory `Blob` URL (`URL.createObjectURL`) with a 250ms fallback reveal to prevent Chromium plugin `onload` deadlocks, `AbortController` cancellation on modal close, and dedicated "Open in Tab" and "Download" buttons.
- **Media Preview Lightbox & Floating Player:** In-terminal preview for images (`.png`, `.jpg`, `.svg`, `.gif`), videos (`.mp4`, `.webm` with HTTP 206 Partial Content byte-range streaming), and audio tracks (`.mp3`, `.wav`, `.ogg`, `.flac`) with Picture-in-Picture (PiP), pan/zoom controls, and detached error handler lifecycle tracking.
- **Read-Only Session Sharing:** Cryptographically secure 256-bit share tokens (`ShareTokenManager`) with configurable TTLs (1h, 6h, 24h, or session lifespan). Read-only observers stream stdout and scrollback buffers in real time, while all stdin inputs, signals, resizing, and file transfers are strictly rejected and dropped on the server.
- **Signal Dispatching:** Fast loop / process interrupts (`Ctrl+C`, `Ctrl+Z`, `Ctrl+D`) resolve the active foreground process group via `os.tcgetpgrp` and dispatch direct kernel signals (`os.killpg`) to instantly break infinite stdout loops (e.g. `yes`).
- **Authentication & Security:** Salted PBKDF2-HMAC-SHA256 password hashing, brute-force IP rate limiting with loopback proxy header verification (5 attempts / 5-min lockout), 24-hour session tokens with dynamic HTTPS Secure cookies, WebSocket Origin validation against CSWSH, and 500MB chunked/streamed upload limits.
- **Tunnel Routing:** Automatically routes through custom Nginx domain tunnels when configured, or falls back to Cloudflare tunnels.

### 3. Public HTTPS Tunnels
- **Quick Tunnels:** Zero-configuration public URLs powered by `cloudflared` forced with `--protocol http2` over TCP port 443 to eliminate UDP QUIC packet loss and `ERR_QUIC_PROTOCOL_ERROR`.
- **Custom Domain Tunnels:** Self-hosted reverse proxy using Nginx dynamic port maps (`/etc/nginx/tunnels.map`) and wildcard virtualhosts (`*.yourdomain.com`).
- **Domain Normalization & Priority:** Fire PM automatically gives highest precedence to custom domains found in `/etc/fire-pm/config.json`, stripping duplicate sub-level prefixes.

### 4. Developer Web UI (`web/`)
- **Stack:** Next.js 15.5 App Router, React 19, Tailwind CSS v4.
- **API & Streaming:** REST endpoints for mutation, Server-Sent Events (SSE) for live Journalctl log streaming and process metrics polling.
- **Authentication:** Bcrypt password verification with JWT cookies (`httpOnly`, `Secure`, `SameSite=Strict`) and double-submit CSRF tokens.

## Key Development Commands

* **Run CLI:** `/usr/local/bin/fire list` / `fire doctor` / `fire tunnel list`
* **Remote Web Terminal:** `fire ssh` / `fire ssh --name "Prod" --daemon` / `fire ssh list` / `fire ssh close`
* **Run TUI:** `python3 tui/fire_tui.py`
* **Run Tests & Syntax Checks:** `pytest -q tests/` / `bash -n app/fire install.sh` / `python3 -m py_compile app/fire_ssh.py tui/fire_tui.py`
* **Web UI Dev (optional `--with-web`):** `cd web && pnpm dev` / `pnpm lint` / `pnpm build`
* **Web UI Production Start:** `fire start /opt/fire-pm/web/start.sh --name fire-web --env PORT=3000`
* **Update & Recover Fire PM:** `fire update` / `fire update --force` / `fire repair --force [--with-web]`

---

## Safe Command Execution & Human Intervention Policy

* **Whitelisted Safe Commands Only**: AI agents must strictly prioritize and limit execution to the safe, non-destructive commands whitelisted in `~/.gemini/antigravity-cli/settings.json` (e.g. `pnpm`, `systemctl status`, `systemctl reload nginx`, `curl`, `ss`, `dig`, `playwright-cli`, read-only file/directory inspections).
* **Strict Ban on Dangerous Commands**: NEVER execute dangerous or destructive commands autonomously, including but not limited to:
  - Arbitrary recursive deletions (`rm -rf *`, `rm -rf /`, or broad directory wipes)
  - Destructive Git operations (`git reset --hard`, `git clean -fd`, `git checkout -- .`, force-pushes)
  - Disruptive service kills, raw database drops, or mass process termination.
* **Mandatory Human Approval**: If a potentially dangerous, destructive, or high-risk command is ever genuinely required, STOP immediately, clearly present the command and explain the associated risks, and ask the user for explicit approval before proceeding.
