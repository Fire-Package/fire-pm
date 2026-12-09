<div align="center">

# 🔥 Fire PM

**Zero-daemon Linux `systemd` process manager, interactive Textual TUI, instant HTTPS tunnels, and an IDE-grade remote browser terminal.**

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Platform](https://img.shields.io/badge/Platform-Linux_systemd-orange.svg)](#prerequisites)
[![TUI](https://img.shields.io/badge/TUI-Python_Textual-green.svg)](#%EF%B8%8F-interactive-terminal-ui-tui)
[![Remote Terminal](https://img.shields.io/badge/Remote-fire_ssh_%2B_Browser_IDE-f97316.svg)](#-remote-web-terminal--browser-ide-fire-ssh)
[![OgonLabs](https://img.shields.io/badge/OgonLabs-fire--pm-111827.svg)](https://ogonlabs.com/fire-pm)

<p align="center">
  <a href="https://ogonlabs.com/fire-pm">Website</a> •
  <a href="#-quick-install">Quick Install</a> •
  <a href="#%EF%B8%8F-interactive-terminal-ui-tui">Terminal UI</a> •
  <a href="#-remote-web-terminal--browser-ide-fire-ssh">Remote Terminal &amp; IDE</a> •
  <a href="#-public-https-tunnels">Public Tunnels</a> •
  <a href="#%EF%B8%8F-cli-command-reference">CLI Reference</a> •
  <a href="#-architecture">Architecture</a> •
  <a href="#%EF%B8%8F-feature-comparison">Comparison</a>
</p>

<img src="assets/web-terminal.png" alt="Fire PM Split Web Terminal and Interactive File Hover Popover" width="100%" />

</div>

---

## ⚡ Why Fire PM?

Traditional process managers run a heavy background Node.js or Python daemon to track state that the Linux kernel already manages. **Fire PM** delegates lifecycle, supervision, cgroups resource enforcement, and structured logging directly to native **`systemd`** — giving you **0 MB daemon overhead** alongside modern developer tooling:

- **Native `systemd` + `cgroups v2` Engine**: Automatic runtime detection (Python + virtualenvs, Node.js, shell scripts, compiled binaries), `--watch` restarts, `--reload` file-change hot reloading, and live CPU/Memory quotas (`fire limit`).
- **Keyboard-First Terminal UI (`fire`)**: Full-screen Textual dashboard with multi-select, sortable telemetry, live log tailing, in-TUI systemd unit editor, and tunnel management.
- **IDE-Grade Remote Web Terminal (`fire ssh`)**: Multi-tab and split-pane xterm.js workspace over encrypted tunnels, complete with a browser code editor, IDE variable autocomplete, floating interactive shell, Mermaid/Markdown/HTML previewers, directory explorer, SQLite DB studio, and read-only session sharing.
- **Zero-Config Public HTTPS Tunnels (`fire tunnel`)**: Expose local ports instantly using Cloudflare Quick Tunnels (forced HTTP/2 over TCP 443) or custom wildcard Nginx subdomains.
- **Atomic Self-Updates & Recovery (`fire update` / `fire repair`)**: Clean staged binary replacement, automated git lock recovery, and shell completion syncing for Bash, Zsh, and Fish.

---

## 📦 Quick Install

### One-Line Automated Install

```bash
curl -fsSL https://ogonlabs.com/install.sh | sudo bash
```

*(Direct GitHub raw mirror: `curl -fsSL https://raw.githubusercontent.com/OgonLabs/fire-pm/main/install.sh | sudo bash`)*

### From Source

```bash
git clone https://github.com/OgonLabs/fire-pm.git
cd fire-pm
sudo ./install.sh
```

### Installer Flags & Profiles

| Flag / Env Var | Description |
| :--- | :--- |
| *(default)* / `--no-web` | Installs the lightweight core: CLI (`fire`), `ff-service`, Textual TUI, and `fire ssh` remote terminal/IDE. |
| `--with-web` / `FIRE_INSTALL_WEB=1` | Also builds and configures the optional Next.js 15 / React 19 Web Dashboard. |
| `--force` / `-f` | Force-resets local installation modifications when upgrading or repairing. |

### Prerequisites

- **OS**: Linux with `systemd` (Ubuntu 22.04+, Debian 12+, Fedora, RHEL/CentOS, Arch Linux).
- **Core Tools**: `bash`, `procps`, `iproute2`, `curl`, and Python 3.10+ (for Textual TUI and `fire ssh`).
- **Optional Web UI (`--with-web`)**: Node.js 22+ and `pnpm`.

---

## 🖥️ Interactive Terminal UI (TUI)

Run `fire` with no arguments to open the full-screen **Textual TUI**, updated asynchronously without blocking keystrokes:

```bash
fire
```

<p align="center">
  <img src="assets/tui-dashboard.png" alt="Fire PM Interactive Textual TUI Dashboard" width="100%" />
</p>

### TUI Keybindings

| Key | Action | Description |
| :---: | :--- | :--- |
| <kbd>s</kbd> | **Start / Stop** | Toggle execution state of selected services. |
| <kbd>r</kbd> | **Restart** | Restart the highlighted or multi-selected service(s). |
| <kbd>w</kbd> | **Toggle Watch** | Enable or disable automatic restart-on-exit watchdog. |
| <kbd>h</kbd> | **Toggle Hot-Reload** | Toggle `systemd` `.path` hot-reloading on script changes. |
| <kbd>m</kbd> | **Resource Limits** | Edit `MemoryMax` (e.g. `512M`, `1G`) and `CPUQuota` live. |
| <kbd>e</kbd> | **Edit Unit** | Open the built-in unit editor for `/etc/systemd/system/fire-*.service`. |
| <kbd>o</kbd> | **Open Script** | Open the managed target script in your editor. |
| <kbd>l</kbd> / <kbd>c</kbd> | **Logs / Clear Logs** | View live `journalctl` output or vacuum unit logs. |
| <kbd>v</kbd> | **Live Cockpit** | Open focused real-time telemetry cockpit for the service. |
| <kbd>i</kbd> | **Inspect** | Show full `systemd` properties, limits, and environment variables. |
| <kbd>t</kbd> | **Tunnels** | Open interactive tunnel manager modal (create/close tunnels). |
| <kbd>Space</kbd> | **Multi-Select** | Select multiple processes for batch start/stop/restart/delete. |
| <kbd>/</kbd> | **Search** | Filter processes incrementally by name or state. |
| <kbd>d</kbd> | **Delete** | Stop and remove a unit cleanly with confirmation modal. |
| <kbd>F5</kbd> / <kbd>q</kbd> | **Refresh / Quit** | Force immediate status reload or exit the TUI. |

---

## 🔒 Remote Web Terminal & Browser IDE (`fire ssh`)

`fire ssh` spins up a persistent, password-authenticated browser terminal and built-in file workspace — accessible anywhere via encrypted HTTPS tunnel with **zero extra server daemons**.

```bash
# Start interactive remote session (prompts for password)
fire ssh

# Start named daemon session with preset password or saved password
fire ssh --name "Production" --password mysecret123 --daemon

# Set persistent password, inspect active sessions, rename title, or stop
fire ssh password
fire ssh list
fire ssh title "Staging Box"
fire ssh close "Production"
```

### Browser IDE, File Workspace & Previews

Click any file path, directory, `file://` URI, `file:line:col` stack trace, or bare CWD filename directly in terminal stdout — paths are verified over batched HTTP stats (`POST /api/stat/batch`) with hover quick-actions (`View`, `Edit`, `nano`, `Copy`, `Download`) and a full-featured modal workspace:

<table>
<tr>
<td width="50%" align="center">
<b>✏️ Code Editor, IDE Suggest &amp; Floating Shell</b><br/>
<img src="assets/ssh-editor-ide.png" alt="Code Editor with IDE Variable Autocomplete and Floating Interactive Terminal" width="100%" /><br/>
<sub>Dual-layer Highlight.js editing (<code>Ctrl+S</code> atomic save), <code>Ctrl+Space</code> identifier autocomplete, <code>Ctrl+F</code> find bar, and a draggable/resizable floating terminal (<code>Alt+`</code>) with <code>📂 cd</code>.</sub>
</td>
<td width="50%" align="center">
<b>📐 Markdown Preview &amp; Mermaid Diagrams</b><br/>
<img src="assets/ssh-markdown-mermaid.png" alt="Rendered GitHub Markdown with Mermaid Flowchart and Callouts" width="100%" /><br/>
<sub>Sanitized GFM rendering, GitHub alert callouts, live Mermaid flowcharts/diagrams, <code>Code</code> / <code>Preview</code> toggle, <code>Show Images</code>, <code>Hide Headers</code>, and collapsible referenced media.</sub>
</td>
</tr>
<tr>
<td width="50%" align="center">
<b>🗂️ Interactive Directory Browser</b><br/>
<img src="assets/ssh-directory-browser.png" alt="Interactive Directory Browser with Breadcrumbs, Bookmarks, and Search" width="100%" /><br/>
<sub>Breadcrumbs, folder bookmarks, card/table toggle, <code>+ New</code> file/folder creation, rename/duplicate/delete, dotfiles toggle, sorting, and depth-3 recursive fuzzy search (<code>/</code>).</sub>
</td>
<td width="50%" align="center">
<b>🗄️ SQLite Database Explorer</b><br/>
<img src="assets/ssh-sqlite-explorer.png" alt="Interactive SQLite Database Explorer with Table Rows and SQL Query Runner" width="100%" /><br/>
<sub>Auto-intercepts <code>.db</code> / <code>.sqlite</code> / <code>.sqlite3</code> files with table row counts, schema inspection, cell click-to-copy, read-only SQL query runner, and CSV/JSON export.</sub>
</td>
</tr>
</table>

### Multi-Pane Sync, Session Sharing & Task Alerts

<table>
<tr>
<td width="50%" align="center">
<b>🔗 Read-Only Live Session Sharing</b><br/>
<img src="assets/web-terminal-share.png" alt="Read-Only Live Terminal Session Sharing Modal" width="100%" /><br/>
<sub>Issue time-boxed read-only links (1h, 6h, 24h, or session lifetime) with live viewer counts and one-click revocation.</sub>
</td>
<td width="50%" align="center">
<b>🔔 Task Alerts, Chimes &amp; Quick-Exec</b><br/>
<img src="assets/web-terminal-alerts.png" alt="Task Completion Alerts and Audio Chimes Panel" width="100%" /><br/>
<sub>Audio chimes &amp; browser notifications when commands running ≥ 3s finish, selection quick-exec runner, and live RTT ping telemetry.</sub>
</td>
</tr>
</table>

### Additional `fire ssh` Capabilities

- **Multi-Tab & Split Panes**: Drag-and-drop tab reordering, isolated PTY per tab, and instant split grids (Side-by-Side, Stacked, 3-Pane, 3-Column, 2×2 Quad).
- **Persistent PTY + Multi-Device Broadcast**: Closing the browser keeps shells running and replays **128 KB** scrollback buffer upon reattach across synced devices.
- **Line-Windowed Large Files & Live Follow**: Opens 10k+ line files safely via pagination (`Start/Load More/Full`), jumps straight to stack trace line numbers (`app.py:42`), and streams live logs via **Follow (`tail -f`)**.
- **Media, PDF & Binary Guards**: Pan/zoom image lightbox with folder gallery navigation (`‹`/`›`), chunked Blob PDF viewer, sandboxed HTML live render preview, and a 5 MB binary guard card for executables.
- **Session Recording & Search**: Record terminal sessions directly to Asciinema `.cast` files (`Rec`), search terminal scrollback (`Ctrl+Shift+F`), or drag-and-drop files onto the window to upload directly into `$PWD`.
- **Kernel Signal Dispatch & Auth Hardening**: Uses `tcgetpgrp` + `os.killpg` to deliver real kernel `SIGINT`/`SIGTSTP`/`EOF` to foreground process groups, salted `PBKDF2-HMAC-SHA256` (100,000 rounds), and 5-attempt IP lockout.

### `fire ssh` Keyboard Shortcuts

| Shortcut | Action |
| :--- | :--- |
| <kbd>Alt</kbd> + <kbd>T</kbd> / <kbd>W</kbd> | Open new tab / Close active shell tab (otherwise passes `Ctrl+W`) |
| <kbd>Alt</kbd> + <kbd>1</kbd>..`9` | Switch to tab 1–9 |
| <kbd>Alt</kbd> + <kbd>V</kbd> / <kbd>H</kbd> / <kbd>S</kbd> | Toggle Side-by-Side split / Top-Bottom split / Single view |
| <kbd>Alt</kbd> + <kbd>3</kbd> / <kbd>C</kbd> / <kbd>G</kbd> | Toggle 3-Pane (1 Left, 2 Right) / 3 Columns / 2×2 Quad Grid |
| <kbd>Alt</kbd> + <kbd>O</kbd> | Cycle focus between active split panes |
| <kbd>Ctrl</kbd> + <kbd>Shift</kbd> + <kbd>←</kbd> / <kbd>→</kbd> | Reorder active tab left/right |
| <kbd>Ctrl</kbd> + <kbd>Shift</kbd> + <kbd>F</kbd> | Search terminal scrollback buffer |
| <kbd>Alt</kbd> + <kbd>`</kbd> | Toggle floating interactive terminal inside the file viewer/editor |
| <kbd>Ctrl</kbd> + <kbd>S</kbd> / <kbd>Space</kbd> / <kbd>F</kbd> | Save file / Trigger IDE autocomplete / Find in file modal |
| <kbd>F11</kbd> / <kbd>F12</kbd> | Toggle terminal fullscreen / Open browser DevTools cleanly |

---

## 🌐 Public HTTPS Tunnels

Expose any local listening port over HTTPS directly from the CLI — supporting both instant Cloudflare Quick Tunnels and self-hosted Nginx wildcard routing.

<p align="center">
  <img src="assets/web-tunnels.png" alt="Fire PM Public HTTPS Tunnels Management" width="100%" />
</p>

```bash
# 1. Zero-Config Quick Tunnel (Cloudflare HTTP/2 over port 443)
fire tunnel open 3000
fire tunnel open 8080 --name api

# 2. Custom Domain Wildcard Tunnels (Nginx + your wildcard cert)
fire tunnel setup
fire tunnel open 8080 --name staging --provider custom
# Output: https://staging-tunnel.yourdomain.com

# List or close active tunnels by port or name
fire tunnel list --json
fire tunnel close api
```

| Feature | **Fire PM (Quick)** | **Fire PM (Custom)** | **ngrok (Free)** | **localtunnel** | **Tailscale Funnel** |
| :--- | :---: | :---: | :---: | :---: | :---: |
| **Setup / Account Required** | None | `fire tunnel setup` | Signup required | `npm install` | Tailscale login |
| **Custom Wildcard Domain** | No | Your domain | Paid only | No | No |
| **HTTP/2 Firewall Reliability** | Forced HTTP/2 TCP/443 | Native TLS | QUIC / HTTPS | Flaky | QUIC / HTTPS |
| **Rate / Tunnel Caps** | Cloudflare fair-use | Unlimited | 40 req/m, 1 tunnel | Unstable | Quota limits |
| **Built into Process Manager** | Yes | Yes | Standalone | Standalone | Standalone |

---

## ⌨️ CLI Command Reference

### Process Lifecycle

```bash
# Auto-detect runtime (Python venv, Node.js, Shell, binary) & run via systemd
fire start app.py --name api --env PORT=8080

# Load environment from .env file (explicit --env overrides file values)
fire start server.js --name api --env-file .env --env NODE_ENV=production

# Enforce kernel cgroup v2 resource limits & hot-reload on file changes
fire start worker.py --name worker --memory 512M --cpu 50% --reload

# Disable watchdog restart, skip boot autostart, run as non-root user, or forward flags
fire start task.sh --name batch --no-watch --no-startup --user www-data -- --dry-run

# Inspect process table (human or JSON)
fire list
fire status --json
```

### Control, Logs & Resource Limits

```bash
fire stop api                   # Stop unit (or `fire stop all`)
fire restart api                # Graceful unit restart
fire delete api                 # Remove unit (or `fire delete --stopped`)
fire limit api 1G 80%           # Update live cgroup memory & CPU limits (`none` clears)
fire info api                   # Show full unit metadata & env (`show` alias)
fire live api                   # Open focused live cockpit for one process
fire monit                      # Live refreshing process monitor

# Structured journalctl log streaming
fire logs api                   # Tail 100 lines with 180s timeout
fire logs api -n 50 -t 60       # Custom initial lines & duration timeout
fire logs api --no-timeout      # Stream indefinitely (--timeout 0)
fire flush api                  # Vacuum/flush unit logs (`flush all` for all units)
```

### Boot Persistence, Snapshots, Updates & Repair

```bash
# Boot persistence & state snapshots
fire startup api                # Enable systemd boot autostart (`all` supported)
fire unstartup api              # Disable boot autostart
fire save                       # Snapshot services to dump.json (`dump` alias)
fire restore                    # Restore services from dump.json (`resurrect` alias)

# Diagnostics, completions, upgrades & recovery
fire doctor                     # Run system, dependency, and systemd health audit
fire completion install         # Install completions for bash, zsh, or fish
fire update [--force]           # Self-update from GitHub main
fire repair --force             # Recover corrupted binaries, git locks, & completions
```

---

## 📊 Developer Web Dashboard *(Optional `--with-web`)*

If you prefer a full browser process dashboard in addition to `fire`, `fire tui`, and `fire ssh`, enable the Next.js 15 / React 19 / Tailwind CSS v4 dashboard with `./install.sh --with-web` or `fire repair --with-web`, then start it as a managed service:

```bash
fire start /opt/fire-pm/web/start.sh --name fire-web --env PORT=3000
```

<table>
<tr>
<td width="50%" align="center">
<b>🎛️ Telemetry Command Console</b><br/>
<img src="assets/web-dashboard.png" alt="Fire PM Web Dashboard Overview" width="100%" /><br/>
<sub>Fleet status cards, kernel host utilization, and system doctor diagnostics.</sub>
</td>
<td width="50%" align="center">
<b>⚙️ Fleet Process Registry</b><br/>
<img src="assets/web-processes.png" alt="Fire PM Web Process Registry" width="100%" /><br/>
<sub>Real-time table/card views with filtering, restart, limits, and quick logs.</sub>
</td>
</tr>
<tr>
<td width="50%" align="center">
<b>🚀 Visual Process Launcher</b><br/>
<img src="assets/web-launch-modal.png" alt="Fire PM Web Process Launcher Modal" width="100%" /><br/>
<sub>Configure runtime, working directory, env vars, watchdogs, and cgroups limits.</sub>
</td>
<td width="50%" align="center">
<b>📜 Live SSE Journalctl Streamer</b><br/>
<img src="assets/web-logs.png" alt="Fire PM Live SSE Log Streamer" width="100%" /><br/>
<sub>Zero-polling Server-Sent Events log tailing with search and auto-scroll.</sub>
</td>
</tr>
</table>

---

## ⚖️ Feature Comparison

| Capability | **Fire PM** | **PM2** | **Supervisord** | **Raw `systemd`** |
| :--- | :---: | :---: | :---: | :---: |
| **Underlying Engine** | Native **`systemd`** | Node.js daemon | Python daemon | Native **`systemd`** |
| **Background Daemon RAM** | **0 MB** | ~80–120 MB | ~30–50 MB | **0 MB** |
| **Live Kernel `cgroups v2` Limits** | Instant (`fire limit`) | Memory restart only | Manual `prlimit` | Manual unit edits |
| **Interactive Terminal UI (TUI)** | Built-in Textual TUI | Basic `pm2 monit` | None | None |
| **Remote Web Terminal & Browser IDE** | Built-in (`fire ssh`) | None | None | None |
| **Public HTTPS Tunnels** | Cloudflare Quick + Nginx | None | None | None |
| **Hot Reload on File Change** | `--reload` (`.path` unit) | `--watch` polling | None | Manual `.path` unit |
| **Boot Autostart & Snapshots** | Native `systemctl` + `save`/`restore` | `pm2 startup` + `save` | Custom init | Native `systemctl` |
| **Optional Web UI** | Next.js 15 (`--with-web`) | Paid (PM2 Plus) | Basic built-in HTML | Cockpit (separate) |

---

## 🏗️ Architecture

```mermaid
flowchart TD
    subgraph Interfaces["User Interfaces"]
        CLI["CLI Engine (app/fire)"]
        TUI["Textual TUI (tui/fire_tui.py)"]
        SSH["Web Terminal & IDE (app/fire_ssh.py)"]
        WEB["Optional Web UI (Next.js 15)"]
    end

    subgraph Kernel["Linux Kernel & System Layer"]
        SYSTEMD["systemd (Single Source of Truth)"]
        CGROUPS["cgroups v2 (Memory / CPU Quotas)"]
        JOURNALD["journald (Structured Logs)"]
        PTY["Kernel PTY Subsystem (tcgetpgrp / os.killpg)"]
    end

    subgraph Edge["Public Access & Tunnels"]
        CF["Cloudflare Quick Tunnels (HTTP/2)"]
        NGINX["Custom Wildcard Nginx Tunnels"]
    end

    CLI -->|systemctl / units| SYSTEMD
    CLI -->|set-property| CGROUPS
    CLI -->|journalctl| JOURNALD
    TUI -->|fire list --json & systemctl| SYSTEMD
    WEB -.->|execFile / SSE| SYSTEMD
    SSH -->|HTTP Batches + WS PTY| PTY
    CF -.->|HTTPS / WSS| SSH
    NGINX -.->|HTTPS / WSS| SSH
    SYSTEMD --> CGROUPS
    SYSTEMD --> JOURNALD
```

### Repository Layout

```text
fire-pm/
├── app/
│   ├── fire              # Main Bash CLI engine (lifecycle, cgroups, tunnels, repair)
│   ├── ff-service        # Fast service telemetry helper
│   └── fire_ssh.py       # Remote Web Terminal + Browser IDE (HTTP batches + WS PTY)
├── tui/
│   ├── fire_tui.py       # Python Textual interactive dashboard
│   └── requirements.txt  # Textual dependencies
├── shared/
│   ├── units/            # systemd templates (e.g., hot-reload path units)
│   ├── nginx/            # Wildcard custom tunnel reverse-proxy config
│   └── config.example.json
├── tests/                # Pytest & Node behavioral test suite
├── tools/                # Developer utilities (asset uploader)
├── assets/               # Real screenshots across TUI, fire ssh, IDE, tunnels & web UI
├── install.sh            # Multi-distro atomic Linux installer
├── CONTRIBUTING.md       # Contribution workflow
└── CHANGELOG.md          # Release & engineering history
```

---

## 🩺 Diagnostics & Recovery

Run automated environment and service diagnostics anytime:

```bash
fire doctor
fire doctor --json
```

If an upgrade is ever interrupted mid-install (SSH drop, broken git lock, or mismatched binaries), recover cleanly in one command:

```bash
fire repair --force
```

Manual `systemd` inspection always works alongside Fire PM:

```bash
systemctl status fire-<name>.service
journalctl -u fire-<name>.service -n 50 --no-pager
```

---

## 🔒 Security Highlights

- **Single Source of Truth**: Zero duplicate background databases; service units live cleanly under `/etc/systemd/system/fire-*.service` with strict `0600` credential/unit handling.
- **Hardened `fire ssh` Auth & Execution**: Salted `PBKDF2-HMAC-SHA256` (100,000 rounds), 5-attempt IP brute-force lockout, strict symlink-safe file operations, read-only query enforcement in SQLite explorer, and argument-vector process spawning.

---

## 🤝 Contributing & License

Contributions, bug reports, and pull requests are welcome! See [**CONTRIBUTING.md**](CONTRIBUTING.md) and [**CHANGELOG.md**](CHANGELOG.md).

Licensed under the **MIT License** — see [**LICENSE**](LICENSE).

---

<p align="center">
  Built by <a href="https://ogonlabs.com/fire-pm"><strong>OgonLabs</strong></a> • <a href="https://github.com/OgonLabs/fire-pm">GitHub</a>
</p>
