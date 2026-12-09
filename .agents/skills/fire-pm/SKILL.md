---
name: fire-pm
description: >-
  Comprehensive guide and runbook for developing, operating, and troubleshooting Fire PM.
  Use when managing Linux systemd services, executing Fire PM CLI commands, operating the
  Python Textual TUI or `fire ssh` browser terminal/IDE, running `fire update`/`fire repair`,
  or configuring Cloudflare/Nginx reverse-proxy tunnels.
---

# Fire PM Skill Guide

Fire PM (`OgonLabs/fire-pm`) is a Linux-native process supervisor and application management platform providing a zero-daemon CLI (`app/fire`), a Python Textual Terminal UI (`tui/fire_tui.py`), a browser-based Remote Web Terminal & IDE (`app/fire_ssh.py`), public HTTPS tunnels, and an optional Next.js 15 Web Dashboard (`web/`, enabled with `--with-web`).

---

## Architectural Rules & Key Paths

1. **systemd is the Single Source of Truth**:
   - Never introduce secondary state databases or caches.
   - CLI, TUI, and optional Web UI inspect status by querying `systemd` or `fire list --json`.
2. **Safe Subprocesses**:
   - Execute system commands using argument vectors (`subprocess.run([...])`, `execFile`/`spawn`). Never interpolate raw shell strings on untrusted inputs.
3. **HTTP + PTY Separation in `fire_ssh.py`**:
   - Keep `ThreadedHTTPServer` (`request_queue_size = 128`) standard HTTP endpoints cleanly separated from `/ws` PTY frames; rely on `POST /api/stat/batch`, in-flight deduplication, and `cwdEntriesCache` instead of multiplexing RPCs inside `/ws`.
   - Auxiliary floating terminals (`float-*`) must stay excluded from `list_tabs()` and broadcast syncing.
4. **Core File Locations**:
   - Repository & Website: `https://github.com/OgonLabs/fire-pm` / `https://ogonlabs.com/fire-pm`
   - One-line Installer: `curl -fsSL https://ogonlabs.com/install.sh | sudo bash` (GitHub raw fallback: `https://raw.githubusercontent.com/OgonLabs/fire-pm/main/install.sh`)
   - Master configuration: `/etc/fire-pm/config.json`
   - SSH credential hash: `/etc/fire-pm/ssh-auth.json`
   - Generated unit files: `/etc/systemd/system/fire-*.service` (`0600`)
   - Active tunnel descriptors: `/tmp/fire-tunnels/`
   - Nginx tunnel map & vhost: `/etc/nginx/tunnels.map`, `/etc/nginx/conf.d/fire-tunnel.conf`

---

## CLI Operations Reference

### Process Lifecycle

```bash
# Start a script or binary as a managed service
fire start <script_or_binary> --name <service_name> [--env KEY=VALUE] [--env-file .env] [--watch|--no-watch] [--reload]

# Start with cgroups v2 resource limits
fire start app.py --name api --memory 512M --cpu 50%

# Load environment from a .env file (explicit --env flags override file values)
fire start app.py --name api --env-file .env --env DEBUG=true

# List all services with status, CPU, memory, uptime, and port
fire list
fire list --json
fire status --json

# Inspect service details
fire info <service_name>   # alias: fire show <service_name>

# View / tail real-time journalctl logs (default 180s timeout, custom -t <sec>, or --timeout 0 / --no-timeout)
fire logs <service_name>
fire logs <service_name> --lines 15
fire logs <service_name> -n 15 --timeout 60
fire logs <service_name> --no-timeout
fire live <service_name>

# Flush / clean accumulated service logs
fire flush <service_name|all>

# Stop, restart, or delete a service
fire stop <service_name|all>
fire restart <service_name>
fire delete <service_name|--stopped>

# Update memory and CPU limits on an existing service (`none` removes limit)
fire limit <service_name> <memory_limit> [cpu_percent]
# Example: fire limit api 1G 80%

# Real-time process monitor & diagnostics
fire monit
fire doctor [--json]

# Toggle boot autostart persistence
fire startup <service_name|all>
fire unstartup <service_name|all>

# Start without boot persistence
fire start app.py --name test --no-startup

# Snapshot & restore processes (/etc/fire-pm/dump.json)
fire save [path]       # alias: fire dump
fire restore [path]    # alias: fire resurrect

# Shell completions (bash, zsh, fish)
fire completion install

# Self-update & atomic recovery (updates default to --no-web unless --with-web or existing build)
fire update [--force] [--with-web]
fire repair [--force] [--with-web]   # alias: fire fix
```

