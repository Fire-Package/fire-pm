# Changelog

All notable changes to the Fire PM project are documented in this file.

Format: `[YYYY-MM-DD]{HH:mm:ss} Title: Description #optional extra notes` (Timestamps in Asia/Kolkata)

---

## [Unreleased]

### Added
* Add floating, draggable, and resizable interactive terminal panel (`Alt+\``) inside `#file-content-modal` (`#floating-terminal-panel`) with `float-*` auxiliary PTY session isolation (`list_tabs` / broadcast exclusion), `📂 cd` to current file directory, minimize/restart controls, and IDE-like variable/identifier autocomplete popup (`Ctrl+Space` / typing) in the code editor.
* Add live Mermaid diagram rendering (`flowchart`, sequence, state, etc.) with interactive source toggles in Markdown preview, global `Hide Headers` toggle (`#file-modal-hide-headers-btn`) for embedded image bars, badge-image detection, and clickable collapsible `Referenced Files & Media` strip (collapsed by default).
* Add `fire repair [--force] [--with-web]` (`fix` alias) CLI command and harden `fire update` + `install.sh` with atomic temporary-file installs (`_atomic_install_file`), `.git` lock/rebase cleanup (`_clean_git_locks`), default `--no-web` update fast-path, and `F12` browser DevTools keybinding pass-through in `fire_ssh.py`.
* Add `POST /api/stat/batch` and shared `compute_path_stat_batch` / `compute_dir_suggest` helpers alongside client-side in-flight request deduplication, 10-second `cwdEntriesCache`, and `ThreadedHTTPServer.request_queue_size = 128` to eliminate UI stalls without relying on WebSocket RPC multiplexing.

### Changed
* Migrate repository, installer, CLI update/repair clone targets, documentation, and issue templates to `OgonLabs/fire-pm` (`https://ogonlabs.com/fire-pm` and `https://ogonlabs.com/install.sh`).
* Rewrite `README.md` from scratch with fresh real screenshots covering Textual TUI (`assets/tui-dashboard.png`), split `fire ssh` terminal & hover actions (`assets/web-terminal.png`), code editor + IDE autocomplete + floating terminal (`assets/ssh-editor-ide.png`), Markdown/Mermaid preview (`assets/ssh-markdown-mermaid.png`), directory browser (`assets/ssh-directory-browser.png`), SQLite explorer (`assets/ssh-sqlite-explorer.png`), and sanitized `example.com` read-only session sharing & alerts previews.