### Reverse-Proxy Tunnels

```bash
# Open a zero-config Quick Tunnel (Cloudflare forced HTTP/2 on TCP 443)
fire tunnel open <port> [--name <name>]

# Open a tunnel using your custom wildcard Nginx domain (requires prior setup)
fire tunnel open <port> [--name <name>] --provider custom

# Interactive wizard to configure custom domain, SSL certs, and Nginx
fire tunnel setup

# List or close active tunnels (by port or name)
fire tunnel list [--json]
fire tunnel close <port|name>
```

**Provider priority:** CLI `--provider` flag > `tunnel.provider` in `/etc/fire-pm/config.json` > fallback to `quick`.

### Remote Web Terminal & Browser IDE (`fire ssh`)

```bash
# Start remote web terminal over secure HTTPS tunnel
fire ssh [start] [--name <session_name>] [--password <secret>] [--daemon]

# Set or update persistent default password (salted PBKDF2-HMAC-SHA256)
fire ssh password

# Manage running sessions
fire ssh list
fire ssh title [port] "<new-title>"
fire ssh restart [port|name]
fire ssh close [port|name|all]
```

**Key Browser IDE & Terminal Features (`app/fire_ssh.py`):**
- Split views (`Alt+V`, `Alt+H`, `Alt+3`, `Alt+C`, `Alt+G`, `Alt+S`, `Alt+O`), tab switching (`Alt+1..9`), drag reorder, `F11` fullscreen, and `F12` browser DevTools pass-through.
- In-modal viewer/editor (`#file-content-modal`) with Highlight.js editing (`Ctrl+S` → `POST /api/save`), `Ctrl+Space` identifier autocomplete, floating interactive terminal (`Alt+\`` with `📂 cd`), `Ctrl+F` file search, `Follow` tail mode, locked `nano` tab launch, GitHub Markdown + Mermaid diagram rendering (`Show Images`, `Hide Headers`, collapsible `Referenced Files & Media`), HTML sandbox preview, interactive directory browser, and SQLite DB explorer.
- Terminal stdout quick-exec selection runner (`POST /api/quick-exec`), Asciinema `.cast` recording, scrollback search (`Ctrl+Shift+F`), drag-and-drop upload, media gallery lightbox, chunked PDF streaming viewer, and read-only session share links (`1h` / `6h` / `24h` / session).

---

## Subsystem Development & Testing Workflows

### 1. Verification & Test Suite (Run After Every Edit)

```bash
bash -n /root/fire-pm/app/fire /root/fire-pm/install.sh
python3 -m py_compile /root/fire-pm/app/fire_ssh.py /root/fire-pm/tui/fire_tui.py
pytest -q /root/fire-pm/tests/
```

### 2. Terminal UI (`tui/`)

```bash
pip install -r tui/requirements.txt
python3 tui/fire_tui.py
```

### 3. System Installer (`install.sh`)

```bash
# Lightweight default (CLI + TUI + fire ssh)
sudo ./install.sh --no-web

# Full stack including Next.js 15 Web Dashboard (if Node 22 + pnpm installed)
sudo ./install.sh --with-web
```

### 4. Optional Web Dashboard (`web/`)

```bash
cd web
pnpm install      # Do not use npm/yarn
pnpm dev          # Port 3000
pnpm lint
pnpm build
./start.sh
```

---

## Troubleshooting & Recovery

1. **Broken or interrupted install / update / stale git locks**:
   ```bash
   fire repair --force
   ```
2. **Verify service unit configuration & logs**:
   ```bash
   systemctl status fire-<service_name>.service
   journalctl -u fire-<service_name>.service -n 50 --no-pager
   sudo systemctl daemon-reload
   ```
3. **Check overall environment health score**:
   ```bash
   fire doctor
   ```