### Fixed
* Fix `ReferenceError: tabId is not defined` inside `setupTabEvents(tab)` -> `t.onData` when pressing `Enter` (`\r` / `\n`) by passing `tab.id` to `scheduleCwdEntriesRefresh` so keystrokes always forward over `tab.socket.send`.
* Fix `nano` tab title corruption (`lockedTitle` / `awaitingCommandStart`), prevent premature image preview rendering while in Markdown `Code` mode, and improve path/image reference detection across Markdown previews.
* Fix interactive WebSocket loop in `fire_ssh.py` so session logout and expiration terminate active sockets cleanly, remove global `waitpid(-1)` signal reaping that could steal `quick-exec` exit codes, drain buffered PTY output on shell exit, and prevent `_reaper_loop` crashes on mocked test sessions.
* Allow line-windowed (`start_line`/`end_line`/`line`) and live tail (`offset`) `/api/view` requests to inspect files larger than 5 MB safely, enforce bounded line windows, stream `multipart/form-data` uploads directly to disk instead of buffering 500 MB in RAM, and validate `Content-Length` bounds across all `POST` endpoints.
* Harden `/api/file-op` symlink handling (`rename`/`delete` act on symlinks rather than their targets) and expand protected system directory checks, escape SQLite table names in `/api/db/tables`, sanitize rendered Markdown preview HTML, and replace nested card `<button>` elements in the directory grid view.
* Implement `--memory`, `--cpu`, `--watch`/`--no-watch`, and `--reload` flag parsing in `app/fire` `start`, fix `command_needs_root` escalation for default custom tunnels and `tunnel close`, tighten `fire ssh` port boundary matching, pass CLI parameters to inline Python safely via `sys.argv`, and support `FIRE_SSH_PASSWORD` via environment variable.
* Persist strong generated `jwtSecret` values in `web/src/lib/config.ts`, enforce JWT structure/expiration checks in `web/src/middleware.ts`, resolve CLI binary paths consistently across `ProcessService` and `TunnelService`, enforce `0600` permissions on unit/path files, and avoid passing SSH passwords via CLI argv from `SshService`.
* Fix TUI memory unit parsing (`KB`/`MB`/`GB`/`TB`) and watchdog toggling for non-`always` restart policies in `tui/fire_tui.py`.
* Remove stale `AgyMicBridge` section from `AGENT.md` and update Node.js prerequisite to `22+` in `README.md`.
* Fix syntax error in web terminal HTML template script caused by an extra closing brace, which broke client-side script execution and prevented authentication/login.
* Fix terminal link detection for trailing slash directory paths (e.g. `/root/fire-package-pm/tests/` or `/root/fire-package-pm/app/`) by updating regex lookahead boundaries and normalizing trailing slashes during candidate path validation ([#156](https://github.com/Fire-Package/fire-pm/issues/156), [#157](https://github.com/Fire-Package/fire-pm/pull/157)).
* Prevent Out of Memory (OOM) browser crashes when inspecting executable (.exe, ELF, DLL) and oversized binary files by enforcing a 5 MB limit on `/api/view`, detecting binary magic headers, skipping heavy syntax highlighting on large files, and presenting a dedicated in-modal binary card with download action ([#154](https://github.com/Fire-Package/fire-pm/issues/154)).
* Fix blank viewport in PDF viewer modal by relocating container into file modal viewport ([#149](https://github.com/Fire-Package/fire-pm/issues/149)).
* Fix PDF viewer loading hang on Chromium browsers and replace fake interval loading bar with real-time chunked stream progress tracking and in-memory Blob rendering ([#147](https://github.com/Fire-Package/fire-pm/issues/147)).
* Fix video preview backdrop stuck in foreground when toggling Picture-in-Picture (`PiP`) mode by automatically closing modal and clearing blocking backdrops on `enterpictureinpicture` while keeping PiP active.
* Prevent fatal operating-system-wide `kill(-1, SIGTERM)` signal broadcast in process management by enforcing strict `proc.pid > 1` and `pgid > 1` checks before executing `os.killpg()`, falling back safely to `proc.terminate()`.
* Fix Highlight.js CDN URLs using cdnjs and remove CSS color override to enable syntax highlighting in file modal ([#138](https://github.com/Fire-Package/fire-pm/issues/138)).
* Fix `ReferenceError: metaEncoding is not defined` in file content modal by declaring `metaEncoding` in `openFileContentModal` ([#136](https://github.com/Fire-Package/fire-pm/issues/136)).
* Fix blank white screen when toggling between Code and Preview modes in file content modal by tracking explicit modal file types, stripping fragments/queries universally in path cleaning, ensuring reliable iframe srcdoc reloading, and scoping dark theme wrapper styles ([#132](https://github.com/Fire-Package/fire-pm/issues/132)).
* Prevent media preview modal error listener leaks and async request collisions by nullifying callbacks, resetting media sources via attribute removal, and sequencing preview requests ([#124](https://github.com/Fire-Package/fire-pm/issues/124)).
* Verify filesystem path existence asynchronously before registering terminal links, treating non-existent files and colon-prefixed text (e.g. `h:AGENT.md`) as normal text, and remove redundant `cat` tab spawning in favor of the in-tab file viewer ([#120](https://github.com/Fire-Package/fire-pm/issues/120)).
* Fix line numbers whitespace collapsing and viewport overflow in in-tab file content modal, ensuring sticky left alignment, 1:1 line height match, and proper display for multi-hundred line files.
* Stream downloads natively via the browser and package folders only, removing client-side memory buffering, "Preparing..." delays, and preventing files from receiving a .zip extension ([#112](https://github.com/Fire-Package/fire-pm/issues/112), [#113](https://github.com/Fire-Package/fire-pm/pull/113)).
* Allow JSON and HTML file downloads without triggering false-positive client-side error handling on HTTP 200 ([#110](https://github.com/Fire-Package/fire-pm/issues/110)).
* Fix file path resolution (`~`, relative paths, and active shell CWD fallback) and eliminate unexpected HTML error file downloads in Fire SSH download and upload modals ([#108](https://github.com/Fire-Package/fire-pm/issues/108)).
* Resolve conflict between tab reordering and drag-and-drop file upload overlay in Fire SSH, preventing internal tab dragging from triggering the upload overlay and allowing external files dropped over the tab bar to bubble to the file upload modal ([#102](https://github.com/Fire-Package/fire-pm/issues/102), [#103](https://github.com/Fire-Package/fire-pm/pull/103)).
* Isolate custom tunnel Nginx `server_name` strictly to `~^[a-z0-9]{8,10}-tunnel\.` subdomains to prevent hijacking apex domains or conflicting with existing virtual hosts ([#100](https://github.com/Fire-Package/fire-pm/issues/100), [#101](https://github.com/Fire-Package/fire-pm/pull/101)).
* Prevent dual split terminal panes from physically flipping positions on screen when clicking panes or switching tabs ([#98](https://github.com/Fire-Package/fire-pm/issues/98), [#99](https://github.com/Fire-Package/fire-pm/pull/99)).

### Added
* *(Earlier releases)*
* Add embedded image, file, and text snippet previews across Markdown, HTML, and code/text file modals in `fire_ssh.py`, including a persisted global `Show Images` toggle, per-image expand/collapse cards, clickable file/path links with inline snippet drawers, a collapsible referenced-assets strip, and Back navigation history across opened modal targets.
* Add GitHub Actions CI workflow (`.github/workflows/ci.yml`) running bash/Python syntax checks, `pytest` regression suite, and Web TypeScript verification, alongside regression tests for SSH streaming, upload bounds, symlink safety, CLI flags, and TUI memory parsing.
* Add directory compact list/table view toggle, in-modal file management (touch, mkdir, rename, delete, duplicate, drag-and-drop upload), in-modal code/editor find bar (Ctrl+F), directory bookmarks and quick shortcuts, live log tail follow mode (tail -f), and terminal scrollback search with xterm-addon-search (Ctrl+Shift+F) ([#160](https://github.com/Fire-Package/fire-pm/issues/160), [#161](https://github.com/Fire-Package/fire-pm/pull/161)).
* Add dotfiles visibility toggle, multi-criteria sorting (Name, Size, Date, Type), recursive depth-3 fuzzy search with keyboard navigation (`/` and `Esc`), and subdirectory/file/image count stats on folder cards in directory browser ([#158](https://github.com/Fire-Package/fire-pm/issues/158), [#159](https://github.com/Fire-Package/fire-pm/pull/159)).
* Add folder file counter and arrow-key gallery navigation to media preview lightbox with on-screen `‹` / `›` buttons and click-to-browse folder badge ([#156](https://github.com/Fire-Package/fire-pm/issues/156), [#157](https://github.com/Fire-Package/fire-pm/pull/157)).
* Add `file:line` stack trace recognition, target line jump/highlight badge, and backend line range windowing with lazy line pagination to file content viewer, preventing browser lag and crashes on 10k–20k line files ([#156](https://github.com/Fire-Package/fire-pm/issues/156), [#157](https://github.com/Fire-Package/fire-pm/pull/157)).
* Return to folder preview when closing a file opened from directory browser instead of closing the entire modal window ([#152](https://github.com/Fire-Package/fire-pm/issues/152)).
* Add text selection quick-actions menu ("Run Command" and "Copy") in Fire SSH web terminal and lightweight non-PTY command runner dialog with streamed output via `POST /api/quick-exec` and cancellation via `POST /api/quick-exec/kill`.
* Add orphan daemon auto-sweep in `fire ssh close` and pre-emptive port recovery in `fire ssh start`, reliably terminating unrecorded `fire_ssh.py` processes and persisting session PIDs immediately upon startup.
* Add flexible table layout, text wrap/expand toggle, click-to-copy cell values, and CSV/JSON query result export with quick LIMIT selectors (50, 100, 500) to SQLite database explorer ([#144](https://github.com/Fire-Package/fire-pm/issues/144)).
* Add live syntax highlighting while typing/editing in file modal code editor with synchronized dual-layer syntax rendering, and introduce interactive SQLite database explorer for .db/.sqlite/.sqlite3 files featuring table listing, schema inspection, tabular row data, and read-only query runner ([#142](https://github.com/Fire-Package/fire-pm/issues/142)).
* Add direct in-modal file editor in file content modal with `[ ✏️ Edit ]`, `[ 💾 Save ]` (Ctrl+S), `[ ✕ Cancel ]`, dynamic line numbering textarea, and authenticated atomic `POST /api/save` endpoint, alongside dedicated `[ 📟 nano ]` terminal tab button ([#140](https://github.com/Fire-Package/fire-pm/issues/140)).
* Add active tab CWD directory entry cache and bare directory/file name recognition in terminal output, allowing folders like `Desktop` or `fire-package-pm` without slashes to be hovered and browsed ([#138](https://github.com/Fire-Package/fire-pm/issues/138)).
* Add syntax highlighting in file content modal using Highlight.js for Python, JavaScript/Node.js, TypeScript, JSON, Bash, YAML, HTML, CSS, C/C++, Rust, Go, and more, with GitHub Dark theme and Markdown fenced code blocks highlighting support.
* Add interactive folder browser to file content modal: clicking a directory in the terminal opens an in-modal file browser with breadcrumb navigation, sortable file/folder listing, subfolder navigation, and direct file preview on click ([#134](https://github.com/Fire-Package/fire-pm/issues/134)).
* Support GitHub-style Markdown rendering in file content modal with Code/Preview segmented toggle, GitHub Flavored Markdown (tables, checklists, code fences), GitHub alert callouts ([!NOTE], [!TIP], [!IMPORTANT], [!WARNING], [!CAUTION]), and offline fallback parser ([#130](https://github.com/Fire-Package/fire-pm/issues/130)).
* Add interactive HTML render preview in file content modal with Code/Preview segmented toggle, sandboxed iframe viewport, Open in Tab action, and backend `/api/view?raw=1` support ([#128](https://github.com/Fire-Package/fire-pm/issues/128)).
* Support `file://` (and `file://localhost/`) URI schemes across terminal link providers, media output detection chips, and backend filesystem endpoints ([#126](https://github.com/Fire-Package/fire-pm/issues/126)).
* Add Picture-in-Picture (`PiP`) floating video player support and terminal audio preview for `.mp3`, `.wav`, `.ogg`, `.flac`, `.aac`, and `.m4a` files with card player, hover menu "Play Audio" quick-action, and playback keyboard shortcuts.
* Add in-terminal media preview support for `.mp4` and `.webm` video files with dedicated HTML5 player modal, playback shortcuts (Space to toggle play/pause, seek, mute), dynamic hover menu "Preview Video" action, live stdout output detection toast chip, and backend HTTP 206 Partial Content byte-range streaming support.
* Add filesystem verification via `/api/stat` and in-tab code/text preview modal (`#file-content-modal`) for files under 2,000 lines with line numbers, copy content, and edit options, while hiding `cat`/`nano` on directories in favor of folder actions ([#118](https://github.com/Fire-Package/fire-pm/issues/118), [#119](https://github.com/Fire-Package/fire-pm/pull/119)).
* Add hover quick-actions popover for terminal file paths with Show Content (`cat`), Edit (`nano`), Copy Path, and Download options, blocking raw binaries, archives, and videos while routing images to lightbox ([#116](https://github.com/Fire-Package/fire-pm/issues/116), [#117](https://github.com/Fire-Package/fire-pm/pull/117)).
* Automatic image file path detection in terminal output with interactive links, floating hover preview cards, full-screen lightbox modal with pan/zoom controls, and output detection chips ([#114](https://github.com/Fire-Package/fire-pm/issues/114), [#115](https://github.com/Fire-Package/fire-pm/pull/115)).
* Support `--lines <num>`, `-n <num>`, and `-l <num>` flags in `fire logs` and `fire log` for custom log output length with context-aware argument parsing ([#107](https://github.com/Fire-Package/fire-pm/pull/107)).
* Add default 180-second stream timeout to `fire logs` and `fire log`, supporting `--timeout <sec>`, `-t <sec>`, and `--no-timeout` (or `0`) flags alongside positional timeout arguments ([#106](https://github.com/Fire-Package/fire-pm/pull/106)).
* Support `--name` and `-n` CLI argument for custom SSH session names/titles and custom tunnel subdomains (`https://<name>-tunnel.<domain>`), including session/tunnel table and JSON tracking, and close-by-name support for both commands ([#104](https://github.com/Fire-Package/fire-pm/issues/104), [#105](https://github.com/Fire-Package/fire-pm/pull/105)).
* Streamlined custom domain tunnel setup for Cloudflare edge SSL proxying with automated real-IP extraction, atomic Nginx testing, and zero-certificate configuration.
* Multi-device interactive terminal synchronization with fan-out WebSocket broadcast, scrollback replay, active viewport negotiation, dynamic mobile roaming, and real-time tab state synchronization ([#93](https://github.com/Fire-Package/fire-pm/issues/93), [#94](https://github.com/Fire-Package/fire-pm/pull/94)).

- `[2026-10-03]{22:06:00} Web Terminal: Stop auto-generated terminal replies (DA1/DA2 like ^[[>0;276;0c, DSR, OSC color reports) from leaking onto the shell prompt by absorbing DA2/DA3 queries in xterm.js and dropping such replies in the client and PTY input path`
- `[2026-10-02]{00:14:00} Web Terminal: Map F11 key in window capture and terminal handler to toggle fullscreen mode with keyboard lock for Ctrl+W protection`
- `[2026-10-01]{22:42:00} Web Terminal: Add dynamic session and tab title updates via fire ssh title CLI, POST /api/title daemon endpoint, and interactive UI prompt with real-time WebSocket broadcast and independent tab renaming`
- `[2026-10-01]{22:32:00} Web Terminal: Remove voice dictation system and legacy mic bridge, eliminating unused loopback TCP listener, F5 terminal key interception, and mobile/desktop voice controls`
- `[2026-10-01]{21:52:00} Web Terminal: Add --title flag to fire ssh to customize browser tab title, header branding, and session status across web and CLI list outputs`
- `[2026-10-01]{21:35:00} Web Terminal: Replace raw PCM audio streaming with browser-native Web Speech API Voice-to-Text, typing transcribed speech directly into active terminal with CLI command normalization and live preview badge`
- `[2026-10-01]{21:18:00} Web Terminal: Add session closed notification modal when fire ssh close runs, replacing infinite reconnecting loops with a clear status and reconnect action`
- `[2026-10-01]{20:44:00} Web Terminal: Prevent mobile accessory keys from unintentionally summoning virtual keyboard, restricting automatic focus to sticky modifiers (CTRL, ALT, SHIFT) and keyboard toggle button #Issue 62`
- `[2026-10-01]{20:12:00} Web Terminal: Hide mobile accessory keypad bar on desktop viewports and fine-pointer devices, reclaiming vertical terminal space while keeping mobile/touch functional #Issue 60`
- `[2026-09-29]{14:58:00} Web Terminal: Bridge browser microphone to loopback 127.0.0.1:4713 for Antigravity (agy) voice dictation, intercept F5 to prevent browser reload, and add desktop & mobile 🎙️ controls #Issue 58`
- `[2026-09-29]{02:24:00} Web Terminal: Add hold-to-repeat for arrow keys on mobile keypad bar with typematic repeat timers (350ms delay, 100ms interval) #Issue 56`
- `[2026-09-29]{02:11:00} Web Terminal: Enable smooth touch swiping and scroll nudges on mobile accessory keypad bar, preventing button accidental firing during swipe #Issue 54`
- `[2026-09-29]{01:52:00} Web Terminal: Add Shift modifier, Shift+Tab backtab, dedicated Return button, and inter-button modifier interactions to mobile accessory keypad #Issue 52`
- `[2026-09-22]{22:54:00} Security Hardening: Validate process start interpreters and environment directives, enforce 0700/0600 on /etc/fire-pm and dump snapshots, eliminate /tmp TUI IPC fallback, drop sudoers SETENV, harden rate limiting, and pass SSH passwords via stdin #Issue 50`
- `[2026-09-20]{12:05:00} Web Terminal: Add mobile compatibility with virtual keyboard accessory keypad, sticky Ctrl/Alt modifiers, visualViewport dynamic resizing, and responsive actions menu #Issue 48`

- `[2026-09-07]{14:07:31} Web Terminal: Remove predictive echo mode and command bar for standard, deterministic PTY stream I/O #Issue 44`
- `[2026-09-07]{01:28:45} Documentation: Overhaul README.md with sanitized high-resolution screenshots, multi-tab terminal showcase, session sharing & alerts documentation, and Mermaid system architecture diagram`
- `[2026-09-07]{00:28:30} Security Hardening: Add WebSocket Origin validation, restrict forwarded IP trust to loopback, verify regular files on download, cap uploads at 500MB, add dynamic Secure cookies, relocate cloudflared binary, secure tunnel directory permissions (755/644), and isolate TUI IPC #Issue 41`
- `[2026-09-06]{23:59:00} Web Terminal: Add read-only live session sharing links with configurable expiration and instant revocation #Issue 39`
- `[2026-09-06]{23:38:00} Web Terminal: In-terminal multi-tab sessions with process-aware badges, keyboard shortcuts, background bell alerts, and independent PTY multiplexing #Issue 37`
- `[2026-09-06]{23:12:00} Web Terminal: Add drag-and-drop file upload to $PWD, toolbar upload/download buttons, and streaming file transfer endpoints #Issue 35`
- `[2026-09-06]{22:45:00} Web Terminal: Add background task alerts with desktop notifications, audio chime, and Antigravity bell/OSC integration #Issue 33`
- `[2026-09-06]{21:54:00} Web Terminal: Add window capture-phase keydown listener and fullscreenchange lock for Ctrl+W and Alt+W support #Issue 31`
- `[2026-09-06]{21:49:00} Web Terminal: Implement stream buffer reconciliation and instant local newline for 0ms typing on high-latency connections #Issue 31`
- `[2026-09-06]{21:28:00} Web Terminal: Add direct in-terminal 0ms typing echo with server echo cancellation for interactive shells like bash and antigravity #Issue 31`
- `[2026-09-06]{21:08:00} Web Terminal: Add local command input buffer (line mode) for 0ms typing lag on high latency / 2000ms ping connections #Issue 31`
- `[2026-09-06]{20:44:00} Web Terminal: Add Ctrl+W support with keyboard lock, Alt+W safe alias, context menu, and fullscreen mode for editors like nano #Issue 31`
- `[2026-09-04]{12:44:00} CLI: Fix fire ssh immediately closing in foreground mode and add Ctrl+B detach shortcut #PR 30`
- `[2026-09-04]{12:22:00} Web Terminal: Extend detached session TTL to 3 days and support session reattachment on re-login #PR 28`
- `[2026-09-04]{12:13:00} Web Terminal: Fix clipboard copy on Ctrl+C and native copy events in web terminal #PR 27`
- `[2026-09-02]{20:25:00} Documentation Refresh: Overhaul README.md with comprehensive guides, feature comparisons, TUI keybindings, CLI references, and architecture breakdown`

---

## [Release History]

- `[2026-08-30]{02:22:11} System Cleanup: Remove extraneous personal systemd unit files and expand gitignore`
- `[2026-08-29]{12:36:20} Web Terminal: Merge network latency indicator PR #25`
- `[2026-08-29]{12:35:52} Web Terminal: Add live network latency indicator to the remote web terminal interface`
- `[2026-08-28]{02:13:44} Documentation: Update AGENT.md architecture reference with remote terminal and tunneling subsystems`
- `[2026-08-28]{02:10:36} Web Terminal: Add reliable Ctrl+C interrupt handling, process group signal dispatching, and control toolbar`
- `[2026-08-28]{02:01:51} Web Terminal: Implement persistent PTY sessions and keepalive heartbeats for fire ssh`
- `[2026-08-28]{01:43:09} Documentation: Add product screenshot showcase to README.md`
- `[2026-08-28]{01:15:16} Tooling: Add asset screenshot uploader developer web tool`
- `[2026-08-28]{00:29:36} Tunnel Subsystem: Normalize custom domain names and preserve existing working Nginx configurations`
- `[2026-08-28]{00:22:59} Tunnel Subsystem: Force --protocol http2 for cloudflared tunnels to eliminate ERR_QUIC_PROTOCOL_ERROR`
- `[2026-08-28]{00:20:52} Nginx: Fix default_type directive location in Nginx tunnel template`
- `[2026-08-28]{00:18:37} Nginx: Fix Nginx custom domain configuration structure and error reporting`
- `[2026-08-27]{23:27:13} Maintenance: Ignore Playwright test artifacts in repository`
- `[2026-08-27]{23:24:43} Web Terminal: Prefer custom domain tunnels first for fire ssh and wait for active edge connection`
- `[2026-08-27]{23:19:52} CLI: Ensure action_ssh_close returns exit code 0 cleanly`
- `[2026-08-27]{23:17:39} Web Terminal: Fix JavaScript string escaping in web terminal template and ensure synchronous tunnel URL resolution`
- `[2026-08-27]{23:01:53} Web Terminal: Add fire ssh for secure remote web terminal with salted PBKDF2 authentication and rate limiting #PR 24`
- `[2026-08-26]{14:20:39} Self-Update: Support --force flag and automatic recovery from unstaged modifications during update #PR 22`
- `[2026-08-26]{14:12:25} Autocompletion: Make bash completions standalone without external bash-completion library dependency #PR 20`
- `[2026-08-26]{14:08:40} Self-Update: Use atomic binary installation and exec for in-place self-updates`
- `[2026-08-26]{14:06:30} Installer: Improve update and install headless robustness #PR 19`
- `[2026-08-26]{14:03:27} Autocompletion: Add shell auto-completion for Bash, Zsh, and Fish #PR 18`
- `[2026-08-26]{14:00:50} CLI: Add fire flush command for log cleanup and journal vacuuming #PR 16`
- `[2026-08-26]{13:55:34} Boot Persistence: Add fire startup, fire unstartup, and --no-startup for boot persistence control #PR 14`
- `[2026-08-26]{13:50:53} Snapshots: Add fire save and fire restore commands for process snapshot and restoration #PR 12`
- `[2026-08-26]{13:42:27} CLI: Add fire update self-updater and --env-file support #PR 10`
- `[2026-08-26]{13:13:28} Documentation: Add tunnel provider comparison table with time limits to README`
- `[2026-08-25]{21:34:47} Documentation: Update README and SKILL.md with multi-provider tunnel documentation`
- `[2026-08-25]{21:26:23} Tunnel Subsystem: Support zero-config Quick Tunnels and self-hosted Nginx custom domain tunnels #PR 7`
- `[2026-08-25]{20:15:53} CLI: Allow running CLI without manual sudo and auto-escalate mutating actions #PR 5`
- `[2026-08-25]{19:47:44} Installer: Fix TUI Python dependency discovery and make Web UI build optional in installer #PR 3`
- `[2026-08-19]{17:41:41} Web Dashboard: Resolve icon imports and CSRF verification helper for production build`
- `[2026-08-19]{17:33:58} Web Dashboard: Redesign telemetry dashboard with high-density process registry and direct launch modal`
- `[2026-08-19]{17:25:54} Documentation: Add fire-pm workspace skill for AI agents`
- `[2026-08-19]{17:24:10} Documentation: Add contribution guidelines`
- `[2026-08-19]{17:23:28} Licensing: Add MIT license`
- `[2026-08-16]{23:04:55} Security: Add auth rate limiting and cryptographically random fallback secret`
- `[2026-08-16]{23:04:38} Web Dashboard: Redesign dashboard with ethereal hardware theme and phosphor icons`
- `[2026-08-14]{07:47:03} Core: Handle absolute paths in fire start and discover unit files directly in container environments`
- `[2026-08-14]{07:35:42} Installer: Use official Node.js binary tarball instead of distro repos to guarantee v22`
- `[2026-08-14]{07:23:51} Installer: Install Node.js v22 LTS via NodeSource instead of outdated distro packages`
- `[2026-08-14]{07:03:53} Installer: Add 1-liner curl-to-bash support for automated installation`
- `[2026-08-14]{01:38:45} Installer: Add automatic systemd, python, and system dependency installer`
- `[2026-08-14]{01:35:54} Installer: Make installer and start scripts fully location-independent`
- `[2026-08-14]{01:32:02} Initial Commit: Initial release of Fire PM monorepo (app, web, tui, shared, install.sh)`
