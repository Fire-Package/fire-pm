#!/usr/bin/env python3
"""
Fire PM — Remote Web Terminal (fire ssh)
Provides secure, persistent, browser-based remote terminal access over WebSockets/PTY
with salted PBKDF2 password authentication, session persistence, automatic reconnection,
reliable signal interception (Ctrl+C / Ctrl+Z), and brute-force rate limiting.
"""

import os
import sys
import time
import json
import pty
import select
import struct
import fcntl
import termios
import signal
import uuid
import subprocess
import socket
import secrets
import hashlib
import hmac
import base64
import html
import mimetypes
import urllib.parse
import zipfile
import tempfile
import shutil
from http.server import HTTPServer, BaseHTTPRequestHandler
from socketserver import ThreadingMixIn
import threading

# Configuration Constants
DEFAULT_PORT = 7681
AUTH_FILE = "/etc/fire-pm/ssh-auth.json"
USER_AUTH_FILE = os.path.expanduser("~/.fire/ssh-auth.json")
SESSION_EXPIRY_SECONDS = 86400  # 24 hours
MAX_ATTEMPTS = 5
LOCKOUT_SECONDS = 300  # 5 minutes
WINDOW_SECONDS = 300
SCROLLBACK_BUFFER_SIZE = 128 * 1024  # 128 KB scrollback replay buffer
DETACHED_SESSION_TTL = 3 * 86400  # Keep detached sessions alive for 3 days (259,200 seconds)
MAX_UPLOAD_BYTES = 500 * 1024 * 1024  # 500 MB maximum file upload size

# ==================== PASSWORD & SECURITY ====================

class PasswordManager:
    @staticmethod
    def hash_password(plain_text: str, salt_hex: str = None) -> tuple:
        if not salt_hex:
            salt_bytes = secrets.token_bytes(16)
            salt_hex = salt_bytes.hex()
        else:
            salt_bytes = bytes.fromhex(salt_hex)
        
        derived = hashlib.pbkdf2_hmac(
            'sha256',
            plain_text.encode('utf-8'),
            salt_bytes,
            iterations=100_000
        )
        return salt_hex, derived.hex()

    @staticmethod
    def verify(plain_text: str, salt_hex: str, hash_hex: str) -> bool:
        if not plain_text or not salt_hex or not hash_hex:
            return False
        try:
            _, check_hash = PasswordManager.hash_password(plain_text, salt_hex)
            return hmac.compare_digest(check_hash, hash_hex)
        except Exception:
            return False

    @staticmethod
    def get_auth_file_path() -> str:
        if os.geteuid() == 0:
            os.makedirs(os.path.dirname(AUTH_FILE), exist_ok=True)
            return AUTH_FILE
        else:
            os.makedirs(os.path.dirname(USER_AUTH_FILE), exist_ok=True)
            return USER_AUTH_FILE

    @staticmethod
    def load_stored_credentials() -> tuple:
        path = PasswordManager.get_auth_file_path()
        if os.path.isfile(path):
            try:
                with open(path, 'r') as f:
                    data = json.load(f)
                    return data.get('salt'), data.get('hash')
            except Exception:
                pass
        return None, None

    @staticmethod
    def save_credentials(salt_hex: str, hash_hex: str):
        path = PasswordManager.get_auth_file_path()
        try:
            with open(path, 'w') as f:
                json.dump({'salt': salt_hex, 'hash': hash_hex, 'updated_at': int(time.time())}, f, indent=2)
            os.chmod(path, 0o600)
        except Exception as e:
            sys.stderr.write(f"Warning: Could not save credentials to {path}: {e}\n")


class RateLimiter:
    def __init__(self):
        self.lock = threading.Lock()
        self.failures = {}  # ip -> [timestamps]
        self.lockouts = {}  # ip -> lockout_until_timestamp

    def is_locked(self, ip: str) -> tuple:
        with self.lock:
            now = time.time()
            if ip in self.lockouts:
                until = self.lockouts[ip]
                if now < until:
                    return True, int(until - now)
                else:
                    del self.lockouts[ip]
                    self.failures[ip] = []
            return False, 0

    def record_failure(self, ip: str) -> tuple:
        with self.lock:
            now = time.time()
            attempts = self.failures.get(ip, [])
            attempts = [t for t in attempts if now - t < WINDOW_SECONDS]
            attempts.append(now)
            self.failures[ip] = attempts

            if len(attempts) >= MAX_ATTEMPTS:
                self.lockouts[ip] = now + LOCKOUT_SECONDS
                return True, LOCKOUT_SECONDS, 0
            else:
                remaining = MAX_ATTEMPTS - len(attempts)
                return False, 0, remaining

    def record_success(self, ip: str):
        with self.lock:
            self.failures.pop(ip, None)
            self.lockouts.pop(ip, None)


class SessionManager:
    def __init__(self):
        self.lock = threading.Lock()
        self.sessions = {}  # token -> {"ip": str, "created_at": float}

    def create_session(self, ip: str) -> str:
        token = secrets.token_urlsafe(32)
        with self.lock:
            self.sessions[token] = {"ip": ip, "created_at": time.time()}
        return token

    def is_valid(self, token: str, ip: str = None) -> bool:
        if not token:
            return False
        with self.lock:
            info = self.sessions.get(token)
            if not info:
                return False
            if time.time() - info["created_at"] > SESSION_EXPIRY_SECONDS:
                del self.sessions[token]
                return False
            # Allow client roaming across network changes while keeping IP recorded
            if ip and info.get("ip") != ip:
                info["ip"] = ip
            return True

    def revoke(self, token: str):
        with self.lock:
            self.sessions.pop(token, None)


class SecurityEventManager:
    """Maintains an in-memory buffer of recent security events for monitoring and SSE streaming."""
    def __init__(self, max_events: int = 200):
        self.lock = threading.Lock()
        self.max_events = max_events
        self.events = []

    def record_event(self, event_type: str, severity: str, source_ip: str, details: str):
        evt = {
            "id": secrets.token_hex(8),
            "type": event_type,
            "severity": severity,
            "source_ip": source_ip,
            "details": details,
            "timestamp": time.time()
        }
        with self.lock:
            self.events.append(evt)
            if len(self.events) > self.max_events:
                self.events.pop(0)
        return evt

    def get_recent_events(self, limit: int = 50) -> list:
        with self.lock:
            return list(reversed(self.events[-limit:]))


class ShareTokenManager:
    """Manages secure, temporary read-only sharing tokens for web terminal sessions."""
    def __init__(self):
        self.lock = threading.Lock()
        self.shares = {}  # share_token -> {"session_token": str, "created_at": float, "expires_at": float | None, "label": str, "active_socks": set()}

    def create_share(self, session_token: str, expires_in_seconds: float = None, label: str = "") -> str:
        share_token = secrets.token_urlsafe(32)
        now = time.time()
        expires_at = (now + expires_in_seconds) if expires_in_seconds and expires_in_seconds > 0 else None
        with self.lock:
            self.shares[share_token] = {
                "session_token": session_token,
                "created_at": now,
                "expires_at": expires_at,
                "label": label or "Shared Session",
                "active_socks": set()
            }
        return share_token

    def validate(self, share_token: str) -> dict:
        if not share_token:
            return None
        now = time.time()
        with self.lock:
            info = self.shares.get(share_token)
            if not info:
                return None
            if info["expires_at"] and now > info["expires_at"]:
                self._close_socks_unlocked(info)
                del self.shares[share_token]
                return None
            return dict(info)

    def register_socket(self, share_token: str, sock):
        with self.lock:
            info = self.shares.get(share_token)
            if info:
                info["active_socks"].add(sock)

    def unregister_socket(self, share_token: str, sock):
        with self.lock:
            info = self.shares.get(share_token)
            if info:
                info["active_socks"].discard(sock)

    def _close_socks_unlocked(self, info: dict):
        for s in list(info.get("active_socks", [])):
            try:
                s.close()
            except Exception:
                pass
        info["active_socks"].clear()

    def revoke(self, share_token: str) -> bool:
        with self.lock:
            info = self.shares.pop(share_token, None)
            if info:
                self._close_socks_unlocked(info)
                return True
            return False

    def revoke_by_session(self, session_token: str):
        with self.lock:
            to_remove = [k for k, v in self.shares.items() if v["session_token"] == session_token]
            for k in to_remove:
                info = self.shares.pop(k, None)
                if info:
                    self._close_socks_unlocked(info)

    def list_shares(self, session_token: str) -> list:
        now = time.time()
        result = []
        with self.lock:
            expired = []
            for k, v in self.shares.items():
                if v["expires_at"] and now > v["expires_at"]:
                    expired.append(k)
                    continue
                if v["session_token"] == session_token:
                    result.append({
                        "token": k,
                        "label": v["label"],
                        "created_at": v["created_at"],
                        "expires_at": v["expires_at"],
                        "active_viewers": len(v.get("active_socks", []))
                    })
            for k in expired:
                info = self.shares.pop(k, None)
                if info:
                    self._close_socks_unlocked(info)
        return result


# ==================== RFC 6455 WEBSOCKET PROTOCOL ====================

def ws_handshake_response(key: str) -> bytes:
    magic = b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
    accept = base64.b64encode(hashlib.sha1(key.strip().encode('ascii') + magic).digest()).decode('ascii')
    response = (
        "HTTP/1.1 101 Switching Protocols\r\n"
        "Upgrade: websocket\r\n"
        "Connection: Upgrade\r\n"
        f"Sec-WebSocket-Accept: {accept}\r\n"
        "\r\n"
    )
    return response.encode('ascii')


def ws_read_frame(sock: socket.socket) -> tuple:
    """Reads a complete WebSocket frame from a raw socket. Returns (opcode, payload)."""
    header = sock.recv(2)
    if not header or len(header) < 2:
        return None, b""
    
    b1, b2 = header[0], header[1]
    fin = bool(b1 & 0x80)
    opcode = b1 & 0x0f
    masked = bool(b2 & 0x80)
    payload_len = b2 & 0x7f

    # RFC 6455: Client-to-Server frames must be masked
    if not masked:
        return None, b""

    if payload_len == 126:
        ext = sock.recv(2)
        if len(ext) < 2: return None, b""
        payload_len = struct.unpack(">H", ext)[0]
    elif payload_len == 127:
        ext = sock.recv(8)
        if len(ext) < 8: return None, b""
        payload_len = struct.unpack(">Q", ext)[0]

    MAX_WS_PAYLOAD = 10 * 1024 * 1024
    if payload_len > MAX_WS_PAYLOAD:
        return None, b""

    mask = sock.recv(4)
    if len(mask) < 4: return None, b""

    data = bytearray()
    while len(data) < payload_len:
        chunk = sock.recv(min(8192, payload_len - len(data)))
        if not chunk:
            break
        data.extend(chunk)

    if not data:
        return opcode, b""
    if len(data) < 32:
        unmasked = bytes(b ^ mask[i & 3] for i, b in enumerate(data))
    else:
        m0, m1, m2, m3 = mask[0], mask[1], mask[2], mask[3]
        data[0::4] = bytes(b ^ m0 for b in data[0::4])
        data[1::4] = bytes(b ^ m1 for b in data[1::4])
        data[2::4] = bytes(b ^ m2 for b in data[2::4])
        data[3::4] = bytes(b ^ m3 for b in data[3::4])
        unmasked = bytes(data)
    return opcode, unmasked


def ws_make_frame(payload: bytes, opcode: int = 1) -> bytes:
    if isinstance(payload, str):
        payload = payload.encode('utf-8')
    length = len(payload)
    if length < 126:
        header = struct.pack("!BB", 0x80 | opcode, length)
    elif length <= 65535:
        header = struct.pack("!BBH", 0x80 | opcode, 126, length)
    else:
        header = struct.pack("!BBQ", 0x80 | opcode, 127, length)
    return header + payload


def resolve_fs_path(base_dir: str, target: str) -> str:
    """Safely resolves an absolute or relative path, expanding ~ and handling path normalization."""
    if not base_dir:
        base_dir = os.environ.get("HOME", "/root")
    if not target or not str(target).strip():
        return os.path.realpath(os.path.expanduser(base_dir))
    target = str(target).strip()
    if target.startswith("file://"):
        try:
            parsed = urllib.parse.urlparse(target)
            target = urllib.parse.unquote(parsed.path)
        except Exception:
            target = target[7:]
    expanded = os.path.expanduser(target)
    if os.path.isabs(expanded):
        return os.path.realpath(expanded)
    return os.path.realpath(os.path.join(base_dir, expanded))


_STAT_BLOCKED_EXTS = {
    'exe', 'bin', 'dll', 'so', 'dylib', 'o', 'a', 'obj', 'pyc', 'pyo', 'class', 'wasm',
    'zip', 'tar', 'gz', 'tgz', 'bz2', 'xz', '7z', 'rar', 'zst', 'iso', 'dmg', 'deb', 'rpm', 'apk', 'msi',
    'mp4', 'mkv', 'avi', 'mov', 'webm', 'flv', 'wmv', 'mp3', 'wav', 'ogg', 'flac', 'aac', 'm4a',
    'pdf', 'docx', 'xlsx', 'pptx', 'sqlite', 'db', 'sqlite3', 'db3', 's3db', 'sl3',
    'png', 'jpg', 'jpeg', 'gif', 'webp', 'svg', 'bmp', 'ico', 'tiff'
}
_STAT_DB_EXTS = {'db', 'sqlite', 'sqlite3', 'db3', 's3db', 'sl3'}
_SUGGEST_IMG_EXTS = {'.png', '.jpg', '.jpeg', '.gif', '.webp', '.svg', '.bmp', '.ico', '.avif'}
_SUGGEST_SKIP_DIRS = {'.git', 'node_modules', '.next', '__pycache__', 'venv', '.venv', 'dist', 'build'}


def compute_path_stat(cwd: str, file_param: str) -> dict:
    """Compute file/directory metadata for a single candidate path."""
    target_path = resolve_fs_path(cwd, file_param)
    if not os.path.exists(target_path):
        return {
            "success": True,
            "exists": False,
            "is_dir": False,
            "is_file": False,
            "size": 0,
            "lines": None,
            "is_text": False,
            "path": target_path,
            "name": os.path.basename(target_path) or file_param
        }

    is_dir = os.path.isdir(target_path)
    is_file = os.path.isfile(target_path)
    size = 0
    lines = None
    is_text = False
    is_db = False
    is_binary = False

    try:
        size = os.stat(target_path).st_size
    except Exception:
        pass

    if is_file:
        base = os.path.basename(target_path)
        ext = (base.split('.').pop() if '.' in base else '').lower()
        is_db = ext in _STAT_DB_EXTS
        if ext in _STAT_BLOCKED_EXTS:
            is_binary = True
        elif size > 0:
            try:
                with open(target_path, 'rb') as f:
                    sample = f.read(2048)
                    if b'\x00' in sample or sample.startswith(b'\x7fELF') or sample.startswith(b'MZ') or sample.startswith(b'\xfe\xed\xfa') or sample.startswith(b'\xcf\xfa\xed\xfe'):
                        is_binary = True
                    elif size <= 5 * 1024 * 1024:
                        is_text = True
                        f.seek(0)
                        lines = sum(1 for _ in f)
            except Exception:
                pass
        elif size == 0:
            is_text = True
            lines = 0

    return {
        "success": True,
        "exists": True,
        "is_dir": is_dir,
        "is_file": is_file,
        "is_db": is_db,
        "is_binary": is_binary,
        "size": size,
        "lines": lines,
        "is_text": is_text,
        "path": target_path,
        "name": os.path.basename(target_path) or file_param
    }


def compute_path_stat_batch(cwd: str, paths: list, limit: int = 120) -> dict:
    """Resolve and stat a batch of paths in one call."""
    results = {}
    if not isinstance(paths, list):
        return results
    seen = set()
    for raw in paths:
        if len(results) >= limit:
            break
        if not isinstance(raw, str):
            continue
        key = raw.strip()
        if not key or key in seen:
            continue
        seen.add(key)
        results[key] = compute_path_stat(cwd, key)
    return results


def compute_dir_suggest(cwd: str, req_dir: str = None, filter_type: str = 'all', depth_val=1) -> tuple:
    """List directory entries (up to depth 3) for autocomplete and folder browser."""
    target_dir = resolve_fs_path(cwd, req_dir) if req_dir else cwd
    if not os.path.exists(target_dir):
        return 404, {"success": False, "error": "Directory not found", "items": [], "dir": target_dir}
    if not os.path.isdir(target_dir):
        return 400, {"success": False, "error": "Not a directory", "items": [], "dir": target_dir}

    try:
        max_depth = min(3, max(1, int(depth_val)))
    except (ValueError, TypeError):
        max_depth = 1

    items = []

    def _get_dir_stats(dpath):
        sd, sf, si = 0, 0, 0
        try:
            with os.scandir(dpath) as sub_it:
                for s in sub_it:
                    try:
                        if s.is_dir(follow_symlinks=False):
                            sd += 1
                        else:
                            sf += 1
                            sn = s.name.lower()
                            if any(sn.endswith(e) for e in _SUGGEST_IMG_EXTS):
                                si += 1
                    except (PermissionError, OSError):
                        pass
        except (PermissionError, OSError):
            pass
        return sd, sf, si

    def _scan_tree(cur_dir, cur_depth, base_path, acc_items, max_items=500):
        if cur_depth > max_depth or len(acc_items) >= max_items:
            return
        try:
            with os.scandir(cur_dir) as entries:
                for entry in entries:
                    if len(acc_items) >= max_items:
                        break
                    try:
                        is_dir = entry.is_dir(follow_symlinks=False)
                        if filter_type == 'dir_only' and not is_dir:
                            continue
                        rel_path = os.path.relpath(entry.path, base_path)
                        item_info = {
                            "name": entry.name,
                            "rel_path": rel_path,
                            "is_dir": is_dir
                        }
                        if is_dir:
                            sd, sf, si = _get_dir_stats(entry.path)
                            item_info["sub_dirs"] = sd
                            item_info["sub_files"] = sf
                            item_info["sub_imgs"] = si
                            try:
                                item_info["mtime"] = int(entry.stat(follow_symlinks=False).st_mtime)
                            except Exception:
                                item_info["mtime"] = 0
                        else:
                            try:
                                st = entry.stat(follow_symlinks=False)
                                item_info["size"] = st.st_size
                                item_info["mtime"] = int(st.st_mtime)
                            except Exception:
                                item_info["size"] = 0
                                item_info["mtime"] = 0

                        acc_items.append(item_info)
                        if is_dir and cur_depth < max_depth and entry.name not in _SUGGEST_SKIP_DIRS:
                            _scan_tree(entry.path, cur_depth + 1, base_path, acc_items, max_items)
                    except (PermissionError, OSError):
                        continue
        except (PermissionError, OSError):
            pass

    try:
        _scan_tree(target_dir, 1, target_dir, items, max_items=500)
    except (PermissionError, OSError) as e:
        return 403, {"success": False, "error": str(e), "items": [], "dir": target_dir}

    items.sort(key=lambda x: (not x["is_dir"], x["name"].lower()))
    return 200, {"success": True, "dir": target_dir, "cwd": cwd, "depth": max_depth, "items": items[:500]}


# ==================== PERSISTENT TERMINAL ENGINE ====================

class TerminalSession:
    """Manages a persistent PTY process that survives network disconnects and page reloads."""
    def __init__(self, session_id: str, shell: str = None):
        self.session_id = session_id
        self.shell = shell or '/bin/bash'
        self.master_fd = None
        self.pid = None
        self.interactive_socks = set()
        self.readonly_socks = set()
        self.sock_lock = threading.Lock()
        self.output_buffer = bytearray()
        self.buffer_lock = threading.Lock()
        self.cols = 80
        self.rows = 24
        self.created_at = time.time()
        self.last_seen = time.time()
        self.closed = False
        self.reader_thread = None
        self.shell_pgid = None
        self.active_cmd_pgid = None
        self.active_cmd_start_time = None
        self.active_cmd_name = ""
        self.last_reported_comm = ""
        self.last_reported_cwd = ""
        self.start()

    @property
    def sock(self):
        with self.sock_lock:
            return next(iter(self.interactive_socks), None)

    @sock.setter
    def sock(self, value):
        with self.sock_lock:
            if value is None:
                self.interactive_socks.clear()
            else:
                self.interactive_socks.add(value)

    def start(self):
        master_fd, slave_fd = pty.openpty()
        self.master_fd = master_fd

        winsize = struct.pack("HHHH", self.rows, self.cols, 0, 0)
        fcntl.ioctl(master_fd, termios.TIOCSWINSZ, winsize)

        # Validate and sanitize shell path to prevent command injection
        raw_shell = (self.shell or '/bin/bash').strip()
        allowed_shells = {'/bin/bash', '/usr/bin/bash', '/bin/sh', '/usr/bin/sh', '/bin/dash', '/usr/bin/dash', '/bin/zsh', '/usr/bin/zsh'}
        resolved_shell = os.path.realpath(raw_shell)
        if resolved_shell in allowed_shells and os.path.exists(resolved_shell) and os.access(resolved_shell, os.X_OK):
            shell = resolved_shell
        elif os.path.exists('/bin/bash') and os.access('/bin/bash', os.X_OK):
            shell = '/bin/bash'
        else:
            shell = '/bin/sh'
        self.shell = shell

        pid = os.fork()
        if pid == 0:
            os.close(master_fd)
            os.setsid()
            fcntl.ioctl(slave_fd, termios.TIOCSCTTY, 0)
            os.dup2(slave_fd, 0)
            os.dup2(slave_fd, 1)
            os.dup2(slave_fd, 2)
            if slave_fd > 2:
                os.close(slave_fd)

            env = os.environ.copy()
            env["TERM"] = "xterm-256color"
            env["COLORTERM"] = "truecolor"
            env["LANG"] = env.get("LANG", "C.UTF-8")
            env["LC_ALL"] = env.get("LC_ALL", "C.UTF-8")
            
            try:
                os.execvpe(shell, [shell, "-l", "-i"], env)
            except Exception:
                try:
                    os.execvpe(shell, [shell, "-l"], env)
                except Exception:
                    os.execvpe(shell, [shell], env)
            sys.exit(1)

        os.close(slave_fd)
        flags = fcntl.fcntl(master_fd, fcntl.F_GETFL)
        fcntl.fcntl(master_fd, fcntl.F_SETFL, flags | os.O_NONBLOCK)
        self.pid = pid
        try:
            self.shell_pgid = os.getpgid(pid)
        except Exception:
            self.shell_pgid = pid

        self.reader_thread = threading.Thread(target=self._pty_reader_loop, daemon=True)
        self.reader_thread.start()

    def _broadcast_frame_unlocked(self, frame: bytes):
        dead_interactive = []
        for s in list(self.interactive_socks):
            try:
                s.sendall(frame)
            except Exception:
                dead_interactive.append(s)
        for s in dead_interactive:
            self.interactive_socks.discard(s)

        dead_ro = []
        for ro in list(self.readonly_socks):
            try:
                ro.sendall(frame)
            except Exception:
                dead_ro.append(ro)
        for ro in dead_ro:
            self.readonly_socks.discard(ro)

    def send_ws_json(self, data: dict):
        with self.sock_lock:
            payload = json.dumps(data).encode('utf-8')
            frame = ws_make_frame(payload, opcode=1)
            self._broadcast_frame_unlocked(frame)

    def _check_fg_process(self):
        if not self.master_fd or self.closed:
            return
        fg_pgid = 0
        try:
            fg_pgid = os.tcgetpgrp(self.master_fd)
        except Exception:
            pass

        comm = ""
        if fg_pgid and fg_pgid > 0:
            try:
                with open(f"/proc/{fg_pgid}/comm", "r") as f:
                    comm = f.read().strip()
            except Exception:
                pass

        SHELLS = ('bash', 'sh', 'zsh', 'fish', 'dash', 'ash')
        if (not comm or comm in SHELLS) and self.pid:
            try:
                with open(f"/proc/{self.pid}/task/{self.pid}/children", "r") as f:
                    children = f.read().split()
                    if children:
                        with open(f"/proc/{children[-1]}/comm", "r") as cf:
                            child_comm = cf.read().strip()
                            if child_comm:
                                comm = child_comm
            except Exception:
                pass

        now = time.time()
        if comm and comm != self.last_reported_comm:
            self.last_reported_comm = comm
            with self.sock_lock:
                frame = ws_make_frame(json.dumps({"type": "process_name", "name": comm}).encode("utf-8"), opcode=1)
                self._broadcast_frame_unlocked(frame)

        cur_cwd = self.get_cwd()
        if cur_cwd and cur_cwd != self.last_reported_cwd:
            self.last_reported_cwd = cur_cwd
            with self.sock_lock:
                cwd_frame = ws_make_frame(json.dumps({"type": "cwd_changed", "cwd": cur_cwd}).encode("utf-8"), opcode=1)
                self._broadcast_frame_unlocked(cwd_frame)

        if comm in SHELLS:
            self.shell_pgid = fg_pgid
            if self.active_cmd_name and self.active_cmd_start_time:
                duration = now - self.active_cmd_start_time
                finished_cmd = self.active_cmd_name
                self.active_cmd_name = ""
                self.active_cmd_start_time = None
                self.active_cmd_pgid = None

                if duration >= 3.0:
                    alert_payload = json.dumps({
                        "type": "task_alert",
                        "command": finished_cmd,
                        "duration": round(duration, 1),
                        "source": "process"
                    })
                    with self.sock_lock:
                        frame = ws_make_frame(alert_payload.encode("utf-8"), opcode=1)
                        self._broadcast_frame_unlocked(frame)
        elif comm != "":
            if self.active_cmd_name != comm:
                self.active_cmd_name = comm
                self.active_cmd_start_time = now
                self.active_cmd_pgid = fg_pgid

    def _drain_pty_unlocked(self):
        if not self.master_fd:
            return
        chunks = []
        while True:
            try:
                extra = os.read(self.master_fd, 65536)
                if not extra:
                    break
                chunks.append(extra)
            except (BlockingIOError, InterruptedError, OSError):
                break
        if chunks:
            total_data = b"".join(chunks)
            with self.buffer_lock:
                self.output_buffer.extend(total_data)
                if len(self.output_buffer) > SCROLLBACK_BUFFER_SIZE:
                    self.output_buffer = self.output_buffer[-SCROLLBACK_BUFFER_SIZE:]
            with self.sock_lock:
                frame = ws_make_frame(total_data, opcode=2)
                self._broadcast_frame_unlocked(frame)

    def _pty_reader_loop(self):
        last_proc_check = 0.0
        while not self.closed:
            try:
                if self.pid:
                    try:
                        pid_res, _ = os.waitpid(self.pid, os.WNOHANG)
                        if pid_res != 0:
                            self._drain_pty_unlocked()
                            self.closed = True
                            break
                    except (ChildProcessError, ProcessLookupError):
                        self._drain_pty_unlocked()
                        self.closed = True
                        break

                rlist, _, _ = select.select([self.master_fd], [], [], 0.5)
                now = time.time()
                if now - last_proc_check >= 0.5:
                    self._check_fg_process()
                    last_proc_check = now

                if not rlist:
                    continue

                data = os.read(self.master_fd, 16384)
                if not data:
                    self.closed = True
                    break

                # Drain any immediate burst chunks from PTY buffer without re-selecting
                burst_chunks = [data]
                while True:
                    try:
                        extra = os.read(self.master_fd, 65536)
                        if not extra:
                            break
                        burst_chunks.append(extra)
                    except (BlockingIOError, InterruptedError):
                        break

                total_data = b"".join(burst_chunks) if len(burst_chunks) > 1 else data

                with self.buffer_lock:
                    self.output_buffer.extend(total_data)
                    if len(self.output_buffer) > SCROLLBACK_BUFFER_SIZE:
                        self.output_buffer = self.output_buffer[-SCROLLBACK_BUFFER_SIZE:]

                with self.sock_lock:
                    frame = ws_make_frame(total_data, opcode=2)
                    self._broadcast_frame_unlocked(frame)
            except (BlockingIOError, InterruptedError):
                continue
            except Exception:
                break

        self.close()

    def attach_socket(self, sock):
        with self.sock_lock:
            self.interactive_socks.add(sock)
            self.last_seen = time.time()
            with self.buffer_lock:
                if self.output_buffer:
                    try:
                        frame = ws_make_frame(bytes(self.output_buffer), opcode=2)
                        sock.sendall(frame)
                    except Exception:
                        self.interactive_socks.discard(sock)
            cur_cwd = self.get_cwd()
            if cur_cwd:
                self.last_reported_cwd = cur_cwd
                try:
                    cwd_frame = ws_make_frame(json.dumps({"type": "cwd_changed", "cwd": cur_cwd}).encode("utf-8"), opcode=1)
                    sock.sendall(cwd_frame)
                except Exception:
                    self.interactive_socks.discard(sock)

    def attach_readonly_socket(self, sock):
        with self.sock_lock:
            self.readonly_socks.add(sock)
            with self.buffer_lock:
                if self.output_buffer:
                    try:
                        frame = ws_make_frame(bytes(self.output_buffer), opcode=2)
                        sock.sendall(frame)
                    except Exception:
                        self.readonly_socks.discard(sock)

    def detach_readonly_socket(self, sock):
        with self.sock_lock:
            self.readonly_socks.discard(sock)

    def detach_socket(self, sock=None):
        with self.sock_lock:
            if sock:
                self.interactive_socks.discard(sock)
            elif sock is None:
                self.interactive_socks.clear()
            self.last_seen = time.time()

    @staticmethod
    def is_terminal_query_response(data: bytes) -> bool:
        """True for auto-generated terminal replies (DA1/DA2, DSR, kitty keyboard, OSC colors) that arrive late and would be echoed as junk at the prompt."""
        if not data or data[:1] != b'\x1b':
            return False
        if data[:3] in (b'\x1b[>', b'\x1b[?') and data.endswith((b'c', b'u')):
            return True
        if data in (b'\x1b[0n', b'\x1b[3n'):
            return True
        return data.startswith((b'\x1b]10;', b'\x1b]11;', b'\x1b]12;', b'\x1b]4;'))

    def write_input(self, data: bytes):
        if self.is_terminal_query_response(data):
            return
        if self.master_fd and not self.closed:
            try:
                os.write(self.master_fd, data)
            except Exception:
                pass

    def send_signal(self, sig=signal.SIGINT):
        """Sends signal to the active foreground process group in the PTY."""
        signaled = False
        if self.master_fd and not self.closed:
            try:
                pgrp = os.tcgetpgrp(self.master_fd)
                if pgrp > 1:
                    os.killpg(pgrp, sig)
                    signaled = True
            except Exception:
                pass
        
        if not signaled and self.pid and self.pid > 1 and not self.closed:
            try:
                os.kill(self.pid, sig)
                signaled = True
            except Exception:
                pass

        if sig == signal.SIGINT:
            self.write_input(b'\x03')
        elif sig == signal.SIGTSTP:
            self.write_input(b'\x1a')
        elif sig == signal.SIGQUIT:
            self.write_input(b'\x1c')

    def resize(self, cols: int, rows: int):
        if self.master_fd and not self.closed:
            try:
                self.cols = cols
                self.rows = rows
                wsz = struct.pack("HHHH", rows, cols, 0, 0)
                fcntl.ioctl(self.master_fd, termios.TIOCSWINSZ, wsz)
            except Exception:
                pass

    def measure_pty_latency(self) -> float:
        """Measures PTY subsystem and process communication responsiveness in ms."""
        if self.closed or not self.master_fd or not self.pid:
            return -1
        try:
            t0 = time.perf_counter()
            _ = os.tcgetpgrp(self.master_fd)
            os.kill(self.pid, 0)
            _ = termios.tcgetattr(self.master_fd)
            t1 = time.perf_counter()
            elapsed_ms = (t1 - t0) * 1000
            return max(0.1, round(elapsed_ms, 2))
        except Exception:
            return -1

    def is_alive(self) -> bool:
        if self.closed or not self.pid:
            return False
        try:
            pid_res, _ = os.waitpid(self.pid, os.WNOHANG)
            return pid_res == 0
        except (ChildProcessError, ProcessLookupError):
            return False
        except Exception:
            return False

    def get_cwd(self) -> str:
        """Returns the current working directory of the shell session."""
        if self.pid and not self.closed:
            try:
                cwd = os.readlink(f"/proc/{self.pid}/cwd")
                if os.path.isdir(cwd):
                    return cwd
            except Exception:
                pass
        return os.environ.get("HOME", "/root")

    def close(self):
        self.closed = True
        with self.sock_lock:
            exit_frame = ws_make_frame(struct.pack("!H", 1000) + b"Process exited", opcode=8)
            for s in list(self.interactive_socks):
                try:
                    s.sendall(exit_frame)
                    s.close()
                except Exception:
                    pass
            self.interactive_socks.clear()
            for ro in list(self.readonly_socks):
                try:
                    ro.sendall(exit_frame)
                    ro.close()
                except Exception:
                    pass
            self.readonly_socks.clear()

        if self.master_fd:
            try:
                os.close(self.master_fd)
            except Exception:
                pass
            self.master_fd = None

        if self.pid and self.pid > 1:
            try:
                os.kill(self.pid, signal.SIGTERM)
                time.sleep(0.05)
                os.kill(self.pid, signal.SIGKILL)
            except Exception:
                pass
            try:
                os.waitpid(self.pid, os.WNOHANG)
            except Exception:
                pass
            self.pid = None


class TerminalSessionManager:
    def __init__(self):
        self.lock = threading.Lock()
        self.sessions = {}  # session_key -> TerminalSession
        self._stop_event = threading.Event()
        self.reaper_thread = threading.Thread(target=self._reaper_loop, daemon=True)
        self.reaper_thread.start()

    def stop(self):
        self._stop_event.set()

    def _make_key(self, token: str = None, tab_id: str = None) -> str:
        if tab_id:
            if ":" in tab_id:
                return tab_id.split(":")[-1]
            return tab_id
        return "tab-1"

    def get(self, token: str = None, tab_id: str = None):
        key = self._make_key(token, tab_id)
        with self.lock:
            sess = self.sessions.get(key)
            if sess and sess.is_alive():
                return sess
            # Fallback to any alive session if specific tab wasn't found or has terminated
            for s in self.sessions.values():
                if s.is_alive():
                    return s
            return None

    def get_or_create(self, token: str = None, tab_id: str = None, shell: str = None) -> TerminalSession:
        key = self._make_key(token, tab_id)
        created_new = False
        with self.lock:
            session = self.sessions.get(key)
            if session and session.is_alive():
                return session
            if session:
                session.close()
            session = TerminalSession(key, shell)
            self.sessions[key] = session
            created_new = True

        if created_new and not key.startswith("float-"):
            self.broadcast_all({"type": "tabs_changed", "created": key})
        return session

    def remove(self, token: str = None, tab_id: str = None):
        removed_key = None
        with self.lock:
            if tab_id:
                key = self._make_key(token, tab_id)
                session = self.sessions.pop(key, None)
                if not session and tab_id == "tab-1":
                    session = self.sessions.pop(token, None)
                if session:
                    session.close()
                    removed_key = key
            else:
                for k in list(self.sessions.keys()):
                    sess = self.sessions.pop(k, None)
                    if sess:
                        sess.close()
                removed_key = "all"

        if removed_key and not removed_key.startswith("float-"):
            self.broadcast_all({"type": "tabs_changed", "removed": removed_key})

    def list_all(self) -> list:
        with self.lock:
            return [s for s in self.sessions.values() if s.is_alive()]

    def list_tabs(self, token: str = None) -> list:
        with self.lock:
            results = []
            for tab_id, sess in self.sessions.items():
                if not sess.is_alive():
                    continue
                clean_id = tab_id.split(":")[-1] if ":" in tab_id else tab_id
                if clean_id.startswith("float-"):
                    continue
                results.append({
                    "id": clean_id,
                    "title": sess.active_cmd_name or sess.last_reported_comm or "bash",
                    "cwd": sess.get_cwd()
                })

            def tab_sort_key(item):
                tid = item.get("id", "")
                if tid.startswith("tab-"):
                    try:
                        return (0, int(tid[4:]))
                    except ValueError:
                        pass
                return (1, tid)

            results.sort(key=tab_sort_key)
            return results

    def broadcast_all(self, data: dict):
        try:
            payload = json.dumps(data).encode("utf-8")
            frame = ws_make_frame(payload, opcode=1)
            with self.lock:
                for sess in self.sessions.values():
                    sess._broadcast_frame_unlocked(frame)
        except Exception:
            pass

    def migrate_token(self, old_token: str, new_token: str):
        pass

    def _reaper_loop(self):
        while not self._stop_event.wait(5):
            now = time.time()
            with self.lock:
                to_delete = []
                for token, session in list(self.sessions.items()):
                    try:
                        if not session.is_alive():
                            to_delete.append(token)
                        elif (
                            len(session.interactive_socks) == 0
                            and len(session.readonly_socks) == 0
                            and isinstance(getattr(session, "last_seen", None), (int, float))
                            and (now - session.last_seen > DETACHED_SESSION_TTL)
                        ):
                            to_delete.append(token)
                    except Exception:
                        continue
                for token in to_delete:
                    sess = self.sessions.pop(token, None)
                    if sess:
                        sess.close()


# ==================== HTML / CLIENT ASSETS ====================

HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="en" class="h-full bg-slate-950 text-slate-100">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0, user-scalable=no">
  <title>Fire PM — Remote Terminal</title>
  <script src="https://cdn.tailwindcss.com"></script>
  <link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/xterm@5.3.0/css/xterm.css" />
  <script src="https://cdn.jsdelivr.net/npm/xterm@5.3.0/lib/xterm.js"></script>
  <script src="https://cdn.jsdelivr.net/npm/xterm-addon-fit@0.8.0/lib/xterm-addon-fit.js"></script>
  <script src="https://cdn.jsdelivr.net/npm/xterm-addon-web-links@0.9.0/lib/xterm-addon-web-links.js"></script>
  <script src="https://cdn.jsdelivr.net/npm/xterm-addon-webgl@0.16.0/lib/xterm-addon-webgl.js"></script>
  <script src="https://cdn.jsdelivr.net/npm/xterm-addon-search@0.13.0/lib/xterm-addon-search.js"></script>
  <link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/github-markdown-css@5.5.1/github-markdown-dark.min.css" />
  <script src="https://cdn.jsdelivr.net/npm/marked@12.0.2/marked.min.js"></script>
  <link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/highlight.js/11.9.0/styles/github-dark.min.css" />
  <script src="https://cdnjs.cloudflare.com/ajax/libs/highlight.js/11.9.0/highlight.min.js"></script>
  <script src="https://cdn.jsdelivr.net/npm/mermaid@10/dist/mermaid.min.js"></script>
  <style>
    /* Syntax Highlighting overrides for file modal */
    #file-modal-code-text code.hljs {
      background: transparent !important;
      padding: 0 !important;
      font-family: inherit !important;
      font-size: inherit !important;
      line-height: inherit !important;
    }
    #file-modal-code-text, #file-modal-code-editor {
      font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, "Liberation Mono", "Courier New", monospace !important;
      font-size: 0.8125rem !important;
      line-height: 1.5rem !important;
      letter-spacing: normal !important;
      tab-size: 2 !important;
      -moz-tab-size: 2 !important;
      box-sizing: border-box !important;
      padding-top: 0 !important;
      padding-bottom: 0 !important;
      padding-left: 1rem !important;
      padding-right: 1rem !important;
      margin: 0 !important;
      border: 0 !important;
    }
    #file-modal-code-editor {
      color: transparent !important;
      caret-color: #38bdf8 !important;
      background: transparent !important;
      outline: none !important;
      resize: none !important;
      overflow: hidden !important;
    }
    #file-modal-code-editor::selection {
      background: rgba(56, 189, 248, 0.25) !important;
      color: transparent !important;
    }
    /* GitHub Markdown Container styling */
    .markdown-body {
      box-sizing: border-box;
      min-width: 200px;
      max-width: 980px;
      margin: 0 auto;
      padding: 24px;
      background-color: transparent !important;
      color: #e2e8f0;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "Noto Sans", Helvetica, Arial, sans-serif;
    }
    .markdown-body pre {
      background-color: #0f172a !important;
      border: 1px solid #334155 !important;
      border-radius: 8px;
    }
    .markdown-body table {
      display: table !important;
      width: 100% !important;
      overflow-x: auto;
    }
    .markdown-body table tr {
      background-color: #0b0f19 !important;
      border-top: 1px solid #1e293b !important;
    }
    .markdown-body table tr:nth-child(2n) {
      background-color: #0f172a !important;
    }
    .markdown-body table th, .markdown-body table td {
      border: 1px solid #334155 !important;
    }
    .markdown-body blockquote {
      color: #94a3b8 !important;
      border-left: .25em solid #475569 !important;
    }
    /* GitHub Alert Callouts */
    .markdown-alert {
      padding: 12px 16px;
      margin-bottom: 16px;
      border-left: 4px solid #3b82f6;
      border-radius: 6px;
      background-color: rgba(30, 41, 59, 0.6);
    }
    .markdown-alert-title {
      display: flex;
      align-items: center;
      gap: 6px;
      font-weight: 600;
      margin-bottom: 6px;
      font-size: 0.875rem;
    }
    .markdown-alert-note { border-left-color: #3b82f6; }
    .markdown-alert-note .markdown-alert-title { color: #60a5fa; }
    .markdown-alert-tip { border-left-color: #10b981; }
    .markdown-alert-tip .markdown-alert-title { color: #34d399; }
    .markdown-alert-important { border-left-color: #a855f7; }
    .markdown-alert-important .markdown-alert-title { color: #c084fc; }
    .markdown-alert-warning { border-left-color: #f59e0b; }
    .markdown-alert-warning .markdown-alert-title { color: #fbbf24; }
    .markdown-alert-caution { border-left-color: #ef4444; }
    .markdown-alert-caution .markdown-alert-title { color: #f87171; }
    /* Embedded Media & File Preview Cards in Markdown / File Views */
    .md-embedded-image-card {
      margin: 10px 0 14px 0;
      border: 1px solid #334155;
      border-radius: 10px;
      background: rgba(15, 23, 42, 0.82);
      overflow: hidden;
    }
    .md-embedded-image-bar {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      padding: 6px 10px;
      background: rgba(2, 6, 23, 0.65);
      border-bottom: 1px solid rgba(51, 65, 85, 0.6);
      font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
      font-size: 11px;
      color: #cbd5e1;
    }
    .md-embedded-image-body {
      padding: 8px;
      display: flex;
      justify-content: center;
      align-items: center;
      background: rgba(2, 6, 23, 0.35);
    }
    .md-embedded-image-body img {
      max-width: 100%;
      max-height: 420px;
      border-radius: 6px;
      cursor: zoom-in;
      object-fit: contain;
    }
    #file-content-modal.hide-image-headers .md-embedded-image-bar {
      display: none !important;
    }
    #file-content-modal.hide-image-headers .md-embedded-image-card {
      border-color: rgba(51, 65, 85, 0.45);
    }
    .md-badge-img {
      display: inline-block !important;
      vertical-align: middle;
      max-height: 28px;
      border-radius: 4px;
    }
    .md-mermaid-card {
      margin: 12px 0 16px 0;
      border: 1px solid #334155;
      border-radius: 10px;
      background: rgba(15, 23, 42, 0.85);
      padding: 12px;
      position: relative;
      overflow-x: auto;
    }
    .md-mermaid-diagram {
      display: flex;
      justify-content: center;
      align-items: center;
      min-height: 48px;
    }
    .md-mermaid-diagram svg {
      max-width: 100%;
      height: auto;
    }
    .md-mermaid-src-toggle {
      position: absolute;
      top: 8px;
      right: 8px;
      font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
      font-size: 10px;
      padding: 2px 7px;
      border-radius: 6px;
      border: 1px solid rgba(71, 85, 105, 0.7);
      background: rgba(2, 6, 23, 0.82);
      color: #94a3b8;
      cursor: pointer;
    }
    .md-mermaid-src-toggle:hover {
      color: #f8fafc;
      border-color: #38bdf8;
    }
    .md-local-file-link {
      color: #38bdf8 !important;
      text-decoration: underline;
      text-decoration-style: dotted;
      text-underline-offset: 3px;
      cursor: pointer;
    }
    .md-local-file-link:hover {
      color: #fb923c !important;
    }
    .md-inline-preview-btn {
      display: inline-flex;
      align-items: center;
      gap: 3px;
      margin-left: 6px;
      padding: 1px 6px;
      border-radius: 9999px;
      border: 1px solid rgba(56, 189, 248, 0.35);
      background: rgba(14, 165, 233, 0.12);
      color: #7dd3fc;
      font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
      font-size: 10px;
      line-height: 1.5;
      cursor: pointer;
      vertical-align: middle;
    }
    .md-inline-preview-btn:hover {
      background: rgba(14, 165, 233, 0.25);
      color: #e0f2fe;
    }
    .md-inline-file-preview {
      margin: 6px 0 12px 0;
      border: 1px solid #334155;
      border-radius: 8px;
      background: #0b1120;
      overflow: hidden;
      font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
    }
    .md-inline-file-preview-hdr {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      padding: 5px 10px;
      background: #0f172a;
      border-bottom: 1px solid #1e293b;
      font-size: 11px;
      color: #94a3b8;
    }
    .md-inline-file-preview-code {
      margin: 0 !important;
      padding: 8px 10px !important;
      max-height: 260px;
      overflow: auto;
      font-size: 12px;
      line-height: 1.45;
      color: #e2e8f0;
      background: transparent !important;
      border: 0 !important;
      white-space: pre;
    }
    .code-inline-file-link {
      color: #38bdf8;
      text-decoration: underline;
      text-decoration-style: dotted;
      text-underline-offset: 2px;
      cursor: pointer;
    }
    .code-inline-file-link:hover {
      color: #fb923c;
    }
    .xterm { height: 100%; padding: 4px; }
    .xterm-viewport { background-color: #020617 !important; -webkit-overflow-scrolling: touch; }
    .xterm-screen { touch-action: pan-y; }
    .modal-pip-mode {
      width: 560px;
      height: 400px;
      right: 20px;
      bottom: 48px;
      border-radius: 16px !important;
      border: 1px solid rgba(249, 115, 22, 0.35) !important;
      box-shadow: 0 24px 64px rgba(0, 0, 0, 0.78) !important;
      overflow: hidden !important;
      z-index: 46 !important;
    }
    .modal-pip-mode > div:first-child {
      cursor: move;
    }
    .modal-pip-resize-handle {
      display: none;
      position: absolute;
      z-index: 35;
    }
    .modal-pip-mode .modal-pip-resize-handle {
      display: block;
    }
    .modal-pip-resize-handle[data-resize="e"] { top: 44px; right: 0; bottom: 14px; width: 6px; cursor: ew-resize; }
    .modal-pip-resize-handle[data-resize="s"] { left: 14px; right: 14px; bottom: 0; height: 6px; cursor: ns-resize; }
    .modal-pip-resize-handle[data-resize="se"] { right: 0; bottom: 0; width: 14px; height: 14px; cursor: nwse-resize; }
    ::-webkit-scrollbar { width: 6px; height: 6px; }
    ::-webkit-scrollbar-track { background: #020617; }
    ::-webkit-scrollbar-thumb { background: #1e293b; border-radius: 3px; }
    ::-webkit-scrollbar-thumb:hover { background: #334155; }
    .scrollbar-none::-webkit-scrollbar { display: none; }
    .scrollbar-none { -ms-overflow-style: none; scrollbar-width: none; }
    .mobile-key {
      -webkit-touch-callout: none;
      -webkit-user-select: none;
      user-select: none;
      touch-action: pan-x;
    }
    #mobile-keys-list {
      -webkit-overflow-scrolling: touch;
      touch-action: pan-x;
      scroll-behavior: smooth;
    }
    /* Drag and drop tab reordering styles */
    .tab-item {
      cursor: pointer;
      user-select: none;
      -webkit-user-select: none;
      transition: background-color 0.15s ease, border-color 0.15s ease, opacity 0.15s ease;
    }
    .tab-item.tab-dragging {
      opacity: 0.45;
      transform: scale(0.97);
    }
    .tab-item.tab-drag-over-left {
      border-left: 2px solid #f97316 !important;
    }
    .tab-item.tab-drag-over-right {
      border-right: 2px solid #f97316 !important;
    }
    /* Floating Editor Terminal & IDE Suggest Popup */
    #floating-terminal-panel {
      min-width: 300px;
      min-height: 180px;
      max-width: calc(100vw - 16px);
      max-height: calc(100vh - 16px);
    }
    #floating-terminal-panel.is-minimized {
      height: auto !important;
      min-height: 0 !important;
    }
    #floating-terminal-panel.is-minimized #floating-term-body,
    #floating-terminal-panel.is-minimized .floating-term-resize-handle {
      display: none !important;
    }
    #floating-term-header {
      cursor: grab;
      touch-action: none;
    }
    #floating-term-header.is-dragging {
      cursor: grabbing;
    }
    .floating-term-resize-handle {
      position: absolute;
      z-index: 10;
      touch-action: none;
    }
    #floating-term-resize-e {
      top: 34px;
      right: 0;
      bottom: 14px;
      width: 6px;
      cursor: ew-resize;
    }
    #floating-term-resize-s {
      left: 10px;
      right: 14px;
      bottom: 0;
      height: 6px;
      cursor: ns-resize;
    }
    #floating-term-resize-se {
      right: 0;
      bottom: 0;
      width: 16px;
      height: 16px;
      cursor: nwse-resize;
      background: linear-gradient(135deg, transparent 50%, rgba(148, 163, 184, 0.45) 50%, rgba(148, 163, 184, 0.45) 62%, transparent 62%, transparent 74%, rgba(249, 115, 22, 0.75) 74%, rgba(249, 115, 22, 0.75) 86%, transparent 86%);
      border-bottom-right-radius: 0.9rem;
    }
    .editor-suggest-item {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 0.5rem;
      width: 100%;
      padding: 0.3rem 0.6rem;
      text-align: left;
      color: #e2e8f0;
      cursor: pointer;
      transition: background-color 0.1s ease;
    }
    .editor-suggest-item:hover,
    .editor-suggest-item.is-active {
      background: rgba(56, 189, 248, 0.18);
      color: #ffffff;
    }
    .editor-suggest-kind {
      font-size: 0.625rem;
      padding: 0.05rem 0.35rem;
      border-radius: 0.375rem;
      text-transform: uppercase;
      letter-spacing: 0.03em;
      flex-shrink: 0;
    }
    .editor-suggest-kind-var { background: rgba(56, 189, 248, 0.16); color: #7dd3fc; border: 1px solid rgba(56, 189, 248, 0.3); }
    .editor-suggest-kind-fn { background: rgba(168, 85, 247, 0.18); color: #d8b4fe; border: 1px solid rgba(168, 85, 247, 0.3); }
    .editor-suggest-kind-cls { background: rgba(245, 158, 11, 0.18); color: #fcd34d; border: 1px solid rgba(245, 158, 11, 0.3); }
    .editor-suggest-kind-kw { background: rgba(249, 115, 22, 0.16); color: #fdba74; border: 1px solid rgba(249, 115, 22, 0.3); }
  </style>
</head>
<body class="h-full flex flex-col font-sans antialiased overflow-hidden select-none bg-[#020617]">

  <!-- LOGIN CONTAINER -->
  <div id="login-view" class="flex-1 flex items-center justify-center p-4">
    <div class="w-full max-w-md bg-slate-900 border border-slate-800 rounded-2xl p-8 shadow-2xl backdrop-blur">
      <div class="flex items-center space-x-3 mb-6">
        <div class="w-10 h-10 rounded-xl bg-orange-500/10 border border-orange-500/20 flex items-center justify-center text-xl">
          🔥
        </div>
        <div>
          <h1 class="text-xl font-bold text-white tracking-tight flex items-center gap-2">
            Fire PM
            <span class="text-xs px-2 py-0.5 rounded-full bg-orange-500/20 text-orange-400 font-mono font-medium">SSH</span>
          </h1>
          <p id="login-card-subtitle" class="text-xs text-slate-400">Persistent Remote Terminal</p>
        </div>
      </div>

      <div id="error-box" class="hidden mb-4 p-3.5 rounded-xl bg-red-500/10 border border-red-500/20 text-red-400 text-sm flex items-start space-x-2">
        <span class="text-base leading-none">⚠️</span>
        <span id="error-msg" class="flex-1"></span>
      </div>

      <form id="login-form" class="space-y-4" onsubmit="handleLogin(event)">
        <div>
          <label class="block text-xs font-semibold uppercase tracking-wider text-slate-400 mb-1.5">Access Password</label>
          <div class="relative">
            <input type="password" id="password" required autofocus autocomplete="current-password"
              placeholder="Enter terminal password"
              class="w-full bg-slate-950 border border-slate-800 rounded-xl px-4 py-3 text-white placeholder-slate-500 focus:outline-none focus:border-orange-500 focus:ring-1 focus:ring-orange-500 transition text-sm">
            <button type="button" onclick="togglePassword()" class="absolute right-3 top-3 text-slate-400 hover:text-slate-200 text-xs px-1 py-0.5">Show</button>
          </div>
        </div>

        <button type="submit" id="submit-btn"
          class="w-full bg-orange-500 hover:bg-orange-600 active:bg-orange-700 text-white font-semibold py-3 rounded-xl transition flex items-center justify-center space-x-2 text-sm shadow-lg shadow-orange-500/20">
          <span>Authenticate & Connect</span>
          <span class="text-xs">→</span>
        </button>
      </form>

      <div class="mt-6 pt-6 border-t border-slate-800/80 flex items-center justify-between text-xs text-slate-500">
        <span class="flex items-center gap-1.5">
          <span class="w-1.5 h-1.5 rounded-full bg-emerald-500"></span>
          Persistent Session
        </span>
        <span>Rate Limited (5 max)</span>
      </div>
    </div>
  </div>

  <!-- TERMINAL CONTAINER -->
  <div id="terminal-view" class="hidden flex-1 flex flex-col h-full relative">
    <!-- Header bar with Quick Action Signal Buttons -->
    <header class="h-12 bg-slate-900 border-b border-slate-800 px-2 sm:px-4 flex items-center justify-between select-none">
      <div class="flex items-center space-x-1.5 sm:space-x-3 min-w-0">
        <span class="text-lg shrink-0">🔥</span>
        <button id="brand-header-btn" onclick="promptUpdateTitle()" class="flex items-center gap-1 group/title text-left bg-transparent border-0 p-0 cursor-pointer min-w-0" title="Click to rename session title">
          <span id="brand-header-title" class="text-xs sm:text-sm font-semibold text-white truncate max-w-[140px] sm:max-w-xs group-hover/title:text-orange-300 transition">Fire PM</span>
          <svg class="w-3 h-3 text-slate-400 opacity-0 group-hover/title:opacity-100 transition shrink-0" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M12 20h9"/><path d="M16.5 3.5a2.121 2.121 0 0 1 3 3L7 19l-4 1 1-4L16.5 3.5z"/></svg>
        </button>
        <span id="conn-badge" class="text-[10px] sm:text-xs px-1.5 sm:px-2 py-0.5 rounded-full bg-emerald-500/20 text-emerald-400 font-mono flex items-center gap-1 shrink-0">
          <span class="w-1.5 h-1.5 rounded-full bg-emerald-400 animate-pulse"></span>
          Connected
        </span>
      </div>

      <!-- Quick Control Action Toolbar -->
      <div class="flex items-center space-x-1 sm:space-x-2 shrink-0">
        <button onclick="sendInterrupt()" title="Break / Interrupt (Ctrl+C)" class="px-2 sm:px-2.5 py-1 text-xs bg-rose-500/20 hover:bg-rose-500/30 text-rose-300 border border-rose-500/30 rounded-lg transition font-mono font-bold flex items-center gap-1">
          <span>⎋</span>
          <span>Ctrl+C</span>
        </button>
        <button onclick="sendSuspend()" title="Suspend Foreground Job (Ctrl+Z)" class="hidden sm:inline-flex px-2 py-1 text-xs bg-slate-800 hover:bg-slate-700 text-slate-300 rounded-lg transition font-mono">^Z</button>
        <button onclick="sendEOF()" title="EOF / Exit (Ctrl+D)" class="hidden sm:inline-flex px-2 py-1 text-xs bg-slate-800 hover:bg-slate-700 text-slate-300 rounded-lg transition font-mono">^D</button>
        <button onclick="sendCtrlW()" title="Send Ctrl+W (Where Is in nano / erase word in bash)" class="hidden sm:inline-flex px-2 py-1 text-xs bg-slate-800 hover:bg-slate-700 text-slate-300 rounded-lg transition font-mono">^W</button>
        <button onclick="clearTerm()" title="Clear Terminal Output" class="hidden sm:inline-flex px-2 py-1 text-xs bg-slate-800 hover:bg-slate-700 text-slate-300 rounded-lg transition">Clear</button>
        <button onclick="termFit()" title="Fit Terminal Window" class="hidden sm:inline-flex px-2 py-1 text-xs bg-slate-800 hover:bg-slate-700 text-slate-300 rounded-lg transition">⛶ Fit</button>
        <button onclick="toggleFullscreen()" title="Fullscreen mode (locks Ctrl+W from closing tab)" class="hidden sm:inline-flex px-2 py-1 text-xs bg-slate-800 hover:bg-slate-700 text-slate-300 rounded-lg transition">⛶ Fullscreen</button>
        <button onclick="toggleTerminalSearch()" title="Search Terminal Output (Ctrl+Shift+F)" class="hidden sm:inline-flex px-2 py-1 text-xs bg-slate-800 hover:bg-slate-700 text-slate-300 rounded-lg transition font-mono items-center gap-1">
          <span>🔍</span>
          <span>Find</span>
        </button>
        <div class="relative hidden sm:inline-block">
          <button id="split-btn" onclick="toggleSplitMenu()" title="Split View: Dual Interactive Tabs (Alt+V / Alt+H)" class="px-2 py-1 text-xs bg-slate-800 hover:bg-slate-700 text-slate-300 rounded-lg transition font-mono flex items-center gap-1">
            <span id="split-icon">◫</span>
            <span id="split-label">Split</span>
          </button>
          <div id="split-menu" class="hidden absolute left-0 top-full mt-1.5 w-44 bg-slate-900 border border-slate-700/80 rounded-xl shadow-2xl p-1.5 z-50 text-xs font-sans space-y-1">
            <button onclick="setSplitMode('none'); closeSplitMenu();" class="w-full text-left px-2.5 py-1.5 rounded-lg hover:bg-slate-800 text-slate-200 flex items-center justify-between">
              <span>⬛ Single Tab</span>
              <span class="text-[10px] text-slate-500 font-mono">Alt+S</span>
            </button>
            <button onclick="setSplitMode('vertical'); closeSplitMenu();" class="w-full text-left px-2.5 py-1.5 rounded-lg hover:bg-slate-800 text-slate-200 flex items-center justify-between">
              <span>◫ Side-by-Side</span>
              <span class="text-[10px] text-slate-500 font-mono">Alt+V</span>
            </button>
            <button onclick="setSplitMode('horizontal'); closeSplitMenu();" class="w-full text-left px-2.5 py-1.5 rounded-lg hover:bg-slate-800 text-slate-200 flex items-center justify-between">
              <span>⬒ Top & Bottom</span>
              <span class="text-[10px] text-slate-500 font-mono">Alt+H</span>
            </button>
            <button onclick="setSplitMode('triple-left'); closeSplitMenu();" class="w-full text-left px-2.5 py-1.5 rounded-lg hover:bg-slate-800 text-slate-200 flex items-center justify-between">
              <span>⚿ 1 Left / 2 Right (3 Panes)</span>
              <span class="text-[10px] text-slate-500 font-mono">Alt+3</span>
            </button>
            <button onclick="setSplitMode('triple-col'); closeSplitMenu();" class="w-full text-left px-2.5 py-1.5 rounded-lg hover:bg-slate-800 text-slate-200 flex items-center justify-between">
              <span>||| 3 Columns</span>
              <span class="text-[10px] text-slate-500 font-mono">Alt+C</span>
            </button>
            <button onclick="setSplitMode('grid'); closeSplitMenu();" class="w-full text-left px-2.5 py-1.5 rounded-lg hover:bg-slate-800 text-slate-200 flex items-center justify-between">
              <span>⊞ 2x2 Quad Grid (4 Panes)</span>
              <span class="text-[10px] text-slate-500 font-mono">Alt+G</span>
            </button>
          </div>
        </div>
        <button id="record-btn" onclick="toggleSessionRecording()" title="Record session to Asciinema (.cast) file" class="hidden sm:inline-flex px-2 py-1 text-xs bg-slate-800 hover:bg-slate-700 text-slate-300 rounded-lg transition font-mono items-center gap-1">
          <span id="record-dot" class="w-2 h-2 rounded-full bg-rose-500"></span>
          <span id="record-text">Rec</span>
        </button>
        <button onclick="copySelectionToClipboard(true)" title="Copy Selected Text (Ctrl+C / Cmd+C)" class="hidden sm:inline-flex px-2 py-1 text-xs bg-slate-800 hover:bg-slate-700 text-slate-300 rounded-lg transition font-mono flex items-center gap-1">
          <svg viewBox="0 0 24 24" width="13" height="13" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" class="text-slate-400">
            <rect x="9" y="9" width="13" height="13" rx="2" ry="2"/>
            <path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/>
          </svg>
          <span>Copy</span>
        </button>
        <button onclick="pasteFromClipboard(true, true)" title="Paste from Clipboard (Ctrl+V / Cmd+V)" class="hidden sm:inline-flex px-2 py-1 text-xs bg-slate-800 hover:bg-slate-700 text-slate-300 rounded-lg transition font-mono flex items-center gap-1">
          <svg viewBox="0 0 24 24" width="13" height="13" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" class="text-slate-400">
            <rect x="8" y="2" width="8" height="4" rx="1" ry="1"/>
            <path d="M16 4h2a2 2 0 0 1 2 2v14a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2h2"/>
          </svg>
          <span>Paste</span>
        </button>
        <div class="relative">
          <button id="notify-btn" onclick="toggleNotificationPanel()" title="Task Alerts & Notifications (Alerts when long commands or Antigravity finish)" class="px-2 py-1 text-xs bg-slate-800 hover:bg-slate-700 text-slate-300 rounded-lg transition font-mono flex items-center gap-1.5">
            <span id="notify-icon">🔔</span>
            <span id="notify-badge" class="w-1.5 h-1.5 rounded-full bg-slate-500"></span>
          </button>
          <div id="notify-panel" class="hidden absolute right-0 top-full mt-1.5 w-72 bg-slate-900/95 backdrop-blur-sm border border-slate-700/80 rounded-xl shadow-2xl shadow-black/50 p-3.5 z-50 text-left font-sans">
            <div class="flex items-center justify-between mb-2.5 pb-2 border-b border-slate-800">
              <span class="text-[11px] font-semibold text-slate-200 uppercase tracking-wider flex items-center gap-1.5">
                <span>🔔</span> Task Alerts & Chimes
              </span>
              <button onclick="playNotificationChime()" title="Test Audio Chime" class="px-2 py-0.5 text-[10px] bg-slate-800 hover:bg-slate-700 text-emerald-300 border border-slate-700 rounded transition font-mono flex items-center gap-1">
                <span>🔊</span> Test
              </button>
            </div>
            
            <div class="space-y-2.5 text-xs">
              <div class="flex items-center justify-between">
                <div>
                  <div class="font-medium text-slate-200">Audio Chime</div>
                  <div class="text-[10px] text-slate-400">Plays gentle chime on completion</div>
                </div>
                <span class="text-[10px] px-2 py-0.5 rounded-full bg-emerald-500/20 text-emerald-400 font-mono">Active</span>
              </div>

              <div class="pt-2 border-t border-slate-800/80">
                <div class="flex items-center justify-between mb-1">
                  <div class="font-medium text-slate-200">Desktop Notification</div>
                  <span id="notify-perm-status" class="text-[10px] font-mono text-slate-400">Checking...</span>
                </div>
                <div id="notify-perm-action" class="mt-1"></div>
              </div>

              <div class="pt-2 border-t border-slate-800/80 text-[10px] text-slate-400 leading-relaxed">
                ⚡ Alerts trigger for commands running <span class="text-slate-300 font-mono">≥ 3s</span>, Antigravity AI turns, and terminal bells.
              </div>
            </div>
          </div>
        </div>
        <div class="relative">
          <button id="network-btn" onclick="toggleLatencyPanel()" title="Network Latency" class="px-2 py-1 text-xs bg-slate-800 hover:bg-slate-700 text-slate-300 rounded-lg transition flex items-center gap-1.5">
            <svg id="wifi-icon" viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
              <path d="M1.42 9a16 16 0 0 1 21.16 0"/>
              <path d="M5 12.55a11 11 0 0 1 14.08 0"/>
              <path d="M8.53 16.11a6 6 0 0 1 6.95 0"/>
              <circle cx="12" cy="20" r="1.5" fill="currentColor" stroke="none"/>
            </svg>
            <span id="latency-badge" class="text-[10px] font-mono hidden">--</span>
          </button>
          <div id="latency-panel" class="hidden absolute right-0 top-full mt-1.5 w-64 bg-slate-900/95 backdrop-blur-sm border border-slate-700/80 rounded-xl shadow-2xl shadow-black/50 p-3.5 z-50">
            <div class="flex items-center justify-between mb-3">
              <span class="text-[11px] font-semibold text-slate-200 uppercase tracking-wider">Network Latency</span>
              <button onclick="measureLatency()" title="Refresh" class="text-slate-500 hover:text-white transition p-0.5">
                <svg id="refresh-icon" viewBox="0 0 24 24" width="12" height="12" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round">
                  <path d="M1 4v6h6"/><path d="M3.51 15a9 9 0 1 0 2.13-9.36L1 10"/>
                </svg>
              </button>
            </div>
            <div class="space-y-2">
              <div class="flex items-center justify-between py-1">
                <div class="flex items-center gap-2">
                  <span id="latency-cs-dot" class="w-1.5 h-1.5 rounded-full bg-slate-600 shrink-0"></span>
                  <span class="text-[11px] text-slate-400">Client ↔ Server</span>
                </div>
                <span id="latency-cs" class="text-[11px] font-mono text-slate-300">—</span>
              </div>
              <div class="flex items-center justify-between py-1">
                <div class="flex items-center gap-2">
                  <span id="latency-st-dot" class="w-1.5 h-1.5 rounded-full bg-slate-600 shrink-0"></span>
                  <span class="text-[11px] text-slate-400">Server ↔ Terminal</span>
                </div>
                <span id="latency-st" class="text-[11px] font-mono text-slate-300">—</span>
              </div>
            </div>
            <div class="mt-3 pt-2.5 border-t border-slate-800/80 text-[10px] text-slate-500 text-center">Auto-refreshing every 3s</div>
          </div>
        </div>
        <div id="readonly-badge" class="hidden px-2.5 py-0.5 rounded-full bg-amber-500/15 border border-amber-500/30 text-amber-300 font-mono text-[11px] sm:text-xs flex items-center gap-1.5 font-medium">
          <span class="w-1.5 h-1.5 rounded-full bg-amber-400 animate-pulse"></span>
          <span>Read-Only Live View</span>
        </div>
        <button id="share-btn" onclick="openShareModal()" title="Share Live Terminal (Read-Only)" class="hidden sm:inline-flex px-2 py-1 text-xs bg-slate-800 hover:bg-slate-700 text-slate-300 rounded-lg transition font-mono flex items-center gap-1.5">
          <svg viewBox="0 0 24 24" width="13" height="13" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" class="text-slate-400">
            <circle cx="18" cy="5" r="3"></circle>
            <circle cx="6" cy="12" r="3"></circle>
            <circle cx="18" cy="19" r="3"></circle>
            <line x1="8.59" y1="13.51" x2="15.42" y2="17.49"></line>
            <line x1="15.41" y1="6.51" x2="8.59" y2="10.49"></line>
          </svg>
          <span class="hidden md:inline">Share</span>
        </button>
        <button id="upload-btn" onclick="triggerFileInput()" title="Upload File to Terminal Directory" class="hidden sm:inline-flex px-2 py-1 text-xs bg-slate-800 hover:bg-slate-700 text-slate-300 rounded-lg transition font-mono flex items-center gap-1.5">
          <svg viewBox="0 0 24 24" width="13" height="13" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" class="text-slate-400">
            <path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/>
            <polyline points="17 8 12 3 7 8"/>
            <line x1="12" y1="3" x2="12" y2="15"/>
          </svg>
          <span class="hidden md:inline">Upload</span>
        </button>
        <input id="file-upload-input" type="file" multiple class="hidden" onchange="handleFileSelect(event)">
        <button id="download-btn" onclick="openDownloadModal()" title="Download File from Remote Server" class="hidden sm:inline-flex px-2 py-1 text-xs bg-slate-800 hover:bg-slate-700 text-slate-300 rounded-lg transition font-mono flex items-center gap-1.5">
          <svg viewBox="0 0 24 24" width="13" height="13" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" class="text-slate-400">
            <path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/>
            <polyline points="7 10 12 15 17 10"/>
            <line x1="12" y1="15" x2="12" y2="3"/>
          </svg>
          <span class="hidden md:inline">Download</span>
        </button>
        <button id="logout-btn" onclick="handleLogout()" class="hidden sm:inline-flex px-2.5 py-1 text-xs bg-red-500/10 hover:bg-red-500/20 text-red-400 border border-red-500/20 rounded-lg transition">Disconnect</button>

        <!-- Mobile Actions Menu Button -->
        <div class="relative sm:hidden">
          <button id="mobile-actions-btn" onclick="toggleMobileActionsMenu()" title="Actions Menu" class="px-2 py-1 text-xs bg-slate-800 hover:bg-slate-700 active:bg-slate-600 text-slate-200 border border-slate-700 rounded-lg transition font-mono flex items-center gap-1">
            <span>⚙️</span>
            <span>Menu</span>
          </button>
          <div id="mobile-actions-menu" class="hidden absolute right-0 top-full mt-1.5 w-56 bg-slate-900/98 backdrop-blur-md border border-slate-700/90 rounded-xl shadow-2xl shadow-black/80 p-2 z-50 text-xs font-sans space-y-1">
            <div class="px-2 py-1 text-[10px] font-semibold text-slate-400 uppercase tracking-wider border-b border-slate-800 flex items-center justify-between">
              <span>Terminal Actions</span>
              <span class="text-slate-500 font-mono">Mobile</span>
            </div>
            
            <button onclick="copySelectionToClipboard(true); closeMobileActionsMenu()" class="w-full px-2.5 py-1.5 text-left text-slate-200 hover:bg-slate-800 rounded-lg flex items-center gap-2 transition">
              <span>📋</span> <span>Copy Selection</span>
            </button>
            <button onclick="pasteFromClipboard(true, true); closeMobileActionsMenu()" class="w-full px-2.5 py-1.5 text-left text-slate-200 hover:bg-slate-800 rounded-lg flex items-center gap-2 transition">
              <span>📥</span> <span>Paste Clipboard</span>
            </button>
            <button onclick="clearTerm(); closeMobileActionsMenu()" class="w-full px-2.5 py-1.5 text-left text-slate-200 hover:bg-slate-800 rounded-lg flex items-center gap-2 transition">
              <span>🧹</span> <span>Clear Terminal</span>
            </button>
            <button onclick="termFit(); closeMobileActionsMenu()" class="w-full px-2.5 py-1.5 text-left text-slate-200 hover:bg-slate-800 rounded-lg flex items-center gap-2 transition">
              <span>⛶</span> <span>Fit Window</span>
            </button>

            <div class="flex items-center justify-between px-2.5 py-1.5 text-slate-300 border-t border-slate-800">
              <span class="flex items-center gap-1.5"><span>🔤</span> Font Size</span>
              <div class="flex items-center space-x-1">
                <button onclick="adjustFontSize(-1)" class="px-2 py-0.5 bg-slate-800 hover:bg-slate-700 text-slate-200 rounded border border-slate-700 font-mono font-bold">A-</button>
                <button onclick="adjustFontSize(1)" class="px-2 py-0.5 bg-slate-800 hover:bg-slate-700 text-slate-200 rounded border border-slate-700 font-mono font-bold">A+</button>
              </div>
            </div>

            <button onclick="toggleMobileBarVisibility(); closeMobileActionsMenu()" class="w-full px-2.5 py-1.5 text-left text-slate-200 hover:bg-slate-800 rounded-lg flex items-center justify-between transition border-t border-slate-800">
              <span class="flex items-center gap-2"><span>⌨️</span> Keypad Bar</span>
              <span id="mobile-bar-status-text" class="text-[10px] font-mono text-emerald-400">Active</span>
            </button>

            <div class="border-t border-slate-800 pt-1">
              <div class="flex items-center justify-between px-2.5 py-1.5 text-slate-300">
                <span class="flex items-center gap-1.5"><span>📑</span> Move Tab</span>
                <div class="flex items-center space-x-1.5">
                  <button onclick="if(activeTabId) moveTab(activeTabId, -1)" class="px-2 py-0.5 bg-slate-800 hover:bg-slate-700 text-slate-200 rounded border border-slate-700 font-mono text-[11px]" title="Move Tab Left">◀ Left</button>
                  <button onclick="if(activeTabId) moveTab(activeTabId, 1)" class="px-2 py-0.5 bg-slate-800 hover:bg-slate-700 text-slate-200 rounded border border-slate-700 font-mono text-[11px]" title="Move Tab Right">Right ▶</button>
                </div>
              </div>
              <button onclick="promptUpdateTitle(); closeMobileActionsMenu()" class="w-full px-2.5 py-1.5 text-left text-slate-200 hover:bg-slate-800 rounded-lg flex items-center gap-2 transition">
                <span>🏷️</span> <span>Rename Session</span>
              </button>
              <button onclick="promptRenameTab(activeTabId); closeMobileActionsMenu()" class="w-full px-2.5 py-1.5 text-left text-slate-200 hover:bg-slate-800 rounded-lg flex items-center gap-2 transition">
                <span>✏️</span> <span>Rename Active Tab</span>
              </button>
              <button onclick="openShareModal(); closeMobileActionsMenu()" class="w-full px-2.5 py-1.5 text-left text-slate-200 hover:bg-slate-800 rounded-lg flex items-center gap-2 transition">
                <span>🔗</span> <span>Share Session</span>
              </button>
              <button onclick="triggerFileInput(); closeMobileActionsMenu()" class="w-full px-2.5 py-1.5 text-left text-slate-200 hover:bg-slate-800 rounded-lg flex items-center gap-2 transition">
                <span>⬆️</span> <span>Upload File</span>
              </button>
              <button onclick="openDownloadModal(); closeMobileActionsMenu()" class="w-full px-2.5 py-1.5 text-left text-slate-200 hover:bg-slate-800 rounded-lg flex items-center gap-2 transition">
                <span>⬇️</span> <span>Download File</span>
              </button>
            </div>

            <div class="border-t border-slate-800 pt-1">
              <button onclick="handleLogout()" class="w-full px-2.5 py-1.5 text-left text-rose-400 hover:bg-rose-500/10 rounded-lg flex items-center gap-2 transition">
                <span>🚪</span> <span>Disconnect</span>
              </button>
            </div>
          </div>
        </div>
      </div>
    </header>

    <!-- Tab Bar -->
    <div id="tab-bar-container" ondragover="handleTabBarDragOver(event)" ondrop="handleTabBarDrop(event)" class="bg-slate-950 border-b border-slate-800/80 px-2 sm:px-3 pt-1 flex items-center justify-between select-none shrink-0 overflow-hidden">
      <div id="tabs-list" class="flex items-center space-x-1 overflow-x-auto scrollbar-none py-0.5 max-w-[calc(100vw-7rem)] sm:max-w-[calc(100vw-12rem)]"></div>
      <div class="flex items-center pl-2 shrink-0">
        <button id="new-tab-btn" onclick="createNewTab()" title="New Terminal Tab (Alt+T / Ctrl+Shift+T)" class="px-2 py-1 bg-slate-800/80 hover:bg-slate-700 text-slate-300 hover:text-white rounded-lg transition text-xs flex items-center gap-1 font-mono">
          <svg viewBox="0 0 24 24" width="12" height="12" fill="none" stroke="currentColor" stroke-width="2.5"><line x1="12" y1="5" x2="12" y2="19"/><line x1="5" y1="12" x2="19" y2="12"/></svg>
          <span class="hidden sm:inline text-[11px]">New Tab</span>
        </button>
      </div>
    </div>

    <!-- Terminal Mounting Area (holds per-tab terminal mount divs) -->
    <div id="terminal-container" class="flex-1 w-full bg-[#020617] relative overflow-hidden">
      <!-- Floating Terminal Search Bar (Ctrl+Shift+F) -->
      <div id="term-search-bar" class="hidden absolute top-3 right-5 z-40 bg-slate-900/95 border border-slate-700/80 rounded-xl px-2.5 py-1.5 shadow-2xl flex items-center gap-2 text-xs font-mono backdrop-blur-md">
        <span class="text-slate-400 text-xs">🔍</span>
        <input type="text" id="term-search-input" placeholder="Find in terminal..." oninput="onTermSearchInput()" onkeydown="onTermSearchKeydown(event)" class="bg-slate-950 border border-slate-800 focus:border-orange-500 text-slate-200 placeholder-slate-500 rounded px-2 py-0.5 w-36 sm:w-52 outline-none text-xs">
        <span id="term-search-results-count" class="text-[10px] text-slate-400 min-w-[2.5rem] text-center shrink-0"></span>
        <button type="button" onclick="termSearchNext(false)" class="p-1 hover:bg-slate-800 rounded text-slate-300 hover:text-white" title="Previous (Shift+Enter)">▲</button>
        <button type="button" onclick="termSearchNext(true)" class="p-1 hover:bg-slate-800 rounded text-slate-300 hover:text-white" title="Next (Enter)">▼</button>
        <button type="button" onclick="closeTerminalSearch()" class="p-1 hover:bg-slate-800 rounded text-slate-400 hover:text-red-400" title="Close (Escape)">✕</button>
      </div>
    </div>

    <!-- MOBILE ACCESSORY KEYPAD BAR -->
    <div id="mobile-accessory-bar" class="hidden w-full bg-slate-900 border-t border-slate-800 select-none z-30 shrink-0 transition-all duration-150">
      <div class="flex items-center justify-between px-1.5 py-1 bg-slate-950/80 border-b border-slate-800/80">
        <div id="mobile-keys-list" class="flex items-center space-x-1 overflow-x-auto scrollbar-none py-0.5 touch-pan-x flex-1 scroll-smooth" ontouchmove="handleMobileKeyTouchMove(event)" ontouchcancel="handleMobileKeyTouchCancel(event)">
          <!-- Essential terminal keys -->
          <button type="button" ontouchstart="handleMobileKeyTouchStart(event, 'esc')" ontouchend="handleMobileKeyTouchEnd(event, 'esc')" onclick="handleMobileKeyClick('esc')" class="mobile-key px-2 py-1 text-xs font-mono font-bold bg-slate-800 active:bg-orange-600 text-slate-200 active:text-white rounded-md border border-slate-700 shadow-sm shrink-0 transition select-none">ESC</button>
          <button type="button" ontouchstart="handleMobileKeyTouchStart(event, 'tab')" ontouchend="handleMobileKeyTouchEnd(event, 'tab')" onclick="handleMobileKeyClick('tab')" class="mobile-key px-2 py-1 text-xs font-mono font-bold bg-slate-800 active:bg-orange-600 text-slate-200 active:text-white rounded-md border border-slate-700 shadow-sm shrink-0 transition select-none">TAB</button>
          <button type="button" id="mobile-key-ctrl" ontouchstart="handleMobileKeyTouchStart(event, 'ctrl')" ontouchend="handleMobileKeyTouchEnd(event, 'ctrl')" onclick="handleMobileKeyClick('ctrl')" class="mobile-key px-2 py-1 text-xs font-mono font-bold bg-slate-800 text-slate-200 rounded-md border border-slate-700 shadow-sm shrink-0 transition select-none">CTRL</button>
          <button type="button" id="mobile-key-alt" ontouchstart="handleMobileKeyTouchStart(event, 'alt')" ontouchend="handleMobileKeyTouchEnd(event, 'alt')" onclick="handleMobileKeyClick('alt')" class="mobile-key px-2 py-1 text-xs font-mono font-bold bg-slate-800 text-slate-200 rounded-md border border-slate-700 shadow-sm shrink-0 transition select-none">ALT</button>
          <button type="button" id="mobile-key-shift" ontouchstart="handleMobileKeyTouchStart(event, 'shift')" ontouchend="handleMobileKeyTouchEnd(event, 'shift')" onclick="handleMobileKeyClick('shift')" class="mobile-key px-2 py-1 text-xs font-mono font-bold bg-slate-800 text-slate-200 rounded-md border border-slate-700 shadow-sm shrink-0 transition select-none">SHIFT</button>
          <button type="button" ontouchstart="handleMobileKeyTouchStart(event, 'enter')" ontouchend="handleMobileKeyTouchEnd(event, 'enter')" onclick="handleMobileKeyClick('enter')" class="mobile-key px-2 py-1 text-xs font-mono font-bold bg-slate-800 active:bg-orange-600 text-slate-200 active:text-white rounded-md border border-slate-700 shadow-sm shrink-0 select-none" title="Enter / Return">RET</button>
          
          <div class="h-4 w-[1px] bg-slate-700/80 shrink-0 mx-0.5"></div>

          <!-- Arrows -->
          <button type="button" ontouchstart="handleMobileKeyTouchStart(event, 'up')" ontouchend="handleMobileKeyTouchEnd(event, 'up')" onmousedown="handleMobileKeyMouseDown(event, 'up')" onmouseup="handleMobileKeyMouseUp(event, 'up')" onmouseleave="handleMobileKeyMouseLeave(event)" onclick="handleMobileKeyClick('up')" title="Up Arrow (Previous Command)" class="mobile-key px-2 py-1 text-xs font-mono font-bold bg-slate-800 active:bg-orange-600 text-slate-200 active:text-white rounded-md border border-slate-700 shadow-sm shrink-0 transition select-none">▲</button>
          <button type="button" ontouchstart="handleMobileKeyTouchStart(event, 'down')" ontouchend="handleMobileKeyTouchEnd(event, 'down')" onmousedown="handleMobileKeyMouseDown(event, 'down')" onmouseup="handleMobileKeyMouseUp(event, 'down')" onmouseleave="handleMobileKeyMouseLeave(event)" onclick="handleMobileKeyClick('down')" title="Down Arrow (Next Command)" class="mobile-key px-2 py-1 text-xs font-mono font-bold bg-slate-800 active:bg-orange-600 text-slate-200 active:text-white rounded-md border border-slate-700 shadow-sm shrink-0 transition select-none">▼</button>
          <button type="button" ontouchstart="handleMobileKeyTouchStart(event, 'left')" ontouchend="handleMobileKeyTouchEnd(event, 'left')" onmousedown="handleMobileKeyMouseDown(event, 'left')" onmouseup="handleMobileKeyMouseUp(event, 'left')" onmouseleave="handleMobileKeyMouseLeave(event)" onclick="handleMobileKeyClick('left')" title="Left Arrow" class="mobile-key px-2 py-1 text-xs font-mono font-bold bg-slate-800 active:bg-orange-600 text-slate-200 active:text-white rounded-md border border-slate-700 shadow-sm shrink-0 transition select-none">◀</button>
          <button type="button" ontouchstart="handleMobileKeyTouchStart(event, 'right')" ontouchend="handleMobileKeyTouchEnd(event, 'right')" onmousedown="handleMobileKeyMouseDown(event, 'right')" onmouseup="handleMobileKeyMouseUp(event, 'right')" onmouseleave="handleMobileKeyMouseLeave(event)" onclick="handleMobileKeyClick('right')" title="Right Arrow" class="mobile-key px-2 py-1 text-xs font-mono font-bold bg-slate-800 active:bg-orange-600 text-slate-200 active:text-white rounded-md border border-slate-700 shadow-sm shrink-0 transition select-none">▶</button>

          <div class="h-4 w-[1px] bg-slate-700/80 shrink-0 mx-0.5"></div>

          <!-- Shell Symbols -->
          <button type="button" ontouchstart="handleMobileKeyTouchStart(event, 'char', '|')" ontouchend="handleMobileKeyTouchEnd(event, 'char', '|')" onclick="handleMobileKeyClick('char', '|')" class="mobile-key px-2 py-1 text-xs font-mono bg-slate-800/90 active:bg-orange-600 text-slate-300 active:text-white rounded-md border border-slate-700/80 shadow-sm shrink-0 select-none">|</button>
          <button type="button" ontouchstart="handleMobileKeyTouchStart(event, 'char', '~')" ontouchend="handleMobileKeyTouchEnd(event, 'char', '~')" onclick="handleMobileKeyClick('char', '~')" class="mobile-key px-2 py-1 text-xs font-mono bg-slate-800/90 active:bg-orange-600 text-slate-300 active:text-white rounded-md border border-slate-700/80 shadow-sm shrink-0 select-none">~</button>
          <button type="button" ontouchstart="handleMobileKeyTouchStart(event, 'char', '/')" ontouchend="handleMobileKeyTouchEnd(event, 'char', '/')" onclick="handleMobileKeyClick('char', '/')" class="mobile-key px-2 py-1 text-xs font-mono bg-slate-800/90 active:bg-orange-600 text-slate-300 active:text-white rounded-md border border-slate-700/80 shadow-sm shrink-0 select-none">/</button>
          <button type="button" ontouchstart="handleMobileKeyTouchStart(event, 'char', '-')" ontouchend="handleMobileKeyTouchEnd(event, 'char', '-')" onclick="handleMobileKeyClick('char', '-')" class="mobile-key px-2 py-1 text-xs font-mono bg-slate-800/90 active:bg-orange-600 text-slate-300 active:text-white rounded-md border border-slate-700/80 shadow-sm shrink-0 select-none">-</button>
          <button type="button" ontouchstart="handleMobileKeyTouchStart(event, 'char', '_')" ontouchend="handleMobileKeyTouchEnd(event, 'char', '_')" onclick="handleMobileKeyClick('char', '_')" class="mobile-key px-2 py-1 text-xs font-mono bg-slate-800/90 active:bg-orange-600 text-slate-300 active:text-white rounded-md border border-slate-700/80 shadow-sm shrink-0 select-none">_</button>
          <button type="button" ontouchstart="handleMobileKeyTouchStart(event, 'char', '$')" ontouchend="handleMobileKeyTouchEnd(event, 'char', '$')" onclick="handleMobileKeyClick('char', '$')" class="mobile-key px-2 py-1 text-xs font-mono bg-slate-800/90 active:bg-orange-600 text-slate-300 active:text-white rounded-md border border-slate-700/80 shadow-sm shrink-0 select-none">$</button>

          <div class="h-4 w-[1px] bg-slate-700/80 shrink-0 mx-0.5"></div>

          <!-- Fast Signals -->
          <button type="button" ontouchstart="handleMobileKeyTouchStart(event, 'sigint')" ontouchend="handleMobileKeyTouchEnd(event, 'sigint')" onclick="handleMobileKeyClick('sigint')" class="mobile-key px-2 py-1 text-xs font-mono font-bold bg-rose-500/20 active:bg-rose-600 text-rose-300 active:text-white rounded-md border border-rose-500/30 shadow-sm shrink-0 select-none">^C</button>
          <button type="button" ontouchstart="handleMobileKeyTouchStart(event, 'eof')" ontouchend="handleMobileKeyTouchEnd(event, 'eof')" onclick="handleMobileKeyClick('eof')" class="mobile-key px-2 py-1 text-xs font-mono font-bold bg-slate-800/90 active:bg-orange-600 text-slate-300 active:text-white rounded-md border border-slate-700/80 shadow-sm shrink-0 select-none">^D</button>
          <button type="button" ontouchstart="handleMobileKeyTouchStart(event, 'clear')" ontouchend="handleMobileKeyTouchEnd(event, 'clear')" onclick="handleMobileKeyClick('clear')" class="mobile-key px-2 py-1 text-xs font-mono font-bold bg-slate-800/90 active:bg-orange-600 text-slate-300 active:text-white rounded-md border border-slate-700/80 shadow-sm shrink-0 select-none">^L</button>
        </div>

        <!-- Utility toggles with scroll buttons -->
        <div class="flex items-center space-x-1 pl-1 shrink-0">
          <button type="button" onclick="scrollMobileKeys(-120)" title="Scroll Left" class="px-1.5 py-1 text-xs bg-slate-800 active:bg-slate-700 text-slate-400 hover:text-white rounded-md border border-slate-700 shrink-0 select-none font-bold">‹</button>
          <button type="button" onclick="scrollMobileKeys(120)" title="Scroll Right" class="px-1.5 py-1 text-xs bg-slate-800 active:bg-slate-700 text-slate-400 hover:text-white rounded-md border border-slate-700 shrink-0 select-none font-bold">›</button>
          <button type="button" ontouchstart="handleMobileKeyTouchStart(event, 'toggle-kbd')" ontouchend="handleMobileKeyTouchEnd(event, 'toggle-kbd')" onclick="handleMobileKeyClick('toggle-kbd')" title="Toggle Keyboard" class="px-2 py-1 text-xs bg-slate-800 active:bg-slate-700 text-slate-300 hover:text-white rounded-md border border-slate-700 shrink-0 select-none">⌨️</button>
          <button type="button" ontouchstart="handleMobileKeyTouchStart(event, 'collapse-bar')" ontouchend="handleMobileKeyTouchEnd(event, 'collapse-bar')" onclick="handleMobileKeyClick('collapse-bar')" id="mobile-collapse-btn" title="Collapse / Expand Key Bar" class="px-1.5 py-1 text-xs bg-slate-800 active:bg-slate-700 text-slate-400 hover:text-white rounded-md border border-slate-700 shrink-0 select-none font-bold">⌄</button>
        </div>
      </div>
    </div>

    <!-- Drag & Drop Upload Overlay -->
    <div id="drop-overlay" class="hidden absolute inset-0 z-40 bg-slate-950/85 backdrop-blur-sm border-2 border-dashed border-orange-500 rounded-lg flex flex-col items-center justify-center pointer-events-none transition-all duration-150">
      <div class="p-6 rounded-2xl bg-slate-900 border border-slate-700 shadow-2xl flex flex-col items-center gap-3 text-center max-w-sm mx-4">
        <div class="w-14 h-14 rounded-2xl bg-orange-500/20 text-orange-400 flex items-center justify-center text-3xl animate-bounce">
          📁
        </div>
        <div>
          <div class="font-semibold text-white text-sm sm:text-base">Drop files to upload</div>
          <div id="drop-target-dir" class="text-xs font-mono text-orange-300 mt-1.5 px-2.5 py-1 bg-slate-950 rounded-lg border border-slate-800 break-all">...</div>
        </div>
        <div class="text-[11px] text-slate-400">Files will be uploaded directly to the active shell directory</div>
      </div>
    </div>


    <!-- Toast Notification -->
    <div id="term-toast" class="pointer-events-none fixed bottom-6 right-6 z-50 transition-all duration-200 opacity-0 translate-y-2 bg-slate-800/95 border border-slate-700 text-slate-200 text-xs px-3 py-1.5 rounded-lg shadow-xl font-mono flex items-center gap-2">
      <span id="term-toast-msg">Copied to clipboard</span>
    </div>

    <!-- Upload Progress Card -->
    <div id="upload-progress-card" class="hidden fixed bottom-6 left-6 z-50 bg-slate-900/95 backdrop-blur border border-slate-700/80 rounded-xl shadow-2xl p-3.5 w-80 max-w-[calc(100vw-3rem)] font-sans text-xs">
      <div class="flex items-center justify-between mb-1.5">
        <span id="upload-filename" class="font-mono text-slate-200 truncate max-w-[190px]">uploading...</span>
        <span id="upload-percent" class="font-mono text-orange-400 font-semibold">0%</span>
      </div>
      <div class="w-full bg-slate-800 rounded-full h-1.5 overflow-hidden">
        <div id="upload-bar" class="bg-orange-500 h-full w-0 transition-all duration-100"></div>
      </div>
      <div class="flex items-center justify-between mt-1.5 text-[10px] text-slate-500 font-mono">
        <span id="upload-bytes">0 B / 0 B</span>
        <span>Uploading...</span>
      </div>
    </div>

    <!-- Download Modal Dialog with Autocomplete -->
    <div id="download-modal" class="hidden fixed inset-0 z-50 bg-black/60 backdrop-blur-sm flex items-center justify-center p-4">
      <div class="bg-slate-900 border border-slate-700 rounded-2xl shadow-2xl p-5 w-full max-w-lg text-left font-sans">
        <div class="flex items-center justify-between mb-3 pb-2 border-b border-slate-800">
          <div class="flex items-center gap-2">
            <span class="text-base">📥</span>
            <span class="font-semibold text-sm text-white">Download Remote File</span>
          </div>
          <button type="button" onclick="closeDownloadModal()" class="text-slate-400 hover:text-slate-200 text-sm p-1">✕</button>
        </div>
        <form onsubmit="handleDownloadSubmit(event)" class="space-y-3.5">
          <div class="relative">
            <label class="block text-xs font-medium text-slate-300 mb-1">File Path to Download</label>
            <div class="text-[11px] text-slate-400 mb-1.5 font-mono truncate">
              Working directory: <span id="download-cwd-hint" class="text-orange-300">/root</span>
            </div>
            <div class="relative">
              <input type="text" id="download-path-input" required autocomplete="off" spellcheck="false"
                     placeholder="Type or select a file/directory..."
                     class="w-full bg-slate-950 border border-slate-700 rounded-xl px-3.5 py-2.5 text-xs text-white font-mono placeholder:text-slate-600 focus:outline-none focus:border-orange-500 focus:ring-1 focus:ring-orange-500 pr-8">
              <div id="download-spinner" class="hidden absolute right-2.5 top-2.5 text-slate-400 animate-spin text-xs">⟳</div>
            </div>
            <!-- Download Autocomplete Dropdown -->
            <div id="download-suggestions" class="hidden absolute left-0 right-0 top-full mt-1.5 z-50 bg-slate-950/95 border border-slate-700 rounded-xl shadow-2xl max-h-56 overflow-y-auto font-mono text-xs backdrop-blur-sm divide-y divide-slate-800/60">
            </div>
            <p class="text-[10px] text-slate-500 mt-1 flex items-center justify-between">
              <span>Use <kbd class="px-1 py-0.5 bg-slate-800 rounded text-slate-300">Tab</kbd> or <kbd class="px-1 py-0.5 bg-slate-800 rounded text-slate-300">↑↓</kbd> to complete suggestions.</span>
              <span id="download-count-badge" class="text-slate-400"></span>
            </p>
          </div>

          <!-- Download Folder Information Hint -->
          <div class="pt-0.5 pb-0.5">
            <div class="flex items-center gap-2 p-2.5 bg-slate-950/60 border border-slate-800 rounded-xl text-slate-400 text-xs">
              <span class="text-sm">📦</span>
              <span class="text-[11px] leading-tight">Folders are automatically packaged as <code class="text-orange-300 font-mono">.zip</code> archives. Files are downloaded directly.</span>
            </div>
          </div>

          <!-- Error Alert Banner -->
          <div id="download-error-banner" class="hidden p-2.5 rounded-xl bg-red-500/10 border border-red-500/30 text-red-300 text-xs flex items-start gap-2">
            <span class="shrink-0 text-sm">⚠️</span>
            <span id="download-error-msg" class="flex-1"></span>
          </div>

          <div class="flex items-center justify-end gap-2 pt-1">
            <button type="button" onclick="closeDownloadModal()" class="px-3 py-1.5 text-xs bg-slate-800 hover:bg-slate-700 text-slate-300 rounded-xl transition">Cancel</button>
            <button type="submit" id="download-submit-btn" class="px-3.5 py-1.5 text-xs bg-orange-500 hover:bg-orange-600 text-white font-semibold rounded-xl transition flex items-center gap-1.5 shadow-lg shadow-orange-500/20">
              <span id="download-submit-label">Download</span>
              <span class="text-[10px]">↓</span>
            </button>
          </div>
        </form>
      </div>
    </div>

    <!-- Upload Modal Dialog with Destination Autocomplete -->
    <div id="upload-modal" class="hidden fixed inset-0 z-50 bg-black/60 backdrop-blur-sm flex items-center justify-center p-4">
      <div class="bg-slate-900 border border-slate-700 rounded-2xl shadow-2xl p-5 w-full max-w-lg text-left font-sans">
        <div class="flex items-center justify-between mb-3 pb-2 border-b border-slate-800">
          <div class="flex items-center gap-2">
            <span class="text-base">📤</span>
            <div>
              <span class="font-semibold text-sm text-white block">Upload Files</span>
              <span class="text-[11px] text-slate-400">Choose destination directory and files to upload</span>
            </div>
          </div>
          <button type="button" onclick="closeUploadModal()" class="text-slate-400 hover:text-slate-200 text-sm p-1">✕</button>
        </div>
        <form onsubmit="handleUploadSubmit(event)" class="space-y-3.5">
          <!-- Destination Directory Field -->
          <div class="relative">
            <label class="block text-xs font-medium text-slate-300 mb-1">Destination Directory</label>
            <div class="relative">
              <input type="text" id="upload-dest-input" required autocomplete="off" spellcheck="false"
                     placeholder="/root or relative path..."
                     class="w-full bg-slate-950 border border-slate-700 rounded-xl px-3.5 py-2.5 text-xs text-white font-mono placeholder:text-slate-600 focus:outline-none focus:border-orange-500 focus:ring-1 focus:ring-orange-500 pr-8">
              <div id="upload-dest-spinner" class="hidden absolute right-2.5 top-2.5 text-slate-400 animate-spin text-xs">⟳</div>
            </div>
            <!-- Upload Destination Dropdown -->
            <div id="upload-dest-suggestions" class="hidden absolute left-0 right-0 top-full mt-1.5 z-50 bg-slate-950/95 border border-slate-700 rounded-xl shadow-2xl max-h-52 overflow-y-auto font-mono text-xs backdrop-blur-sm divide-y divide-slate-800/60">
            </div>
            <p class="text-[10px] text-slate-500 mt-1">Files will be saved into this directory on the remote server.</p>
          </div>

          <!-- Selected Files Display / File Picker -->
          <div>
            <div class="flex items-center justify-between mb-1">
              <label class="block text-xs font-medium text-slate-300">Files to Upload</label>
              <button type="button" onclick="document.getElementById('upload-modal-file-input').click()" class="text-[11px] text-orange-400 hover:text-orange-300 transition">
                + Select More
              </button>
            </div>
            <input id="upload-modal-file-input" type="file" multiple class="hidden" onchange="handleModalFileSelect(event)">
            <div id="upload-files-list" class="bg-slate-950 border border-slate-800 rounded-xl p-2.5 max-h-36 overflow-y-auto space-y-1 text-xs font-mono">
              <div class="text-slate-500 text-[11px] text-center py-3">No files selected. Drag & drop files here or click "+ Select More".</div>
            </div>
          </div>

          <div class="flex items-center justify-end gap-2 pt-2">
            <button type="button" onclick="closeUploadModal()" class="px-3 py-1.5 text-xs bg-slate-800 hover:bg-slate-700 text-slate-300 rounded-xl transition">Cancel</button>
            <button type="submit" id="start-upload-btn" class="px-3.5 py-1.5 text-xs bg-orange-500 hover:bg-orange-600 text-white font-semibold rounded-xl transition flex items-center gap-1.5 shadow-lg shadow-orange-500/20 disabled:opacity-50 disabled:cursor-not-allowed">
              <span>Start Upload</span>
              <span class="text-[10px]">↑</span>
            </button>
          </div>
        </form>
      </div>
    </div>

    <!-- Session Share Modal Dialog -->
    <div id="share-modal" class="hidden fixed inset-0 z-50 bg-black/60 backdrop-blur-sm flex items-center justify-center p-4">
      <div class="bg-slate-900 border border-slate-700 rounded-2xl shadow-2xl p-5 w-full max-w-lg text-left font-sans max-h-[90vh] flex flex-col">
        <div class="flex items-center justify-between mb-3 pb-2 border-b border-slate-800 shrink-0">
          <div class="flex items-center gap-2">
            <span class="text-base">👥</span>
            <div>
              <span class="font-semibold text-sm text-white block">Share Live Terminal Session</span>
              <span class="text-[11px] text-slate-400">Generate a secure read-only live viewing link.</span>
            </div>
          </div>
          <button type="button" onclick="closeShareModal()" class="text-slate-400 hover:text-slate-200 text-sm p-1">✕</button>
        </div>

        <div class="overflow-y-auto pr-1 space-y-4 flex-1 scrollbar-thin scrollbar-thumb-slate-700">
          <!-- Generate Link Form -->
          <form onsubmit="handleCreateShare(event)" class="bg-slate-950/60 border border-slate-800/80 rounded-xl p-3.5 space-y-3">
            <div class="grid grid-cols-1 sm:grid-cols-2 gap-3">
              <div>
                <label class="block text-xs font-medium text-slate-300 mb-1">Session Label (Optional)</label>
                <input type="text" id="share-label-input" placeholder="e.g. Code Review" maxlength="30"
                       class="w-full bg-slate-900 border border-slate-700 rounded-lg px-3 py-1.5 text-xs text-white font-mono placeholder:text-slate-600 focus:outline-none focus:border-orange-500">
              </div>
              <div>
                <label class="block text-xs font-medium text-slate-300 mb-1">Link Expiration</label>
                <select id="share-expiry-select" class="w-full bg-slate-900 border border-slate-700 rounded-lg px-3 py-1.5 text-xs text-white font-mono focus:outline-none focus:border-orange-500">
                  <option value="3600" selected>1 Hour</option>
                  <option value="21600">6 Hours</option>
                  <option value="86400">24 Hours</option>
                  <option value="0">Until Session Ends</option>
                </select>
              </div>
            </div>
            <div class="flex justify-end pt-1">
              <button type="submit" id="create-share-btn" class="px-3.5 py-1.5 text-xs bg-orange-500 hover:bg-orange-600 text-white font-semibold rounded-lg transition flex items-center gap-1.5 shadow-md shadow-orange-500/20">
                <span>Generate Read-Only Link</span>
                <span class="text-xs">🔗</span>
              </button>
            </div>
          </form>

          <!-- Newly Created Share Link Alert -->
          <div id="new-share-result" class="hidden bg-emerald-500/10 border border-emerald-500/30 rounded-xl p-3 space-y-2">
            <div class="flex items-center justify-between text-xs text-emerald-400 font-medium">
              <span>✓ Read-Only Share Link Ready</span>
              <span class="text-[11px] text-emerald-400/80">Viewers cannot type or run commands</span>
            </div>
            <div class="flex items-center gap-2">
              <input type="text" id="new-share-url" readonly
                     class="flex-1 bg-slate-950 border border-emerald-500/30 rounded-lg px-2.5 py-1.5 text-xs text-slate-200 font-mono select-all">
              <button type="button" onclick="copyShareUrl()" id="copy-share-btn"
                      class="px-3 py-1.5 text-xs bg-emerald-600 hover:bg-emerald-500 text-white rounded-lg transition font-mono shrink-0">
                Copy Link
              </button>
            </div>
          </div>

          <!-- Active Shares List -->
          <div>
            <div class="flex items-center justify-between mb-2">
              <span class="text-xs font-semibold text-slate-300">Active Share Links</span>
              <button type="button" onclick="loadShareLinks()" class="text-[11px] text-orange-400 hover:underline">Refresh</button>
            </div>
            <div id="active-shares-container" class="space-y-2 text-xs">
              <div class="text-slate-500 text-center py-3">Loading active links...</div>
            </div>
          </div>
        </div>

        <div class="flex items-center justify-end pt-3 border-t border-slate-800 shrink-0 mt-3">
          <button type="button" onclick="closeShareModal()" class="px-3.5 py-1.5 text-xs bg-slate-800 hover:bg-slate-700 text-slate-300 rounded-xl transition">Done</button>
        </div>
      </div>
    </div>

    <!-- Session Closed Modal Dialog -->
    <div id="session-closed-modal" class="hidden fixed inset-0 z-50 bg-slate-950/85 backdrop-blur-sm flex items-center justify-center p-4">
      <div class="bg-slate-900 border border-slate-700/80 rounded-2xl shadow-2xl p-6 w-full max-w-md text-center font-sans space-y-4">
        <div class="w-14 h-14 mx-auto rounded-2xl bg-amber-500/10 border border-amber-500/20 text-amber-400 flex items-center justify-center text-3xl">
          🔌
        </div>
        <div>
          <h2 class="text-base sm:text-lg font-bold text-white tracking-tight">SSH Session Closed</h2>
          <p id="session-closed-msg" class="text-xs text-slate-300 mt-2 leading-relaxed">
            This remote web terminal session was closed (<code class="px-1.5 py-0.5 rounded bg-slate-950 text-orange-400 font-mono text-[11px]">fire ssh close</code>).
          </p>
        </div>
        <div class="p-3.5 rounded-xl bg-slate-950/80 border border-slate-800 text-[11px] text-slate-400 text-left font-mono space-y-1.5">
          <div class="text-slate-500 text-[10px] uppercase font-bold tracking-wider">To start a new session:</div>
          <div class="text-slate-300"># On your server terminal:</div>
          <div class="text-orange-400 font-bold">$ fire ssh</div>
        </div>
        <div class="flex items-center justify-center gap-2 pt-1">
          <button type="button" onclick="handleSessionClosedReload()" class="w-full py-2.5 px-4 text-xs bg-orange-500 hover:bg-orange-600 active:bg-orange-700 text-white font-semibold rounded-xl transition shadow-lg shadow-orange-500/20 flex items-center justify-center gap-2">
            <span>🔄 Reconnect / Login</span>
          </button>
        </div>
      </div>
    </div>

    <!-- Terminal File & Image Hover Quick Actions Menu -->
    <div id="file-hover-menu" class="hidden fixed z-50 p-2.5 bg-slate-950/95 border border-slate-700/80 rounded-2xl shadow-2xl backdrop-blur-md transition-opacity duration-150 font-sans max-w-sm select-none">
      <!-- File Info Header -->
      <div class="flex items-center gap-2.5 px-1 pb-2 border-b border-slate-800/80 mb-2">
        <div id="file-hover-icon-box" class="w-8 h-8 rounded-lg bg-slate-900 border border-slate-800 flex items-center justify-center shrink-0 overflow-hidden">
          <span id="file-hover-icon" class="text-base">📄</span>
          <img id="file-hover-thumb" class="hidden max-w-full max-h-full object-contain" alt="Thumb">
        </div>
        <div class="min-w-0 flex-1">
          <div id="file-hover-name" class="text-xs font-semibold text-white font-mono truncate">file.txt</div>
          <div id="file-hover-path" class="text-[10px] text-slate-400 font-mono truncate" title="Full Path">/path/to/file.txt</div>
        </div>
        <span id="file-hover-badge" class="hidden text-[9px] uppercase px-1.5 py-0.5 rounded bg-slate-800 text-slate-400 font-mono font-medium"></span>
      </div>

      <!-- Quick Action Buttons -->
      <div class="flex items-center gap-1.5 flex-wrap">
        <button type="button" id="file-hover-btn-cat" class="px-2.5 py-1 text-xs bg-slate-800/90 hover:bg-slate-700 text-slate-200 hover:text-white rounded-xl transition flex items-center gap-1.5 font-medium border border-slate-700/60 shadow-sm" title="View content in modal">
          <span>👁️</span> <span id="file-hover-btn-cat-text">View File</span>
        </button>

        <button type="button" id="file-hover-btn-edit" class="px-2.5 py-1 text-xs bg-orange-500/20 hover:bg-orange-500/30 text-orange-300 hover:text-orange-200 rounded-xl transition flex items-center gap-1.5 font-medium border border-orange-500/30 shadow-sm" title="Edit with nano in a new tab">
          <span>✏️</span> <span>Edit</span>
        </button>

        <button type="button" id="file-hover-btn-dir" class="hidden px-2.5 py-1 text-xs bg-sky-500/20 hover:bg-sky-500/30 text-sky-300 hover:text-sky-200 rounded-xl transition flex items-center gap-1.5 font-medium border border-sky-500/30 shadow-sm" title="Browse folder contents in modal">
          <span>📁</span> <span>Browse</span>
        </button>

        <button type="button" id="file-hover-btn-img" class="hidden px-2.5 py-1 text-xs bg-sky-500/20 hover:bg-sky-500/30 text-sky-300 hover:text-sky-200 rounded-xl transition flex items-center gap-1.5 font-medium border border-sky-500/30 shadow-sm" title="Preview image in Lightbox viewer">
          <span>🖼️</span> <span>View Image</span>
        </button>

        <button type="button" id="file-hover-btn-copy" class="px-2 py-1 text-xs bg-slate-800/90 hover:bg-slate-700 text-slate-300 hover:text-white rounded-xl transition flex items-center gap-1 border border-slate-700/60" title="Copy path to clipboard">
          <span>📋</span> <span>Copy</span>
        </button>

        <button type="button" id="file-hover-btn-dl" class="px-2 py-1 text-xs bg-slate-800/90 hover:bg-slate-700 text-slate-300 hover:text-white rounded-xl transition flex items-center gap-1 border border-slate-700/60" title="Download">
          <span>↓</span> <span>Download</span>
        </button>
      </div>
    </div>

    <!-- Terminal Selection Quick Actions Drop-up Menu -->
    <div id="terminal-selection-menu" class="hidden fixed z-50 bg-slate-900/95 border border-slate-700/80 rounded-xl shadow-2xl backdrop-blur-md p-1 flex items-center gap-1 select-none font-mono text-xs transition-opacity duration-150">
      <button type="button" id="term-sel-btn-run" onclick="runSelectionCommand()" class="px-2.5 py-1 rounded-lg bg-orange-500/20 hover:bg-orange-500/30 text-orange-300 hover:text-orange-200 border border-orange-500/30 transition flex items-center gap-1.5 font-medium" title="Execute command in active tab directory">
        <span>▶</span> <span>Run Command</span>
      </button>
      <button type="button" id="term-sel-btn-copy" onclick="copySelectionText()" class="px-2.5 py-1 rounded-lg bg-slate-800 hover:bg-slate-700 text-slate-300 hover:text-white transition flex items-center gap-1.5" title="Copy text to clipboard">
        <span>📋</span> <span>Copy</span>
      </button>
    </div>

    <!-- Quick Command Execution Dialog -->
    <div id="quick-exec-modal" class="hidden fixed inset-0 z-50 bg-black/60 backdrop-blur-sm flex items-center justify-center p-3 sm:p-6 font-mono select-none">
      <div class="relative w-full max-w-3xl bg-slate-950 border border-slate-800 rounded-2xl shadow-2xl flex flex-col max-h-[85vh] overflow-hidden select-text">
        <!-- Header -->
        <div class="p-3 bg-slate-900/80 border-b border-slate-800 flex flex-col gap-2 shrink-0 select-none">
          <div class="flex items-center justify-between gap-2">
            <div class="flex items-center gap-2 min-w-0">
              <span class="text-base">⚡</span>
              <span class="text-xs font-semibold text-white tracking-wide">Quick Command</span>
              <span id="quick-exec-badge" class="px-2 py-0.5 rounded-full text-[10px] font-mono font-medium bg-sky-500/20 text-sky-300 border border-sky-500/30">Ready</span>
            </div>
            <div class="flex items-center gap-1.5 shrink-0">
              <button type="button" id="quick-exec-kill-btn" onclick="killQuickExec()" class="hidden px-2.5 py-1 rounded-lg bg-red-500/20 hover:bg-red-500/30 text-red-300 border border-red-500/30 text-xs font-medium transition flex items-center gap-1" title="Stop process">
                <span>⏹</span> <span>Stop</span>
              </button>
              <button type="button" onclick="copyQuickExecOutput()" class="px-2.5 py-1 rounded-lg bg-slate-800 hover:bg-slate-700 text-slate-300 hover:text-white text-xs transition flex items-center gap-1" title="Copy output">
                <span>📋</span> <span class="hidden sm:inline">Copy</span>
              </button>
              <button type="button" onclick="closeQuickExecModal()" class="p-1 px-2 rounded-lg bg-slate-800 hover:bg-red-500/20 hover:text-red-400 text-slate-400 border border-slate-700 text-xs transition" title="Close (Escape)">✕</button>
            </div>
          </div>
          <!-- Edit & Re-run Bar -->
          <div class="flex items-center gap-2">
            <div class="relative flex-1">
              <input type="text" id="quick-exec-input" placeholder="Enter command to run..." onkeydown="if(event.key==='Enter') rerunQuickExec();" class="w-full bg-slate-950 border border-slate-700/80 rounded-xl px-3 py-1.5 text-xs font-mono text-orange-300 placeholder-slate-500 focus:outline-none focus:border-orange-500/60" spellcheck="false" autocomplete="off" />
            </div>
            <button type="button" onclick="rerunQuickExec()" id="quick-exec-run-btn" class="px-3 py-1.5 bg-orange-500 hover:bg-orange-600 text-white rounded-xl text-xs font-mono font-medium flex items-center gap-1.5 transition shrink-0 shadow-sm">
              <span>↻</span> <span>Re-run</span>
            </button>
          </div>
          <div class="text-[10px] text-slate-400 truncate flex items-center gap-2">
            <span class="text-slate-500">Directory:</span>
            <span id="quick-exec-cwd" class="text-slate-300 font-mono truncate">/root</span>
          </div>
        </div>

        <!-- Output Body -->
        <div id="quick-exec-viewport" class="flex-1 overflow-auto p-4 bg-slate-950 font-mono text-xs text-slate-200 select-text leading-5">
          <pre id="quick-exec-output" class="m-0 whitespace-pre-wrap break-words font-mono"></pre>
          <div id="quick-exec-spinner" class="hidden mt-2 text-orange-400 text-xs flex items-center gap-2">
            <span class="animate-spin">⟳</span> <span>Executing...</span>
          </div>
        </div>
      </div>
    </div>

    <!-- Terminal Image Output Detected Toast Chip -->
    <div id="image-output-chip" class="hidden fixed bottom-6 right-6 z-40 max-w-sm bg-slate-900/95 border border-orange-500/40 rounded-2xl shadow-2xl backdrop-blur-md p-3 flex items-center gap-3 transition-all duration-300 transform translate-y-2 select-none">
      <div class="relative w-12 h-12 rounded-xl bg-slate-950 border border-slate-800 overflow-hidden shrink-0 flex items-center justify-center cursor-pointer hover:opacity-80 transition" id="image-chip-thumb-container" title="Click to inspect image">
        <img id="image-chip-img" class="max-w-full max-h-full object-contain" alt="Thumb">
      </div>
      <div class="min-w-0 flex-1">
        <div class="flex items-center gap-1.5 text-[10px] font-semibold text-orange-400 uppercase tracking-wider">
          <span>🖼️</span> Image Generated
        </div>
        <div id="image-chip-name" class="text-xs font-mono text-white truncate font-medium mt-0.5"></div>
        <div class="text-[10px] text-slate-400 font-mono" id="image-chip-dims"></div>
      </div>
      <div class="flex items-center gap-1 shrink-0">
        <button type="button" id="image-chip-view-btn" class="px-2.5 py-1 text-xs bg-orange-500 hover:bg-orange-600 text-white font-medium rounded-lg transition shadow">View</button>
        <button type="button" onclick="dismissImageOutputChip()" class="p-1 text-slate-400 hover:text-white text-xs rounded-lg transition">✕</button>
      </div>
    </div>

    <!-- Image Preview Lightbox Modal -->
    <div id="image-preview-modal" class="hidden fixed inset-0 z-50 bg-black/85 backdrop-blur-md flex flex-col justify-between font-sans select-none">
      <!-- Top Bar -->
      <div class="flex items-center justify-between px-4 py-3 bg-slate-950/80 border-b border-slate-800/80 shrink-0">
        <div class="flex items-center gap-3 min-w-0">
          <button type="button" id="image-modal-back-btn" onclick="navigateModalBack()" class="hidden px-2 py-1 bg-slate-900 hover:bg-slate-800 border border-slate-700 rounded-xl text-xs text-slate-300 hover:text-white transition flex items-center gap-1 font-mono shrink-0" title="Back to previous preview">
            <span>←</span> <span class="hidden sm:inline">Back</span>
          </button>
          <span id="image-modal-icon" class="text-lg">🖼️</span>
          <div class="min-w-0">
            <div class="flex items-center gap-2">
              <span id="image-modal-title" class="text-sm font-semibold text-white truncate font-mono">image.png</span>
              <span id="image-modal-counter" class="hidden px-2 py-0.5 rounded-full text-[10px] font-mono bg-orange-500/20 text-orange-300 border border-orange-500/30">1 / 1</span>
              <span id="image-modal-folder-badge" class="hidden px-2 py-0.5 rounded-full text-[10px] font-mono bg-slate-800 text-slate-300 cursor-pointer hover:text-white transition" title="Open containing folder" onclick="openCurrentPreviewFolder()">📁 folder</span>
            </div>
            <div id="image-modal-path" class="text-[11px] text-slate-400 font-mono truncate max-w-lg cursor-pointer hover:text-orange-300 transition" title="Click to copy path" onclick="copyModalImagePath()"></div>
          </div>
        </div>

        <!-- Controls Toolbar -->
        <div class="flex items-center gap-1.5 shrink-0">
          <div id="image-modal-zoom-group" class="flex items-center bg-slate-900/90 border border-slate-700/80 rounded-xl px-1.5 py-1 text-xs mr-2 font-mono text-slate-300">
            <button type="button" onclick="zoomImagePreview(-0.25)" class="px-2 py-0.5 hover:bg-slate-800 rounded transition text-slate-200" title="Zoom Out (-)">−</button>
            <span id="image-modal-zoom" class="px-2 min-w-[50px] text-center text-[11px] font-semibold text-orange-400">100%</span>
            <button type="button" onclick="zoomImagePreview(0.25)" class="px-2 py-0.5 hover:bg-slate-800 rounded transition text-slate-200" title="Zoom In (+)">+</button>
            <button type="button" onclick="resetImagePreviewZoom()" class="px-2 py-0.5 hover:bg-slate-800 rounded transition text-slate-400 hover:text-white" title="Reset Zoom (0)">1:1</button>
            <button type="button" onclick="fitImagePreviewToScreen()" class="px-2 py-0.5 hover:bg-slate-800 rounded transition text-slate-400 hover:text-white" title="Fit to Screen">⊡</button>
          </div>

          <button type="button" id="image-modal-pip-btn" onclick="handleMediaModalPiPClick()" class="px-2.5 py-1.5 bg-slate-900 hover:bg-slate-800 border border-slate-700 rounded-xl text-xs text-slate-300 hover:text-white transition flex items-center gap-1" title="Floating Picture-in-Picture">
            <span>⧉</span> <span class="hidden sm:inline">PiP</span>
          </button>
          <button type="button" onclick="copyModalImagePath()" class="px-2.5 py-1.5 bg-slate-900 hover:bg-slate-800 border border-slate-700 rounded-xl text-xs text-slate-300 hover:text-white transition flex items-center gap-1" title="Copy Path">
            <span>📋</span> <span class="hidden sm:inline">Copy Path</span>
          </button>
          <button type="button" onclick="downloadModalImage()" class="px-2.5 py-1.5 bg-slate-900 hover:bg-slate-800 border border-slate-700 rounded-xl text-xs text-slate-300 hover:text-white transition flex items-center gap-1" title="Download">
            <span>↓</span> <span class="hidden sm:inline">Download</span>
          </button>
          <button type="button" onclick="openModalImageInNewTab()" class="px-2.5 py-1.5 bg-slate-900 hover:bg-slate-800 border border-slate-700 rounded-xl text-xs text-slate-300 hover:text-white transition flex items-center gap-1" title="Open In New Tab">
            <span>↗</span>
          </button>
          <button type="button" onclick="closeImagePreviewModal()" class="ml-2 p-1.5 px-2 bg-slate-800 hover:bg-red-500/20 hover:text-red-400 rounded-xl text-slate-400 hover:border-red-500/30 border border-slate-700 text-sm transition" title="Close (Escape)">✕</button>
        </div>
      </div>

      <!-- Main Viewer Viewport -->
      <div id="image-modal-viewport" class="flex-1 relative overflow-hidden flex items-center justify-center p-4 cursor-grab active:cursor-grabbing bg-slate-950/50" style="background-image: radial-gradient(#1e293b 1px, transparent 1px); background-size: 24px 24px;">
        <button type="button" id="image-modal-prev-btn" onclick="navigateImagePreview(-1)" class="hidden absolute left-4 top-1/2 -translate-y-1/2 z-20 w-11 h-11 rounded-full bg-slate-900/80 hover:bg-slate-800 border border-slate-700/80 text-slate-300 hover:text-white flex items-center justify-center text-2xl transition shadow-xl backdrop-blur select-none cursor-pointer" title="Previous Image (Left Arrow)">‹</button>
        <button type="button" id="image-modal-next-btn" onclick="navigateImagePreview(1)" class="hidden absolute right-4 top-1/2 -translate-y-1/2 z-20 w-11 h-11 rounded-full bg-slate-900/80 hover:bg-slate-800 border border-slate-700/80 text-slate-300 hover:text-white flex items-center justify-center text-2xl transition shadow-xl backdrop-blur select-none cursor-pointer" title="Next Image (Right Arrow)">›</button>
        <div id="image-modal-spinner" class="hidden absolute inset-0 flex items-center justify-center bg-slate-950/60 z-10 text-orange-400 text-sm">
          <div class="flex items-center gap-2 bg-slate-900 border border-slate-800 p-3 rounded-2xl shadow-xl">
            <span class="animate-spin text-base">⟳</span>
            <span>Loading media...</span>
          </div>
        </div>
        <div id="image-modal-error" class="hidden absolute inset-0 flex items-center justify-center bg-slate-950/80 z-10 text-red-400 text-xs">
          <div class="bg-slate-900 border border-red-500/30 p-4 rounded-2xl shadow-xl max-w-sm text-center">
            <div class="text-2xl mb-1">⚠️</div>
            <div id="image-modal-error-msg" class="text-slate-300">Unable to load preview</div>
          </div>
        </div>
        <img id="image-modal-img" class="max-w-none transition-transform duration-75 select-none rounded shadow-2xl" alt="Preview" draggable="false">
        <video id="image-modal-video" class="hidden max-w-full max-h-[82vh] rounded-xl shadow-2xl bg-black focus:outline-none" controls autoplay playsinline preload="metadata"></video>
        <div id="image-modal-audio-box" class="hidden flex flex-col items-center justify-center p-8 bg-slate-900/90 border border-slate-700/80 rounded-3xl shadow-2xl max-w-md w-full text-center">
          <div class="w-20 h-20 rounded-2xl bg-slate-800/80 border border-slate-700 flex items-center justify-center text-4xl mb-4 shadow-inner">🎵</div>
          <div id="image-modal-audio-title" class="text-sm font-semibold text-white font-mono truncate max-w-full mb-1">audio.mp3</div>
          <div id="image-modal-audio-meta" class="text-xs text-slate-400 font-mono mb-5">Audio Track</div>
          <audio id="image-modal-audio" class="w-full focus:outline-none rounded" controls autoplay preload="metadata"></audio>
        </div>
      </div>

      <!-- Bottom Status Bar -->
      <div class="px-4 py-2 bg-slate-950/90 border-t border-slate-800/80 flex items-center justify-between text-xs text-slate-400 font-mono shrink-0">
        <div class="flex items-center gap-4">
          <span id="image-modal-meta-dims">Dimensions: --</span>
          <span id="image-modal-meta-size">Size: --</span>
          <span id="image-modal-meta-type">Type: --</span>
          <span id="image-modal-meta-folder" class="hidden sm:inline">Folder: --</span>
        </div>
        <div id="image-modal-shortcuts-hint" class="text-[11px] text-slate-500 hidden md:block">
          Use ← / → to toggle media, mouse wheel to zoom, <kbd class="px-1 py-0.5 bg-slate-800 rounded text-slate-400">Esc</kbd> to exit
        </div>
      </div>
    </div>

    <!-- File Content In-Tab Preview Modal (< 2000 lines) -->
    <div id="file-content-modal" class="hidden fixed inset-0 z-50 bg-black/85 backdrop-blur-md flex flex-col justify-between font-sans select-none">
      <!-- Top Bar -->
      <div class="flex items-center justify-between px-4 py-3 bg-slate-950/80 border-b border-slate-800/80 shrink-0">
        <div class="flex items-center gap-3 min-w-0">
          <button type="button" id="file-modal-back-btn" onclick="navigateModalBack()" class="hidden px-2 py-1 bg-slate-900 hover:bg-slate-800 border border-slate-700 rounded-xl text-xs text-slate-300 hover:text-white transition flex items-center gap-1 font-mono shrink-0" title="Back to previous file/folder">
            <span>←</span> <span class="hidden sm:inline">Back</span>
          </button>
          <span id="file-modal-icon" class="text-lg">📄</span>
          <div class="min-w-0">
            <div class="flex items-center gap-2">
              <span id="file-modal-title" class="text-sm font-semibold text-white truncate font-mono">file.txt</span>
              <span id="file-modal-target-line-badge" class="hidden px-2 py-0.5 rounded-full text-[10px] font-mono bg-amber-500/20 text-amber-300 border border-amber-500/30">Line 1</span>
              <span id="file-modal-line-badge" class="px-2 py-0.5 rounded-full text-[10px] font-mono bg-sky-500/20 text-sky-300 border border-sky-500/30">0 lines</span>
              <span id="file-modal-size-badge" class="px-2 py-0.5 rounded-full text-[10px] font-mono bg-slate-800 text-slate-300">0 B</span>
            </div>
            <div id="file-modal-path" class="text-[11px] text-slate-400 font-mono truncate max-w-xl cursor-pointer hover:text-orange-300 transition" title="Click to copy path" onclick="copyModalFilePath()"></div>
          </div>
        </div>

        <!-- Controls Toolbar -->
        <div class="flex items-center gap-1.5 shrink-0">
          <!-- View Mode Toggle (Code vs HTML Preview) -->
          <div id="file-modal-view-mode" class="hidden items-center bg-slate-900 border border-slate-700/80 rounded-xl p-0.5 text-xs font-mono mr-1">
            <button type="button" id="file-modal-btn-code" onclick="setFileModalViewMode('code')" class="px-2.5 py-1 rounded-lg transition bg-orange-500/20 text-orange-300 font-medium flex items-center gap-1" title="View Source Code">
              <span>📄</span> <span class="hidden sm:inline">Code</span>
            </button>
            <button type="button" id="file-modal-btn-preview" onclick="setFileModalViewMode('preview')" class="px-2.5 py-1 rounded-lg transition text-slate-400 hover:text-white flex items-center gap-1" title="Render HTML Preview">
              <span>🌐</span> <span class="hidden sm:inline">Preview</span>
            </button>
          </div>

          <button type="button" id="file-modal-show-images-btn" onclick="togglePreviewShowImages()" class="hidden px-2.5 py-1.5 bg-sky-500/20 hover:bg-sky-500/30 border border-sky-500/40 rounded-xl text-xs text-sky-300 transition flex items-center gap-1 font-mono" title="Toggle inline embedded images across previews">
            <span>🖼️</span> <span id="file-modal-show-images-label" class="hidden sm:inline">Show Images</span>
          </button>

          <button type="button" id="file-modal-hide-headers-btn" onclick="toggleHideImageHeaders()" class="hidden px-2.5 py-1.5 bg-slate-900 hover:bg-slate-800 border border-slate-700 rounded-xl text-xs text-slate-400 hover:text-white transition flex items-center gap-1 font-mono" title="Hide or show image header bars">
            <span>🏷️</span> <span id="file-modal-hide-headers-label" class="hidden sm:inline">Hide Headers</span>
          </button>

          <button type="button" id="file-modal-open-tab-btn" onclick="openModalFileInBrowser()" class="hidden px-2.5 py-1.5 bg-slate-900 hover:bg-slate-800 border border-slate-700 rounded-xl text-xs text-slate-300 hover:text-white transition flex items-center gap-1" title="Open rendered HTML in new browser tab">
            <span>↗</span> <span class="hidden sm:inline">Open in Tab</span>
          </button>
          <button type="button" id="file-modal-cd-btn" onclick="openModalDirInTab()" class="hidden px-2.5 py-1.5 bg-sky-500/20 hover:bg-sky-500/30 border border-sky-500/30 rounded-xl text-xs text-sky-300 hover:text-sky-200 transition flex items-center gap-1" title="cd into this directory in a new terminal tab">
            <span>⇥</span> <span class="hidden sm:inline">cd in Tab</span>
          </button>
          <button type="button" id="file-modal-edit-btn" onclick="toggleFileModalEditor(true)" class="px-2.5 py-1.5 bg-orange-500/20 hover:bg-orange-500/30 border border-orange-500/30 rounded-xl text-xs text-orange-300 hover:text-orange-200 transition flex items-center gap-1 font-medium" title="Edit file directly in modal">
            <span>✏️</span> <span class="hidden sm:inline">Edit</span>
          </button>
          <button type="button" id="file-modal-find-btn" onclick="openFileFindBar()" class="px-2.5 py-1.5 bg-slate-900 hover:bg-slate-800 border border-slate-700 rounded-xl text-xs text-slate-300 hover:text-white transition flex items-center gap-1" title="Find in file (Ctrl+F)">
            <span>🔍</span> <span class="hidden sm:inline">Find</span>
          </button>
          <button type="button" id="file-modal-term-btn" onclick="toggleFloatingTerminal()" class="px-2.5 py-1.5 bg-slate-900 hover:bg-slate-800 border border-slate-700 rounded-xl text-xs text-slate-300 hover:text-white transition flex items-center gap-1 font-mono" title="Toggle floating interactive terminal (Alt+`)">
            <span>&gt;_</span> <span class="hidden sm:inline">Terminal</span>
          </button>
          <button type="button" id="file-modal-pip-btn" onclick="toggleModalPiP('file-content-modal')" class="px-2.5 py-1.5 bg-slate-900 hover:bg-slate-800 border border-slate-700 rounded-xl text-xs text-slate-300 hover:text-white transition flex items-center gap-1 font-mono" title="Toggle Floating PiP Window">
            <span>⧉</span> <span class="hidden sm:inline">PiP</span>
          </button>
          <button type="button" id="file-modal-follow-btn" onclick="toggleLogFollow()" class="hidden px-2.5 py-1.5 bg-slate-900 hover:bg-slate-800 border border-slate-700 rounded-xl text-xs text-slate-300 hover:text-white transition flex items-center gap-1 font-medium" title="Live tail follow (auto-scroll to new lines)">
            <span>⚡</span> <span id="file-modal-follow-label" class="hidden sm:inline">Follow</span>
          </button>
          <button type="button" id="file-modal-save-btn" onclick="saveModalFile()" class="hidden px-2.5 py-1.5 bg-emerald-500/20 hover:bg-emerald-500/30 border border-emerald-500/30 rounded-xl text-xs text-emerald-300 hover:text-emerald-200 transition flex items-center gap-1 font-medium" title="Save changes (Ctrl+S)">
            <span>💾</span> <span class="hidden sm:inline">Save</span>
          </button>
          <button type="button" id="file-modal-cancel-edit-btn" onclick="cancelFileModalEditor()" class="hidden px-2 py-1.5 bg-slate-900 hover:bg-slate-800 border border-slate-700 rounded-xl text-xs text-slate-300 hover:text-white transition flex items-center gap-1" title="Cancel editing">
            <span>✕</span> <span class="hidden sm:inline">Cancel</span>
          </button>
          <button type="button" id="file-modal-nano-btn" onclick="editModalFileInNewTab()" class="px-2.5 py-1.5 bg-slate-900 hover:bg-slate-800 border border-slate-700 rounded-xl text-xs text-slate-300 hover:text-white transition flex items-center gap-1" title="Edit file with nano in a new terminal tab">
            <span>📟</span> <span class="hidden sm:inline">nano</span>
          </button>
          <button type="button" id="file-modal-copy-btn" onclick="copyModalFileContent()" class="px-2.5 py-1.5 bg-slate-900 hover:bg-slate-800 border border-slate-700 rounded-xl text-xs text-slate-300 hover:text-white transition flex items-center gap-1" title="Copy file content to clipboard">
            <span>📋</span> <span id="file-modal-copy-label" class="hidden sm:inline">Copy Content</span>
          </button>
          <button type="button" id="file-modal-dl-btn" onclick="downloadModalFile()" class="px-2.5 py-1.5 bg-slate-900 hover:bg-slate-800 border border-slate-700 rounded-xl text-xs text-slate-300 hover:text-white transition flex items-center gap-1" title="Download file">
            <span>↓</span> <span class="hidden sm:inline">Download</span>
          </button>
          <button type="button" onclick="closeFileContentModal()" class="ml-2 p-1.5 px-2 bg-slate-800 hover:bg-red-500/20 hover:text-red-400 rounded-xl text-slate-400 hover:border-red-500/30 border border-slate-700 text-sm transition" title="Close (Escape)">✕</button>
        </div>
      </div>

      <!-- Main Code Viewport -->
      <div id="file-modal-viewport" class="flex-1 relative overflow-auto p-4 bg-slate-950 font-mono text-xs sm:text-sm select-text text-slate-200">
        <!-- Floating Find in File Bar (Ctrl+F) -->
        <div id="file-modal-find-bar" class="hidden absolute top-4 right-6 z-30 bg-slate-900/95 border border-slate-700/80 rounded-xl px-2.5 py-1.5 shadow-2xl flex items-center gap-1.5 text-xs font-mono backdrop-blur-md">
          <span class="text-slate-400 text-xs">🔍</span>
          <input type="text" id="file-modal-find-input" placeholder="Find in file..." oninput="onFileFindInput()" onkeydown="onFileFindKeydown(event)" class="bg-slate-950 border border-slate-800 focus:border-amber-500 text-slate-200 placeholder-slate-500 rounded px-2 py-0.5 w-32 sm:w-44 outline-none text-xs">
          <span id="file-modal-find-count" class="text-[11px] text-slate-400 shrink-0 min-w-[3rem] text-center">0/0</span>
          <button type="button" onclick="navigateFileFind(-1)" class="p-1 hover:bg-slate-800 rounded text-slate-300 hover:text-white" title="Previous (Shift+Enter)">▲</button>
          <button type="button" onclick="navigateFileFind(1)" class="p-1 hover:bg-slate-800 rounded text-slate-300 hover:text-white" title="Next (Enter)">▼</button>
          <button type="button" onclick="closeFileFindBar()" class="p-1 hover:bg-slate-800 rounded text-slate-400 hover:text-red-400" title="Close (Escape)">✕</button>
        </div>
        <div id="file-modal-spinner" class="hidden absolute inset-0 flex items-center justify-center bg-slate-950/70 z-10 text-orange-400 text-sm select-none">
          <div class="flex items-center gap-2 bg-slate-900 border border-slate-800 p-3.5 rounded-2xl shadow-xl">
            <span class="animate-spin text-base">⟳</span>
            <span>Loading content...</span>
          </div>
        </div>
        <div id="file-modal-error" class="hidden absolute inset-0 flex items-center justify-center bg-slate-950/80 z-10 text-red-400 text-xs select-none">
          <div class="bg-slate-900 border border-red-500/30 p-4 rounded-2xl shadow-xl max-w-sm text-center">
            <div class="text-2xl mb-1">⚠️</div>
            <div id="file-modal-error-msg" class="text-slate-300">Unable to load file content</div>
          </div>
        </div>

        <!-- Window Banner for large files or targeted lines -->
        <div id="file-modal-window-banner" class="hidden mb-3 px-3 py-1.5 bg-amber-500/10 border border-amber-500/20 rounded-lg text-xs text-amber-300 font-mono flex items-center justify-between select-none shrink-0">
          <span id="file-modal-window-info">Viewing lines 1–1,000 of 10,000</span>
          <div class="flex items-center gap-2">
            <button type="button" id="file-modal-btn-load-before" onclick="loadEarlierFileLines()" class="hidden px-2 py-0.5 bg-amber-500/20 hover:bg-amber-500/30 rounded border border-amber-500/40 text-[11px] text-amber-200 transition">⬆ Load Earlier Lines</button>
            <button type="button" id="file-modal-btn-load-after" onclick="loadMoreFileLines()" class="hidden px-2 py-0.5 bg-amber-500/20 hover:bg-amber-500/30 rounded border border-amber-500/40 text-[11px] text-amber-200 transition">⬇ Load More Lines</button>
            <button type="button" id="file-modal-btn-load-all" onclick="loadFullFileContent()" class="px-2 py-0.5 bg-slate-800 hover:bg-slate-700 rounded text-slate-300 text-[11px] transition">Load Full File</button>
          </div>
        </div>

        <!-- Referenced Files & Media Strip (visible across code/text previews when references exist) -->
        <div id="file-modal-refs-strip" class="hidden mb-3 bg-slate-900/70 border border-slate-800/90 rounded-xl overflow-hidden select-none">
          <div id="file-modal-refs-header" onclick="toggleFileRefsStripExpanded()" class="px-3 py-1.5 flex items-center justify-between gap-2 bg-slate-900/90 hover:bg-slate-800/70 border-b border-slate-800/80 text-xs font-mono cursor-pointer transition">
            <div class="flex items-center gap-2 text-slate-300">
              <span>📎</span>
              <span class="font-semibold">Referenced Files &amp; Media</span>
              <span id="file-modal-refs-count" class="px-1.5 py-0.5 rounded-full text-[10px] bg-sky-500/20 text-sky-300 border border-sky-500/30">0</span>
            </div>
            <button type="button" id="file-modal-refs-toggle-btn" onclick="event.stopPropagation(); toggleFileRefsStripExpanded();" class="text-[11px] text-slate-400 hover:text-white transition cursor-pointer">▸ Expand</button>
          </div>
          <div id="file-modal-refs-body" class="hidden p-2.5 flex flex-col gap-2"></div>
        </div>

        <!-- Code Container with line numbers and text -->
        <div id="file-modal-code-wrap" class="min-w-full inline-flex font-mono text-xs sm:text-sm leading-6">
          <div id="file-modal-line-numbers" class="select-none text-right pr-4 text-slate-500 font-mono shrink-0 border-r border-slate-800/80 whitespace-pre leading-6 min-w-[3.5rem] sticky left-0 bg-slate-950 z-10"></div>
          <div id="file-modal-editor-container" class="relative flex-1 min-w-0">
            <div id="file-modal-target-line-highlight" class="hidden pointer-events-none absolute left-0 right-0 bg-amber-500/15 border-y border-amber-500/40 z-0 h-6"></div>
            <pre id="file-modal-code-text" class="m-0 pl-4 whitespace-pre font-mono text-slate-200 select-text outline-none leading-6"></pre>
            <textarea id="file-modal-code-editor" oninput="onModalEditorInput()" onkeydown="handleEditorKeydown.call(this, event)" onblur="scheduleCloseEditorSuggest()" onclick="onModalEditorCursorMove()" class="hidden absolute inset-0 w-full h-full pl-4 m-0 whitespace-pre font-mono leading-6" spellcheck="false" autocomplete="off" autocapitalize="off"></textarea>
            <div id="editor-suggest-popup" class="hidden absolute z-30 bg-slate-900/95 border border-slate-700/90 rounded-xl shadow-2xl shadow-black/70 backdrop-blur-md font-mono text-xs overflow-hidden min-w-[210px] max-w-[340px] select-none">
              <div id="editor-suggest-list" class="max-h-48 overflow-y-auto py-1"></div>
              <div class="px-2.5 py-1 border-t border-slate-800/90 bg-slate-950/80 text-[10px] text-slate-500 flex items-center justify-between gap-2">
                <span>Tab / ↵ accept</span>
                <span>Ctrl+Space · Esc</span>
              </div>
            </div>
          </div>
        </div>

        <!-- HTML Render Preview Container -->
        <div id="file-modal-preview-wrap" class="hidden absolute inset-0 bg-slate-950 z-0 flex flex-col p-2 sm:p-4">
          <iframe id="file-modal-preview-frame" class="w-full h-full border-0 bg-white rounded-lg shadow-inner" sandbox="allow-scripts allow-forms allow-modals"></iframe>
        </div>

        <!-- Markdown Render Preview Container -->
        <div id="file-modal-markdown-wrap" class="hidden min-w-full z-0 p-2 sm:p-4 select-text">
          <div id="file-modal-markdown-body" class="markdown-body"></div>
        </div>

        <!-- Directory Browser Container -->
        <div id="file-modal-dir-wrap" class="hidden absolute inset-0 z-0 flex flex-col bg-slate-950 overflow-hidden">
          <!-- Top Toolbar: Breadcrumb + Search + Controls -->
          <div class="px-3 py-2 border-b border-slate-800/80 bg-slate-900/70 text-xs font-mono shrink-0 flex flex-wrap items-center justify-between gap-2 select-none">
            <!-- Breadcrumb + Bookmark Button -->
            <div class="flex items-center gap-1.5 text-slate-400 shrink-0 flex-wrap overflow-x-auto max-w-full sm:max-w-[42%]">
              <button type="button" id="file-modal-dir-bookmark-btn" onclick="toggleCurrentDirBookmark()" class="text-slate-500 hover:text-amber-400 text-sm px-1 transition cursor-pointer" title="Bookmark current folder">☆</button>
              <div id="file-modal-breadcrumb" class="flex items-center gap-1 shrink-0 flex-wrap"></div>
            </div>

            <!-- Controls Toolbar (New, Bookmarks, Search, Depth, Dotfiles, Sort, View) -->
            <div class="flex items-center gap-1.5 shrink-0 ml-auto flex-wrap">
              <!-- New Item Menu -->
              <div class="relative">
                <button type="button" id="file-modal-dir-new-btn" onclick="toggleDirNewMenu()" class="px-2 py-1 rounded-lg text-xs font-mono border transition flex items-center gap-1 bg-emerald-500/20 text-emerald-300 border-emerald-500/40 hover:bg-emerald-500/30 cursor-pointer shadow-sm" title="Create New File or Folder">
                  <span>+</span> <span>New</span> <span>▾</span>
                </button>
                <div id="file-modal-dir-new-menu" class="hidden absolute left-0 top-full mt-1.5 w-36 bg-slate-900 border border-slate-700/80 rounded-xl shadow-2xl p-1 z-40 font-mono text-xs flex flex-col gap-0.5">
                  <button type="button" onclick="promptCreateDirItem('file')" class="px-2.5 py-1.5 rounded-lg text-left text-slate-300 hover:text-white hover:bg-slate-800 flex items-center gap-1.5 cursor-pointer">
                    <span>📄</span> <span>New File</span>
                  </button>
                  <button type="button" onclick="promptCreateDirItem('folder')" class="px-2.5 py-1.5 rounded-lg text-left text-slate-300 hover:text-white hover:bg-slate-800 flex items-center gap-1.5 cursor-pointer">
                    <span>📁</span> <span>New Folder</span>
                  </button>
                </div>
              </div>

              <!-- Quick Access & Bookmarks Menu -->
              <div class="relative">
                <button type="button" id="file-modal-dir-bookmarks-btn" onclick="toggleDirBookmarksMenu()" class="px-2 py-1 rounded-lg text-xs font-mono border transition flex items-center gap-1 bg-slate-950/80 text-slate-400 border-slate-800 hover:text-slate-200 cursor-pointer" title="Pinned Bookmarks & Shortcuts">
                  <span>📌</span> <span class="hidden sm:inline">Bookmarks</span> <span>▾</span>
                </button>
                <div id="file-modal-dir-bookmarks-menu" class="hidden absolute right-0 top-full mt-1.5 w-60 bg-slate-900 border border-slate-700/80 rounded-xl shadow-2xl p-1.5 z-40 font-mono text-xs flex flex-col gap-1 max-h-72 overflow-y-auto">
                  <div class="text-[10px] text-slate-500 font-semibold uppercase px-2 py-0.5">Quick Shortcuts</div>
                  <div id="file-modal-dir-shortcuts-list" class="flex flex-col gap-0.5"></div>
                  <div class="border-t border-slate-800 my-1"></div>
                  <div class="text-[10px] text-slate-500 font-semibold uppercase px-2 py-0.5">Pinned Bookmarks</div>
                  <div id="file-modal-dir-bookmarks-list" class="flex flex-col gap-0.5"></div>
                </div>
              </div>

              <!-- Search Filter Input -->
              <div class="relative flex items-center">
                <span class="absolute left-2 text-slate-500 text-xs pointer-events-none">🔍</span>
                <input type="text" id="file-modal-dir-search" placeholder="Filter (/)" oninput="onDirSearchInput()" onkeydown="onDirSearchKeydown(event)" class="bg-slate-950/80 border border-slate-800 hover:border-slate-700 focus:border-orange-500 text-slate-200 placeholder-slate-500 text-xs rounded-lg pl-6 pr-5 py-1 w-24 sm:w-32 focus:w-44 transition-all outline-none font-mono">
                <button type="button" id="file-modal-dir-search-clear" onclick="clearDirSearch()" class="hidden absolute right-1.5 text-slate-500 hover:text-slate-300 text-xs cursor-pointer">✕</button>
              </div>

              <!-- Depth Toggle (Depth 1 vs Depth 3) -->
              <button type="button" id="file-modal-dir-depth-btn" onclick="toggleDirSearchDepth()" class="px-2 py-1 rounded-lg text-xs font-mono border transition flex items-center gap-1 bg-slate-950/80 text-slate-400 border-slate-800 hover:text-slate-200 cursor-pointer" title="Search Scope: Depth 1 (current folder) vs Depth 3 (recursive up to 3 levels)">
                <span id="file-modal-dir-depth-icon">🌿</span> <span id="file-modal-dir-depth-label">D:1</span>
              </button>

              <!-- Dotfiles Toggle -->
              <button type="button" id="file-modal-dir-dotfiles-btn" onclick="toggleDirDotfiles()" class="px-2 py-1 rounded-lg text-xs font-mono border transition flex items-center gap-1 bg-slate-950/80 text-slate-400 border-slate-800 hover:text-slate-200 cursor-pointer" title="Toggle Hidden Files / Dotfiles (e.g. .git, .env)">
                <span id="file-modal-dir-dotfiles-icon">👁️</span> <span id="file-modal-dir-dotfiles-label">Hidden</span>
              </button>

              <!-- Sort Dropdown -->
              <select id="file-modal-dir-sort-select" onchange="onDirSortChange(this.value)" class="bg-slate-950/80 border border-slate-800 hover:border-slate-700 text-slate-300 text-xs rounded-lg px-2 py-1 font-mono outline-none cursor-pointer">
                <option value="name-asc">Name (A-Z)</option>
                <option value="name-desc">Name (Z-A)</option>
                <option value="size-desc">Size (Large)</option>
                <option value="size-asc">Size (Small)</option>
                <option value="date-desc">Date (New)</option>
                <option value="type">Type (Ext)</option>
              </select>

              <!-- View Mode Toggle (Grid vs List) -->
              <button type="button" id="file-modal-dir-view-btn" onclick="toggleDirViewMode()" class="px-2 py-1 rounded-lg text-xs font-mono border transition flex items-center gap-1 bg-slate-950/80 text-slate-400 border-slate-800 hover:text-slate-200 cursor-pointer" title="Toggle Grid / List View">
                <span id="file-modal-dir-view-icon">☰</span>
              </button>
            </div>
          </div>

          <!-- File list -->
          <div id="file-modal-dir-list" class="flex-1 overflow-auto p-3 grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-1 content-start"></div>

          <!-- Drag-and-drop Upload Overlay -->
          <div id="file-modal-dir-drop-overlay" class="hidden absolute inset-0 z-30 bg-slate-950/90 border-2 border-dashed border-sky-500 rounded-xl flex flex-col items-center justify-center gap-2 select-none pointer-events-none">
            <span class="text-3xl animate-bounce">📥</span>
            <div class="text-sm font-semibold text-white">Drop files to upload here</div>
            <div id="file-modal-dir-drop-target" class="text-xs text-sky-300 font-mono"></div>
          </div>

          <!-- Empty state -->
          <div id="file-modal-dir-empty" class="hidden absolute inset-0 flex items-center justify-center text-slate-500 text-sm select-none pointer-events-none">
            <div class="text-center">
              <div class="text-3xl mb-2">📂</div>
              <div id="file-modal-dir-empty-msg">Empty directory</div>
            </div>
          </div>
        </div>

        <!-- SQLite Database Explorer Container -->
        <div id="file-modal-db-wrap" class="hidden absolute inset-0 z-0 flex flex-col bg-slate-950 overflow-hidden">
          <!-- Top bar: Table selector & Query Input -->
          <div class="p-3 border-b border-slate-800/80 bg-slate-900/70 flex flex-col gap-2 shrink-0">
            <!-- Table Pills -->
            <div class="flex items-center gap-2 overflow-x-auto pb-1 text-xs font-mono" id="file-modal-db-tables-bar">
              <span class="text-slate-500 font-medium shrink-0 flex items-center gap-1"><span>🗄️</span> <span>Tables:</span></span>
              <div id="file-modal-db-tables-list" class="flex items-center gap-1.5 flex-nowrap"></div>
            </div>
            <!-- Query runner bar -->
            <div class="flex items-center gap-2">
              <div class="relative flex-1">
                <input type="text" id="file-modal-db-query-input" placeholder="SELECT * FROM table LIMIT 50;" onkeydown="if(event.key==='Enter') runCurrentDbQuery();" class="w-full bg-slate-950 border border-slate-700/80 rounded-xl px-3 py-1.5 text-xs font-mono text-slate-200 placeholder-slate-500 focus:outline-none focus:border-sky-500/60" spellcheck="false" autocomplete="off" />
              </div>
              <button type="button" onclick="runCurrentDbQuery()" id="file-modal-db-run-btn" class="px-3 py-1.5 bg-sky-500/20 hover:bg-sky-500/30 border border-sky-500/30 text-sky-300 hover:text-sky-200 rounded-xl text-xs font-mono font-medium flex items-center gap-1.5 transition shrink-0">
                <span>▶</span> <span>Run</span>
              </button>
            </div>
          </div>
          <!-- Query Status / Stats Bar & Controls -->
          <div id="file-modal-db-status" class="px-4 py-1.5 bg-slate-900/60 border-b border-slate-800/80 text-[11px] font-mono text-slate-400 flex items-center justify-between shrink-0 gap-2 flex-wrap">
            <div class="flex items-center gap-2 min-w-0">
              <span id="file-modal-db-status-text" class="truncate">Select a table or enter a SQL query</span>
              <span id="file-modal-db-status-stats" class="text-slate-500 shrink-0"></span>
            </div>
            <div class="flex items-center gap-1.5 shrink-0">
              <!-- Quick Limits -->
              <div class="flex items-center bg-slate-950 border border-slate-800 rounded-lg p-0.5 text-[10px]">
                <button type="button" onclick="setDbQueryLimit(50)" class="px-2 py-0.5 rounded text-slate-400 hover:text-white transition" title="Set LIMIT 50">50</button>
                <button type="button" onclick="setDbQueryLimit(100)" class="px-2 py-0.5 rounded text-slate-400 hover:text-white transition" title="Set LIMIT 100">100</button>
                <button type="button" onclick="setDbQueryLimit(500)" class="px-2 py-0.5 rounded text-slate-400 hover:text-white transition" title="Set LIMIT 500">500</button>
              </div>
              <!-- Text Wrap Toggle -->
              <button type="button" id="file-modal-db-wrap-btn" onclick="toggleDbTableWrap()" class="px-2 py-1 bg-slate-800 hover:bg-slate-700 border border-slate-700/80 rounded-lg text-slate-300 hover:text-white transition flex items-center gap-1" title="Toggle text wrapping">
                <span>↔</span> <span id="file-modal-db-wrap-label">Wrap</span>
              </button>
              <!-- Export CSV -->
              <button type="button" id="file-modal-db-export-csv-btn" onclick="exportDbResultsCsv()" class="px-2 py-1 bg-sky-500/20 hover:bg-sky-500/30 border border-sky-500/30 rounded-lg text-sky-300 hover:text-sky-200 transition flex items-center gap-1 font-medium" title="Export current results as CSV">
                <span>⤓</span> <span>CSV</span>
              </button>
              <!-- Export JSON -->
              <button type="button" id="file-modal-db-export-json-btn" onclick="exportDbResultsJson()" class="px-2 py-1 bg-slate-800 hover:bg-slate-700 border border-slate-700/80 rounded-lg text-slate-300 hover:text-white transition flex items-center gap-1" title="Export current results as JSON">
                <span>⤓</span> <span>JSON</span>
              </button>
            </div>
          </div>
          <!-- Results Table or Empty/Error State -->
          <div id="file-modal-db-table-container" class="flex-1 overflow-auto p-4">
            <div id="file-modal-db-results-wrap" class="overflow-x-auto border border-slate-800 rounded-xl bg-slate-900/50">
              <table id="file-modal-db-table" class="w-max min-w-full text-left border-collapse text-xs font-mono">
                <thead id="file-modal-db-thead" class="bg-slate-900/90 border-b border-slate-800 text-slate-300 sticky top-0"></thead>
                <tbody id="file-modal-db-tbody" class="divide-y divide-slate-800/60 text-slate-300"></tbody>
              </table>
            </div>
            <!-- Empty state -->
            <div id="file-modal-db-empty" class="hidden py-16 flex flex-col items-center justify-center text-slate-500 text-xs">
              <span class="text-3xl mb-2">📭</span>
              <span id="file-modal-db-empty-msg">No results to display</span>
            </div>
          </div>
        </div>

        <!-- PDF Viewer Container -->
        <div id="file-modal-pdf-wrap" class="hidden absolute inset-0 z-0 flex flex-col bg-slate-950">
          <!-- Loading overlay -->
          <div id="file-modal-pdf-loading" class="absolute inset-0 z-10 flex flex-col items-center justify-center bg-slate-950 select-none p-6 text-center">
            <div class="text-3xl mb-4">📕</div>
            <div class="text-sm text-slate-300 font-mono mb-4">Loading PDF<span id="file-modal-pdf-loading-name" class="text-orange-400 font-semibold"></span>…</div>
            <!-- Progress bar track -->
            <div id="file-modal-pdf-bar-track" class="w-64 max-w-full h-2 bg-slate-800 rounded-full overflow-hidden relative shadow-inner">
              <div id="file-modal-pdf-progress" class="h-full bg-orange-500 rounded-full transition-all duration-150 ease-out" style="width:0%"></div>
            </div>
            <div id="file-modal-pdf-loading-hint" class="text-xs text-slate-400 font-mono mt-3">Connecting to server…</div>
            <!-- Fallback & Error Actions (hidden by default) -->
            <div id="file-modal-pdf-actions" class="hidden flex flex-wrap items-center justify-center gap-2 mt-5">
              <button type="button" id="file-modal-pdf-retry-btn" class="px-3 py-1.5 bg-orange-600 hover:bg-orange-500 text-white text-xs font-mono rounded-lg transition">Retry</button>
              <button type="button" onclick="openModalFileInBrowser()" class="px-3 py-1.5 bg-slate-800 hover:bg-slate-700 text-slate-200 text-xs font-mono rounded-lg transition">Open in Tab</button>
              <button type="button" onclick="downloadModalFile()" class="px-3 py-1.5 bg-slate-800 hover:bg-slate-700 text-slate-200 text-xs font-mono rounded-lg transition">Download</button>
            </div>
          </div>
          <iframe id="file-modal-pdf-frame" class="w-full flex-1 border-0 opacity-0 transition-opacity duration-300" title="PDF Viewer" allow="fullscreen"></iframe>
        </div>

        <!-- Binary / Executable / Large File Placeholder Card -->
        <div id="file-modal-binary-wrap" class="hidden absolute inset-0 z-0 flex flex-col items-center justify-center bg-slate-950 p-6 select-none text-center">
          <div class="bg-slate-900 border border-slate-800 rounded-3xl p-8 max-w-md w-full shadow-2xl flex flex-col items-center">
            <span id="file-modal-binary-icon" class="text-5xl mb-3">⚙️</span>
            <div id="file-modal-binary-title" class="text-base font-semibold text-white font-mono truncate max-w-xs mb-1">file.exe</div>
            <div id="file-modal-binary-badge" class="px-2.5 py-0.5 rounded-full text-[11px] font-mono bg-amber-500/20 text-amber-300 border border-amber-500/30 mb-4">BINARY EXECUTABLE</div>
            <p id="file-modal-binary-msg" class="text-xs text-slate-400 font-sans leading-relaxed mb-6">
              This file contains compiled binary or executable data and cannot be displayed as plain text. Inspecting binary contents can cause out-of-memory errors.
            </p>
            <div class="flex items-center gap-3 w-full justify-center">
              <button type="button" onclick="downloadModalFile()" class="px-4 py-2 bg-orange-600 hover:bg-orange-500 text-white rounded-xl text-xs font-mono font-medium transition flex items-center gap-1.5 shadow-lg shadow-orange-600/30">
                <span>↓</span> <span>Download File</span>
              </button>
              <button type="button" onclick="closeFileContentModal()" class="px-4 py-2 bg-slate-800 hover:bg-slate-700 text-slate-300 hover:text-white rounded-xl text-xs font-mono transition">
                <span>✕</span> <span>Close</span>
              </button>
            </div>
          </div>
        </div>
      </div>

      <!-- Bottom Status Bar -->
      <div class="px-4 py-2 bg-slate-950/90 border-t border-slate-800/80 flex items-center justify-between text-xs text-slate-400 font-mono shrink-0 select-none">
        <div class="flex items-center gap-4">
          <span id="file-modal-meta-lines">Lines: --</span>
          <span id="file-modal-meta-size">Size: --</span>
          <span id="file-modal-meta-encoding">Encoding: UTF-8</span>
        </div>
        <div class="text-[11px] text-slate-500 hidden md:block">
          Press <kbd class="px-1.5 py-0.5 bg-slate-800 border border-slate-700 rounded text-slate-300">Esc</kbd> to close
        </div>
      </div>

      <!-- Floating Interactive Terminal (accessible while viewing/editing) -->
      <div id="floating-terminal-panel" class="hidden fixed z-40 flex flex-col rounded-2xl border border-slate-700/90 bg-slate-950/95 shadow-2xl shadow-black/70 backdrop-blur-md overflow-hidden font-mono select-none" style="width: 520px; height: 300px; right: 20px; bottom: 48px;">
        <div id="floating-term-header" class="flex items-center justify-between gap-2 px-3 py-1.5 bg-slate-900/95 border-b border-slate-800 shrink-0">
          <div class="flex items-center gap-2 min-w-0 pointer-events-none">
            <span id="floating-term-dot" class="w-2 h-2 rounded-full bg-slate-500 shrink-0"></span>
            <span class="text-xs font-semibold text-slate-200 truncate">&gt;_ Terminal</span>
            <span id="floating-term-status" class="text-[10px] text-slate-400 truncate">idle</span>
          </div>
          <div class="flex items-center gap-1 shrink-0">
            <button type="button" id="floating-term-cd-btn" onclick="cdFloatingTerminalToFileDir()" class="px-1.5 py-0.5 rounded-lg bg-slate-800/80 hover:bg-slate-700 text-[11px] text-sky-300 hover:text-sky-200 transition cursor-pointer" title="cd to current file's directory">📂 cd</button>
            <button type="button" id="floating-term-min-btn" onclick="toggleFloatingTerminalMinimize()" class="px-1.5 py-0.5 rounded-lg bg-slate-800/80 hover:bg-slate-700 text-xs text-slate-300 hover:text-white transition cursor-pointer" title="Minimize / Expand">−</button>
            <button type="button" id="floating-term-restart-btn" onclick="restartFloatingTerminal()" class="px-1.5 py-0.5 rounded-lg bg-slate-800/80 hover:bg-slate-700 text-xs text-slate-300 hover:text-white transition cursor-pointer" title="Restart shell session">↻</button>
            <button type="button" onclick="closeFloatingTerminal()" class="px-1.5 py-0.5 rounded-lg bg-slate-800/80 hover:bg-red-500/20 text-xs text-slate-400 hover:text-red-300 transition cursor-pointer" title="Hide terminal">✕</button>
          </div>
        </div>
        <div id="floating-term-body" class="flex-1 min-h-0 relative bg-[#020617] p-1">
          <div id="floating-term-mount" class="w-full h-full"></div>
        </div>
        <div id="floating-term-resize-e" class="floating-term-resize-handle" data-resize="e" title="Resize width"></div>
        <div id="floating-term-resize-s" class="floating-term-resize-handle" data-resize="s" title="Resize height"></div>
        <div id="floating-term-resize-se" class="floating-term-resize-handle" data-resize="se" title="Drag to resize"></div>
      </div>

      <!-- Generic Action Prompt Dialog (New File/Folder, Rename, Delete Confirmation) -->
      <div id="file-modal-prompt-dialog" class="hidden fixed inset-0 z-50 bg-black/75 backdrop-blur-sm flex items-center justify-center p-4">
        <div class="bg-slate-900 border border-slate-700/80 rounded-2xl shadow-2xl p-5 w-full max-w-sm text-xs font-sans text-slate-200 flex flex-col gap-3">
          <div class="flex items-center justify-between">
            <div id="file-modal-prompt-title" class="font-semibold text-sm text-white">Create New File</div>
            <button type="button" onclick="closeFileModalPrompt()" class="text-slate-400 hover:text-white cursor-pointer">✕</button>
          </div>
          <div id="file-modal-prompt-desc" class="text-slate-400 leading-relaxed">Enter name:</div>
          <input type="text" id="file-modal-prompt-input" class="bg-slate-950 border border-slate-700 rounded-xl px-3 py-2 text-xs font-mono text-slate-200 focus:outline-none focus:border-sky-500" spellcheck="false" autocomplete="off">
          <div class="flex items-center justify-end gap-2 pt-1">
            <button type="button" onclick="closeFileModalPrompt()" class="px-3 py-1.5 rounded-xl border border-slate-700 bg-slate-800 hover:bg-slate-700 text-slate-300 transition cursor-pointer">Cancel</button>
            <button type="button" id="file-modal-prompt-confirm-btn" class="px-3 py-1.5 rounded-xl bg-sky-500 hover:bg-sky-600 text-white font-medium transition cursor-pointer">Confirm</button>
          </div>
        </div>
      </div>
    </div>

    <!-- Custom Right-Click Context Menu -->
    <div id="term-context-menu" class="hidden fixed z-50 bg-slate-900/95 backdrop-blur-sm border border-slate-800 rounded-xl shadow-2xl shadow-black/60 py-1 min-w-[170px] text-xs select-none">
      <button onclick="copySelectionToClipboard(true); hideContextMenu();" class="w-full text-left px-3 py-1.5 text-slate-300 hover:bg-slate-800 hover:text-white flex items-center justify-between">
        <span class="flex items-center gap-2">
          <svg viewBox="0 0 24 24" width="13" height="13" fill="none" stroke="currentColor" stroke-width="2"><rect x="9" y="9" width="13" height="13" rx="2" ry="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg>
          <span>Copy</span>
        </span>
        <span class="text-[10px] text-slate-500 font-mono">Ctrl+C</span>
      </button>
      <button onclick="pasteFromClipboard(true, true); hideContextMenu();" class="w-full text-left px-3 py-1.5 text-slate-300 hover:bg-slate-800 hover:text-white flex items-center justify-between">
        <span class="flex items-center gap-2">
          <svg viewBox="0 0 24 24" width="13" height="13" fill="none" stroke="currentColor" stroke-width="2"><rect x="8" y="2" width="8" height="4" rx="1" ry="1"/><path d="M16 4h2a2 2 0 0 1 2 2v14a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2h2"/></svg>
          <span>Paste</span>
        </span>
        <span class="text-[10px] text-slate-500 font-mono">Ctrl+V</span>
      </button>
      <button onclick="selectAllTerm(); hideContextMenu();" class="w-full text-left px-3 py-1.5 text-slate-300 hover:bg-slate-800 hover:text-white flex items-center justify-between">
        <span class="flex items-center gap-2">
          <svg viewBox="0 0 24 24" width="13" height="13" fill="none" stroke="currentColor" stroke-width="2"><rect x="3" y="3" width="18" height="18" rx="2"/><path d="M9 3v18M15 3v18M3 9h18M3 15h18"/></svg>
          <span>Select All</span>
        </span>
        <span class="text-[10px] text-slate-500 font-mono">Ctrl+Shift+A</span>
      </button>
      <button onclick="sendCtrlW(); hideContextMenu();" class="w-full text-left px-3 py-1.5 text-slate-300 hover:bg-slate-800 hover:text-white flex items-center justify-between">
        <span class="flex items-center gap-2">
          <svg viewBox="0 0 24 24" width="13" height="13" fill="none" stroke="currentColor" stroke-width="2"><circle cx="11" cy="11" r="8"/><line x1="21" y1="21" x2="16.65" y2="16.65"/></svg>
          <span>Search (Where Is)</span>
        </span>
        <span class="text-[10px] text-slate-500 font-mono">Alt+W / ^W</span>
      </button>
      <button id="ctx-new-tab" onclick="createNewTab(); hideContextMenu();" class="w-full text-left px-3 py-1.5 text-slate-300 hover:bg-slate-800 hover:text-white flex items-center justify-between">
        <span class="flex items-center gap-2">
          <svg viewBox="0 0 24 24" width="13" height="13" fill="none" stroke="currentColor" stroke-width="2"><line x1="12" y1="5" x2="12" y2="19"/><line x1="5" y1="12" x2="19" y2="12"/></svg>
          <span>New Tab</span>
        </span>
        <span class="text-[10px] text-slate-500 font-mono">Alt+T</span>
      </button>
      <button id="ctx-close-tab" onclick="closeCurrentTab(); hideContextMenu();" class="w-full text-left px-3 py-1.5 text-slate-300 hover:bg-slate-800 hover:text-white flex items-center justify-between">
        <span class="flex items-center gap-2">
          <svg viewBox="0 0 24 24" width="13" height="13" fill="none" stroke="currentColor" stroke-width="2"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg>
          <span>Close Tab</span>
        </span>
        <span class="text-[10px] text-slate-500 font-mono">Alt+W</span>
      </button>
      <button onclick="promptRenameTab(activeTabId); hideContextMenu();" class="w-full text-left px-3 py-1.5 text-slate-300 hover:bg-slate-800 hover:text-white flex items-center justify-between">
        <span class="flex items-center gap-2">
          <svg viewBox="0 0 24 24" width="13" height="13" fill="none" stroke="currentColor" stroke-width="2"><path d="M4 20h16M4 4h16M9 4v16M15 4v16"/></svg>
          <span>Rename Active Tab...</span>
        </span>
      </button>
      <button onclick="promptUpdateTitle(); hideContextMenu();" class="w-full text-left px-3 py-1.5 text-slate-300 hover:bg-slate-800 hover:text-white flex items-center justify-between">
        <span class="flex items-center gap-2">
          <svg viewBox="0 0 24 24" width="13" height="13" fill="none" stroke="currentColor" stroke-width="2"><path d="M12 20h9"/><path d="M16.5 3.5a2.121 2.121 0 0 1 3 3L7 19l-4 1 1-4L16.5 3.5z"/></svg>
          <span>Rename Session Title...</span>
        </span>
      </button>
      <div class="h-px bg-slate-800 my-1"></div>
      <button onclick="triggerFileInput(); hideContextMenu();" class="w-full text-left px-3 py-1.5 text-slate-300 hover:bg-slate-800 hover:text-white flex items-center justify-between">
        <span class="flex items-center gap-2">
          <svg viewBox="0 0 24 24" width="13" height="13" fill="none" stroke="currentColor" stroke-width="2"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="17 8 12 3 7 8"/><line x1="12" y1="3" x2="12" y2="15"/></svg>
          <span>Upload File...</span>
        </span>
      </button>
      <button onclick="openDownloadModal(); hideContextMenu();" class="w-full text-left px-3 py-1.5 text-slate-300 hover:bg-slate-800 hover:text-white flex items-center justify-between">
        <span class="flex items-center gap-2">
          <svg viewBox="0 0 24 24" width="13" height="13" fill="none" stroke="currentColor" stroke-width="2"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg>
          <span>Download File...</span>
        </span>
      </button>
      <div class="h-px bg-slate-800 my-1"></div>
      <button onclick="clearTerm(); hideContextMenu();" class="w-full text-left px-3 py-1.5 text-slate-300 hover:bg-slate-800 hover:text-white flex items-center justify-between">
        <span class="flex items-center gap-2">
          <svg viewBox="0 0 24 24" width="13" height="13" fill="none" stroke="currentColor" stroke-width="2"><polyline points="3 6 5 6 21 6"/><path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6m3 0V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"/></svg>
          <span>Clear</span>
        </span>
        <span class="text-[10px] text-slate-500 font-mono">Ctrl+L</span>
      </button>
    </div>
  </div>

  <script>
    function escapeHtml(str) {
      if (str === null || str === undefined) return '';
      return String(str)
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#039;');
    }

    let sessionToken = '';
    let latencyPingSent = 0, clientServerLatency = -1, serverTerminalLatency = -1, latencyInterval = null;
    let tabs = {}; // tabId -> tabObj
    let activeTabId = null;
    let secondaryTabId = null; // for dual split view
    let dualTabIds = []; // [pane1, pane2] for dual split view (left/right or top/bottom)
    let gridTabIds = []; // [topLeft, topRight, bottomLeft, bottomRight] for 2x2 grid
    let tripleTabIds = []; // [left/main, topRight, bottomRight] or [col1, col2, col3]
    let splitMode = 'none'; // 'none' | 'vertical' | 'horizontal' | 'triple-left' | 'triple-col' | 'grid'
    let splitRatio = 0.5; // for dual split (50%)
    let splitRatioX = 0.5; // for grid & triple-left split (50% horizontal)
    let splitRatioY = 0.5; // for grid & triple-left split (50% vertical)
    let splitRatio3Col1 = 0.3333; // for 3-column split (first divider)
    let splitRatio3Col2 = 0.6667; // for 3-column split (second divider)
    let isDraggingDivider = false;
    let dragMode = null; // 'dual' | 'grid-v' | 'grid-h' | 'grid-cross' | 'triple-v' | 'triple-h' | 'col1' | 'col2'
    let tabSequence = 0;

    function getActiveTab() {
      return activeTabId ? tabs[activeTabId] : null;
    }

    function getSecondaryTab() {
      const id = (dualTabIds && dualTabIds.length > 1) ? dualTabIds[1] : secondaryTabId;
      return id ? tabs[id] : null;
    }

    Object.defineProperty(window, 'term', {
      get() { const t = getActiveTab(); return t ? t.term : null; },
      configurable: true
    });
    Object.defineProperty(window, 'fitAddon', {
      get() { const t = getActiveTab(); return t ? t.fitAddon : null; },
      configurable: true
    });
    Object.defineProperty(window, 'socket', {
      get() { const t = getActiveTab(); return t ? t.socket : null; },
      configurable: true
    });

    function togglePassword() {
      const el = document.getElementById('password');
      el.type = el.type === 'password' ? 'text' : 'password';
    }

    async function handleLogin(e) {
      e.preventDefault();
      const pwd = document.getElementById('password').value;
      const btn = document.getElementById('submit-btn');
      const errBox = document.getElementById('error-box');
      const errMsg = document.getElementById('error-msg');

      btn.disabled = true;
      btn.innerHTML = '<span class="animate-spin mr-2">⏳</span> Authenticating...';
      errBox.classList.add('hidden');

      try {
        const res = await fetch('/api/login', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ password: pwd })
        });
        const data = await res.json();

        if (res.ok && data.success) {
          sessionToken = data.token;
          showTerminal(data.tabs);
        } else {
          errBox.classList.remove('hidden');
          errMsg.innerText = data.error || 'Authentication failed';
        }
      } catch (err) {
        errBox.classList.remove('hidden');
        errMsg.innerText = 'Connection error: ' + err.message;
      } finally {
        btn.disabled = false;
        btn.innerHTML = '<span>Authenticate & Connect</span><span class="text-xs">→</span>';
      }
    }

    async function checkAuth() {
      if (window.IS_READONLY) {
        showTerminal();
        return;
      }
      try {
        const res = await fetch('/api/status');
        const data = await res.json();
        if (data.title && !window.SESSION_TITLE) {
          window.SESSION_TITLE = data.title;
        }
        applySessionTitle();
        if (data.authenticated) {
          if (data.token) {
            sessionToken = data.token;
          }
          showTerminal(data.tabs);
        }
      } catch (e) {
        applySessionTitle();
      }
    }

    function showTerminal(knownTabs) {
      document.getElementById('login-view').classList.add('hidden');
      document.getElementById('terminal-view').classList.remove('hidden');
      updateMobileBarVisibility();
      applySessionTitle();
      if (window.IS_READONLY) {
        applyReadonlyUI();
      }
      initTerminal(knownTabs);
    }

    function sendInterrupt() {
      const cur = getActiveTab();
      const s = cur && cur.socket ? cur.socket : socket;
      if (s && s.readyState === WebSocket.OPEN) {
        s.send(JSON.stringify({ type: 'signal', signal: 'SIGINT' }));
        s.send(JSON.stringify({ type: 'input', data: '\x03' }));
      }
      if (term && !isTouchDevice) term.focus();
    }

    function sendSuspend() {
      const cur = getActiveTab();
      const s = cur && cur.socket ? cur.socket : socket;
      if (s && s.readyState === WebSocket.OPEN) {
        s.send(JSON.stringify({ type: 'signal', signal: 'SIGTSTP' }));
        s.send(JSON.stringify({ type: 'input', data: '\x1a' }));
      }
      if (term && !isTouchDevice) term.focus();
    }

    function sendEOF() {
      const cur = getActiveTab();
      const s = cur && cur.socket ? cur.socket : socket;
      if (s && s.readyState === WebSocket.OPEN) {
        s.send(JSON.stringify({ type: 'input', data: '\x04' }));
      }
      if (term && !isTouchDevice) term.focus();
    }

    function sendCtrlW() {
      const cur = getActiveTab();
      const s = cur && cur.socket ? cur.socket : socket;
      if (s && s.readyState === WebSocket.OPEN) {
        s.send(JSON.stringify({ type: 'input', data: '\x17' }));
      }
      if (term && !isTouchDevice) term.focus();
    }

    function toggleFullscreen() {
      if (!document.fullscreenElement) {
        document.documentElement.requestFullscreen().then(() => {
          if (navigator.keyboard && navigator.keyboard.lock) {
            navigator.keyboard.lock(['KeyW', 'KeyN', 'KeyT']).catch(() => {});
          }
          termFit();
          if (term) term.focus();
          showToast('Fullscreen on (Ctrl+W locked to terminal)');
        }).catch(() => {
          showToast('Fullscreen not permitted');
        });
      } else {
        if (document.exitFullscreen) {
          document.exitFullscreen().then(() => {
            if (navigator.keyboard && navigator.keyboard.unlock) {
              navigator.keyboard.unlock();
            }
            termFit();
            if (term) term.focus();
          }).catch(() => {});
        }
      }
    }

    document.addEventListener('fullscreenchange', () => {
      if (document.fullscreenElement) {
        if (navigator.keyboard && navigator.keyboard.lock) {
          navigator.keyboard.lock(['KeyW', 'KeyN', 'KeyT']).catch(() => {});
        }
        showToast('Fullscreen: Ctrl+W locked to terminal');
      } else {
        if (navigator.keyboard && navigator.keyboard.unlock) {
          navigator.keyboard.unlock();
        }
      }
      setTimeout(termFit, 100);
    });

    window.addEventListener('keydown', (e) => {
      if (e.ctrlKey && !e.shiftKey && !e.altKey && (e.key === 'w' || e.key === 'W')) {
        e.preventDefault();
        e.stopPropagation();
        sendCtrlW();
        return false;
      }
      if (((e.ctrlKey && e.shiftKey) || e.altKey) && (e.key === 'w' || e.key === 'W')) {
        e.preventDefault();
        e.stopPropagation();
        sendCtrlW();
        return false;
      }
      if (e.key === 'F11' || e.keyCode === 122) {
        e.preventDefault();
        e.stopPropagation();
        toggleFullscreen();
        return false;
      }
    }, { capture: true });

    // ==================== MOBILE TERMINAL COMPATIBILITY ====================
    let isTouchDevice = ('ontouchstart' in window) || (navigator.maxTouchPoints > 0) || (window.innerWidth < 768);
    let mobileBarVisible = isTouchDevice;
    let mobileBarCollapsed = false;
    let ctrlSticky = false;
    let altSticky = false;
    let shiftSticky = false;
    let currentFontSize = window.innerWidth < 480 ? 12 : (window.innerWidth < 768 ? 13 : 14);
    let lastMobileTouchTime = 0;

    function sendTerminalData(data) {
      if (window.IS_READONLY) return;
      const cur = getActiveTab();
      const s = cur && cur.socket ? cur.socket : socket;
      if (s && s.readyState === WebSocket.OPEN) {
        if (typeof data === 'string') {
          s.send(new TextEncoder().encode(data));
        } else {
          s.send(data);
        }
      }
    }

    let touchStartX = 0;
    let touchStartY = 0;
    let touchMoved = false;
    let pendingMobileKey = null;
    let keyRepeatTimeout = null;
    let keyRepeatInterval = null;
    let hasRepeated = false;
    let mouseRepeatTimeout = null;
    let mouseRepeatInterval = null;
    let mouseRepeated = false;

    const KEY_REPEAT_INITIAL_DELAY_MS = 350;
    const KEY_REPEAT_INTERVAL_MS = 100;

    function isRepeatableKey(keyType) {
      return keyType === 'up' || keyType === 'down' || keyType === 'left' || keyType === 'right';
    }

    function clearKeyRepeat() {
      if (keyRepeatTimeout) {
        clearTimeout(keyRepeatTimeout);
        keyRepeatTimeout = null;
      }
      if (keyRepeatInterval) {
        clearInterval(keyRepeatInterval);
        keyRepeatInterval = null;
      }
    }

    function clearMouseRepeat() {
      if (mouseRepeatTimeout) {
        clearTimeout(mouseRepeatTimeout);
        mouseRepeatTimeout = null;
      }
      if (mouseRepeatInterval) {
        clearInterval(mouseRepeatInterval);
        mouseRepeatInterval = null;
      }
    }

    function handleMobileKeyTouchStart(e, keyType, val) {
      clearKeyRepeat();
      hasRepeated = false;
      if (!e.touches || e.touches.length === 0) return;
      touchStartX = e.touches[0].clientX;
      touchStartY = e.touches[0].clientY;
      touchMoved = false;
      pendingMobileKey = { keyType, val };

      if (isRepeatableKey(keyType)) {
        keyRepeatTimeout = setTimeout(() => {
          if (!touchMoved && pendingMobileKey) {
            hasRepeated = true;
            lastMobileTouchTime = Date.now();
            executeMobileKey(pendingMobileKey.keyType, pendingMobileKey.val);
            keyRepeatInterval = setInterval(() => {
              if (!touchMoved && pendingMobileKey) {
                executeMobileKey(pendingMobileKey.keyType, pendingMobileKey.val);
              } else {
                clearKeyRepeat();
              }
            }, KEY_REPEAT_INTERVAL_MS);
          }
        }, KEY_REPEAT_INITIAL_DELAY_MS);
      }
    }

    function handleMobileKeyTouchMove(e) {
      if (!pendingMobileKey || !e.touches || e.touches.length === 0) return;
      const dx = Math.abs(e.touches[0].clientX - touchStartX);
      const dy = Math.abs(e.touches[0].clientY - touchStartY);

      if (hasRepeated) {
        if (e.cancelable) e.preventDefault();
        const touch = e.touches[0];
        const el = document.elementFromPoint(touch.clientX, touch.clientY);
        if (!el || !el.closest('.mobile-key') || dx > 35 || dy > 35) {
          clearKeyRepeat();
          pendingMobileKey = null;
          touchMoved = true;
        }
      } else {
        if (dx > 6 || dy > 6) {
          touchMoved = true;
          clearKeyRepeat();
          pendingMobileKey = null;
        }
      }
    }

    function handleMobileKeyTouchEnd(e, keyType, val) {
      clearKeyRepeat();
      if (e && !touchMoved && pendingMobileKey) {
        e.preventDefault();
        e.stopPropagation();
      }
      if (!touchMoved && pendingMobileKey && !hasRepeated) {
        lastMobileTouchTime = Date.now();
        executeMobileKey(pendingMobileKey.keyType, pendingMobileKey.val);
      }
      pendingMobileKey = null;
      touchMoved = false;
      hasRepeated = false;
    }

    function handleMobileKeyTouchCancel() {
      clearKeyRepeat();
      pendingMobileKey = null;
      touchMoved = false;
      hasRepeated = false;
    }

    function handleMobileKeyMouseDown(e, keyType, val) {
      if (Date.now() - lastMobileTouchTime < 450) return;
      if (e.button !== 0) return;
      if (!isRepeatableKey(keyType)) return;

      clearMouseRepeat();
      mouseRepeated = false;

      mouseRepeatTimeout = setTimeout(() => {
        mouseRepeated = true;
        executeMobileKey(keyType, val);
        mouseRepeatInterval = setInterval(() => {
          executeMobileKey(keyType, val);
        }, KEY_REPEAT_INTERVAL_MS);
      }, KEY_REPEAT_INITIAL_DELAY_MS);
    }

    function handleMobileKeyMouseUp(e, keyType, val) {
      clearMouseRepeat();
    }

    function handleMobileKeyMouseLeave(e) {
      clearMouseRepeat();
    }

    // Retain handleMobileKeyTouch for backward compatibility
    function handleMobileKeyTouch(e, keyType, val) {
      if (e) {
        e.preventDefault();
        e.stopPropagation();
      }
      lastMobileTouchTime = Date.now();
      executeMobileKey(keyType, val);
    }

    let isListMouseDragging = false;
    function handleMobileKeyClick(keyType, val) {
      if (Date.now() - lastMobileTouchTime < 450) return;
      if (isListMouseDragging) return;
      if (mouseRepeated) {
        mouseRepeated = false;
        return;
      }
      executeMobileKey(keyType, val);
    }

    function scrollMobileKeys(amount) {
      const list = document.getElementById('mobile-keys-list');
      if (list) {
        list.scrollBy({ left: amount, behavior: 'smooth' });
      }
    }

    function executeMobileKey(keyType, val) {
      if (window.IS_READONLY) {
        showToast('Read-only mode: terminal input disabled');
        return;
      }
      const cur = getActiveTab();

      switch (keyType) {
        case 'esc':
          sendTerminalData('\x1b');
          if (ctrlSticky || altSticky || shiftSticky) {
            ctrlSticky = false;
            altSticky = false;
            shiftSticky = false;
            updateModifierUI();
          }
          break;
        case 'tab':
          if (shiftSticky) {
            sendTerminalData('\x1b[Z'); // ANSI Backtab (Shift+Tab)
            shiftSticky = false;
            updateModifierUI();
          } else if (altSticky) {
            sendTerminalData('\x1b\t');
            altSticky = false;
            updateModifierUI();
          } else {
            sendTerminalData('\t');
          }
          break;
        case 'ctrl':
          toggleCtrlSticky();
          break;
        case 'alt':
          toggleAltSticky();
          break;
        case 'shift':
          toggleShiftSticky();
          break;
        case 'enter':
          if (altSticky) {
            sendTerminalData('\x1b\r');
            altSticky = false;
            updateModifierUI();
          } else {
            sendTerminalData('\r');
            if (shiftSticky || ctrlSticky) {
              shiftSticky = false;
              ctrlSticky = false;
              updateModifierUI();
            }
          }
          break;
        case 'up':
          if (shiftSticky) {
            sendTerminalData('\x1b[1;2A');
            shiftSticky = false;
            updateModifierUI();
          } else if (ctrlSticky) {
            sendTerminalData('\x1b[1;5A');
            ctrlSticky = false;
            updateModifierUI();
          } else if (altSticky) {
            sendTerminalData('\x1b[1;3A');
            altSticky = false;
            updateModifierUI();
          } else {
            sendTerminalData('\x1b[A');
          }
          break;
        case 'down':
          if (shiftSticky) {
            sendTerminalData('\x1b[1;2B');
            shiftSticky = false;
            updateModifierUI();
          } else if (ctrlSticky) {
            sendTerminalData('\x1b[1;5B');
            ctrlSticky = false;
            updateModifierUI();
          } else if (altSticky) {
            sendTerminalData('\x1b[1;3B');
            altSticky = false;
            updateModifierUI();
          } else {
            sendTerminalData('\x1b[B');
          }
          break;
        case 'left':
          if (shiftSticky) {
            sendTerminalData('\x1b[1;2D');
            shiftSticky = false;
            updateModifierUI();
          } else if (ctrlSticky) {
            sendTerminalData('\x1b[1;5D');
            ctrlSticky = false;
            updateModifierUI();
          } else if (altSticky) {
            sendTerminalData('\x1bb');
            altSticky = false;
            updateModifierUI();
          } else {
            sendTerminalData('\x1b[D');
          }
          break;
        case 'right':
          if (shiftSticky) {
            sendTerminalData('\x1b[1;2C');
            shiftSticky = false;
            updateModifierUI();
          } else if (ctrlSticky) {
            sendTerminalData('\x1b[1;5C');
            ctrlSticky = false;
            updateModifierUI();
          } else if (altSticky) {
            sendTerminalData('\x1bf');
            altSticky = false;
            updateModifierUI();
          } else {
            sendTerminalData('\x1b[C');
          }
          break;
        case 'char':
          if (val) {
            if (ctrlSticky) {
              sendCtrlChar(val);
            } else if (altSticky) {
              sendTerminalData('\x1b' + val);
              altSticky = false;
              updateModifierUI();
            } else if (shiftSticky) {
              sendShiftChar(val);
            } else {
              sendTerminalData(val);
            }
          }
          break;
        case 'sigint':
          sendInterrupt();
          break;
        case 'eof':
          sendEOF();
          break;
        case 'clear':
          sendTerminalData('\x0c');
          break;
        case 'toggle-kbd':
          toggleMobileKeyboard();
          break;
        case 'collapse-bar':
          toggleMobileBarCollapse();
          break;
        default:
          break;
      }
    }

    function toggleCtrlSticky() {
      ctrlSticky = !ctrlSticky;
      if (ctrlSticky) {
        altSticky = false;
        shiftSticky = false;
        const cur = getActiveTab();
        if (cur && cur.term) cur.term.focus();
      }
      updateModifierUI();
    }

    function toggleAltSticky() {
      altSticky = !altSticky;
      if (altSticky) {
        ctrlSticky = false;
        shiftSticky = false;
        const cur = getActiveTab();
        if (cur && cur.term) cur.term.focus();
      }
      updateModifierUI();
    }

    function toggleShiftSticky() {
      shiftSticky = !shiftSticky;
      if (shiftSticky) {
        ctrlSticky = false;
        altSticky = false;
        const cur = getActiveTab();
        if (cur && cur.term) cur.term.focus();
      }
      updateModifierUI();
    }

    function updateModifierUI() {
      const ctrlBtn = document.getElementById('mobile-key-ctrl');
      if (ctrlBtn) {
        if (ctrlSticky) {
          ctrlBtn.className = 'mobile-key px-2.5 py-1 text-xs font-mono font-bold bg-orange-500 text-white rounded-md border border-orange-400 shadow-sm shrink-0 transition select-none ring-2 ring-orange-500/50';
        } else {
          ctrlBtn.className = 'mobile-key px-2.5 py-1 text-xs font-mono font-bold bg-slate-800 text-slate-200 rounded-md border border-slate-700 shadow-sm shrink-0 transition select-none';
        }
      }

      const altBtn = document.getElementById('mobile-key-alt');
      if (altBtn) {
        if (altSticky) {
          altBtn.className = 'mobile-key px-2.5 py-1 text-xs font-mono font-bold bg-orange-500 text-white rounded-md border border-orange-400 shadow-sm shrink-0 transition select-none ring-2 ring-orange-500/50';
        } else {
          altBtn.className = 'mobile-key px-2.5 py-1 text-xs font-mono font-bold bg-slate-800 text-slate-200 rounded-md border border-slate-700 shadow-sm shrink-0 transition select-none';
        }
      }

      const shiftBtn = document.getElementById('mobile-key-shift');
      if (shiftBtn) {
        if (shiftSticky) {
          shiftBtn.className = 'mobile-key px-2.5 py-1 text-xs font-mono font-bold bg-orange-500 text-white rounded-md border border-orange-400 shadow-sm shrink-0 transition select-none ring-2 ring-orange-500/50';
        } else {
          shiftBtn.className = 'mobile-key px-2.5 py-1 text-xs font-mono font-bold bg-slate-800 text-slate-200 rounded-md border border-slate-700 shadow-sm shrink-0 transition select-none';
        }
      }
    }

    const SHIFT_MAP = {
      '1': '!', '2': '@', '3': '#', '4': '$', '5': '%',
      '6': '^', '7': '&', '8': '*', '9': '(', '0': ')',
      '`': '~', '-': '_', '=': '+', '[': '{', ']': '}',
      '\\': '|', ';': ':', "'": '"', ',': '<', '.': '>',
      '/': '?'
    };

    function sendShiftChar(str) {
      if (!str) return;
      let out = '';
      for (let i = 0; i < str.length; i++) {
        const c = str[i];
        if (SHIFT_MAP[c]) {
          out += SHIFT_MAP[c];
        } else if (c >= 'a' && c <= 'z') {
          out += c.toUpperCase();
        } else {
          out += c;
        }
      }
      sendTerminalData(out);
      shiftSticky = false;
      updateModifierUI();
    }

    function sendCtrlChar(char) {
      let code = char.charCodeAt(0);
      let ctrlCode;
      if (code >= 97 && code <= 122) { // a-z
        ctrlCode = String.fromCharCode(code - 96);
      } else if (code >= 65 && code <= 90) { // A-Z
        ctrlCode = String.fromCharCode(code - 64);
      } else if (char === '@' || char === ' ') {
        ctrlCode = '\x00';
      } else if (char === '[') {
        ctrlCode = '\x1b';
      } else if (char === '\\') {
        ctrlCode = '\x1c';
      } else if (char === ']') {
        ctrlCode = '\x1d';
      } else if (char === '^') {
        ctrlCode = '\x1e';
      } else if (char === '_') {
        ctrlCode = '\x1f';
      } else {
        ctrlCode = char;
      }
      sendTerminalData(ctrlCode);
      ctrlSticky = false;
      updateModifierUI();
    }

    function toggleMobileKeyboard() {
      const cur = getActiveTab();
      if (!cur || !cur.term) return;
      const textarea = cur.term.textarea;
      if (!textarea) return;

      if (document.activeElement === textarea) {
        textarea.blur();
        showToast('Keyboard hidden');
      } else {
        textarea.focus();
        cur.term.focus();
        showToast('Keyboard focused');
      }
    }

    function toggleMobileBarCollapse() {
      const keysList = document.getElementById('mobile-keys-list');
      const collapseBtn = document.getElementById('mobile-collapse-btn');
      if (!keysList || !collapseBtn) return;

      mobileBarCollapsed = !mobileBarCollapsed;
      if (mobileBarCollapsed) {
        keysList.classList.add('hidden');
        collapseBtn.textContent = '⌃';
        collapseBtn.title = 'Expand Key Bar';
      } else {
        keysList.classList.remove('hidden');
        collapseBtn.textContent = '⌄';
        collapseBtn.title = 'Collapse Key Bar';
      }
      termFit();
    }

    let userToggledMobileBar = false;

    function updateMobileBarVisibility() {
      if (userToggledMobileBar) return;
      const bar = document.getElementById('mobile-accessory-bar');
      if (!bar) return;
      const isFinePointer = window.matchMedia && window.matchMedia('(hover: hover) and (pointer: fine)').matches;
      const isDesktop = isFinePointer || (!isTouchDevice && window.innerWidth >= 768);
      if (isDesktop) {
        bar.classList.add('hidden');
        mobileBarVisible = false;
      } else {
        bar.classList.remove('hidden');
        mobileBarVisible = true;
      }
      const statusText = document.getElementById('mobile-bar-status-text');
      if (statusText) {
        statusText.textContent = mobileBarVisible ? 'Active' : 'Hidden';
        statusText.className = mobileBarVisible ? 'text-[10px] font-mono text-emerald-400' : 'text-[10px] font-mono text-slate-500';
      }
    }

    function toggleMobileBarVisibility() {
      userToggledMobileBar = true;
      mobileBarVisible = !mobileBarVisible;
      const bar = document.getElementById('mobile-accessory-bar');
      const statusText = document.getElementById('mobile-bar-status-text');
      if (bar) {
        if (mobileBarVisible) {
          bar.classList.remove('hidden');
          if (statusText) {
            statusText.textContent = 'Active';
            statusText.className = 'text-[10px] font-mono text-emerald-400';
          }
        } else {
          bar.classList.add('hidden');
          if (statusText) {
            statusText.textContent = 'Hidden';
            statusText.className = 'text-[10px] font-mono text-slate-500';
          }
        }
      }
      termFit();
    }

    function toggleMobileActionsMenu() {
      const m = document.getElementById('mobile-actions-menu');
      if (!m) return;
      m.classList.toggle('hidden');
    }

    function closeMobileActionsMenu() {
      const m = document.getElementById('mobile-actions-menu');
      if (m) m.classList.add('hidden');
    }

    function adjustFontSize(delta) {
      const newSize = Math.max(9, Math.min(24, currentFontSize + delta));
      if (newSize === currentFontSize) return;
      currentFontSize = newSize;
      Object.values(tabs).forEach(tab => {
        if (tab && tab.term) {
          tab.term.options.fontSize = currentFontSize;
          if (tab.fitAddon) tab.fitAddon.fit();
          sendResize(tab);
        }
      });
      showToast(`Font Size: ${currentFontSize}px`);
    }

    function updateViewportLayout() {
      const termView = document.getElementById('terminal-view');
      if (!termView) return;

      updateMobileBarVisibility();

      if (window.visualViewport) {
        const vv = window.visualViewport;
        if (window.innerWidth <= 768 || ('ontouchstart' in window) || navigator.maxTouchPoints > 0) {
          termView.style.height = `${vv.height}px`;
          window.scrollTo(0, 0);
        } else {
          termView.style.height = '';
        }
      }
      termFit();
    }

    let originalDocTitle = (window.SESSION_TITLE || document.title || 'Fire SSH');
    let titleBlinkInterval = null;

    function applySessionTitle(newTitle) {
      if (typeof newTitle === 'string') {
        window.SESSION_TITLE = newTitle;
      }
      const titleToApply = window.SESSION_TITLE || 'Fire PM';
      document.title = titleToApply;
      originalDocTitle = titleToApply;

      const brandEl = document.getElementById('brand-header-title');
      if (brandEl) {
        brandEl.textContent = titleToApply;
        brandEl.title = titleToApply + (window.IS_READONLY ? '' : ' (Click to rename)');
      }
      const loginSubtitle = document.getElementById('login-card-subtitle');
      if (loginSubtitle) {
        loginSubtitle.textContent = titleToApply;
      }
    }

    async function promptUpdateTitle() {
      if (window.IS_READONLY) return;
      const current = window.SESSION_TITLE || '';
      const newTitle = prompt('Enter session title (browser tab & header):', current);
      if (newTitle === null) return;
      const clean = newTitle.trim();
      try {
        const res = await fetch('/api/title', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ title: clean })
        });
        const data = await res.json();
        if (res.ok && data.success) {
          applySessionTitle(data.title);
          showToast(`Session title updated to "${data.title || 'Fire PM'}"`);
        } else {
          showToast(data.error || 'Failed to update title');
        }
      } catch (e) {
        showToast('Error updating session title');
      }
    }

    function promptRenameTab(tabId) {
      if (window.IS_READONLY) return;
      const targetId = tabId || activeTabId;
      const tab = tabs[targetId];
      if (!tab) return;
      const newName = prompt(`Rename Tab ${tab.index}:`, tab.title || '');
      if (newName === null) return;
      tab.title = newName.trim() || 'bash';
      renderTabsList();
      saveTabsState();
      fetchCwdEntries(tabId);
      showToast(`Tab ${tab.index} renamed to "${tab.title}"`);
    }

    function playNotificationChime() {
      try {
        const AudioCtx = window.AudioContext || window.webkitAudioContext;
        if (!AudioCtx) return;
        const ctx = new AudioCtx();
        if (ctx.state === 'suspended') ctx.resume();
        const now = ctx.currentTime;

        const osc1 = ctx.createOscillator();
        const gain1 = ctx.createGain();
        osc1.type = 'sine';
        osc1.frequency.setValueAtTime(587.33, now); // D5
        gain1.gain.setValueAtTime(0.12, now);
        gain1.gain.exponentialRampToValueAtTime(0.001, now + 0.28);
        osc1.connect(gain1);
        gain1.connect(ctx.destination);
        osc1.start(now);
        osc1.stop(now + 0.28);

        const osc2 = ctx.createOscillator();
        const gain2 = ctx.createGain();
        osc2.type = 'sine';
        osc2.frequency.setValueAtTime(880, now + 0.12); // A5
        gain2.gain.setValueAtTime(0.12, now + 0.12);
        gain2.gain.exponentialRampToValueAtTime(0.001, now + 0.42);
        osc2.connect(gain2);
        gain2.connect(ctx.destination);
        osc2.start(now + 0.12);
        osc2.stop(now + 0.42);
      } catch (e) {}
    }

    function triggerTaskAlert(title, message, source) {
      playNotificationChime();

      if (document.hidden || !document.hasFocus()) {
        try {
          if ('Notification' in window && Notification.permission === 'granted') {
            const notif = new Notification(title, {
              body: message,
              tag: 'fire-task-alert'
            });
            notif.onclick = () => {
              window.focus();
              notif.close();
            };
          }
        } catch(e) {}

        if (!titleBlinkInterval) {
          let blink = false;
          titleBlinkInterval = setInterval(() => {
            blink = !blink;
            document.title = blink ? `🔔 ${title}!` : originalDocTitle;
          }, 1000);
        }
      }

      showToast(`🔔 ${title}: ${message}`);
    }

    window.addEventListener('focus', () => {
      if (titleBlinkInterval) {
        clearInterval(titleBlinkInterval);
        titleBlinkInterval = null;
        document.title = originalDocTitle;
      }
    });

    window.addEventListener('blur', () => {
      clearKeyRepeat();
      clearMouseRepeat();
    });

    function toggleNotificationPanel() {
      const panel = document.getElementById('notify-panel');
      if (!panel) return;
      const isHidden = panel.classList.contains('hidden');
      const latPanel = document.getElementById('latency-panel');
      if (latPanel) latPanel.classList.add('hidden');

      panel.classList.toggle('hidden');
      if (isHidden) {
        updateNotifyPanelUI();
        if ('Notification' in window && Notification.permission === 'default') {
          requestDesktopNotificationPerm();
        }
      }
    }

    function updateNotifyPanelUI() {
      const statusEl = document.getElementById('notify-perm-status');
      const actionEl = document.getElementById('notify-perm-action');
      const badge = document.getElementById('notify-badge');
      if (!statusEl || !actionEl) return;

      if (!('Notification' in window)) {
        statusEl.innerHTML = '<span class="text-amber-400">Unsupported</span>';
        actionEl.innerHTML = '<p class="text-[10px] text-slate-400">Browser does not support desktop notifications. Audio chime is active.</p>';
        if (badge) badge.className = 'w-1.5 h-1.5 rounded-full bg-amber-400';
        return;
      }

      const perm = Notification.permission;
      if (perm === 'granted') {
        statusEl.innerHTML = '<span class="text-emerald-400 font-semibold">● Allowed</span>';
        actionEl.innerHTML = '<button onclick="playNotificationChime(); showToast(\'Desktop notifications active!\'); try { new Notification(\'Fire SSH\', { body: \'Test notification successful!\' }); } catch(e){}" class="w-full py-1 text-xs bg-slate-800 hover:bg-slate-700 text-slate-200 border border-slate-700 rounded-lg transition font-mono flex items-center justify-center gap-1"><span>📬</span> Send Test Notification</button>';
        if (badge) badge.className = 'w-1.5 h-1.5 rounded-full bg-emerald-400 animate-pulse';
      } else if (perm === 'denied') {
        statusEl.innerHTML = '<span class="text-red-400 font-semibold">● Blocked in Browser</span>';
        actionEl.innerHTML = '<div class="p-2 bg-red-950/40 border border-red-500/30 rounded-lg text-[11px] text-red-300 leading-tight"><span class="font-semibold">How to enable:</span><br>Click the 🔒 or ⚙️ icon in your browser URL address bar and set <b>Notifications</b> to <b>Allow</b>.</div>';
        if (badge) badge.className = 'w-1.5 h-1.5 rounded-full bg-red-400';
      } else {
        statusEl.innerHTML = '<span class="text-amber-400 font-semibold">● Not Enabled</span>';
        actionEl.innerHTML = '<button onclick="requestDesktopNotificationPerm()" class="w-full py-1 text-xs bg-emerald-600 hover:bg-emerald-500 text-white font-medium rounded-lg shadow transition flex items-center justify-center gap-1"><span>🔔</span> Enable Desktop Alerts</button>';
        if (badge) badge.className = 'w-1.5 h-1.5 rounded-full bg-amber-400';
      }
    }

    function requestDesktopNotificationPerm() {
      if (!('Notification' in window)) {
        showToast('Desktop notifications not supported in this browser');
        return;
      }
      let handled = false;
      function onDone(perm) {
        if (handled) return;
        handled = true;
        updateNotifyPanelUI();
        if (perm === 'granted') {
          playNotificationChime();
          showToast('Notifications enabled!');
          try {
            new Notification('Fire SSH', { body: 'Notifications enabled successfully!' });
          } catch(e) {}
        } else if (perm === 'denied') {
          showToast('Notifications blocked in browser settings.');
        }
      }
      try {
        const req = Notification.requestPermission(onDone);
        if (req && typeof req.then === 'function') {
          req.then(onDone).catch(() => {});
        }
      } catch(e) {
        console.error(e);
      }
    }

    document.addEventListener('click', (e) => {
      const panel = document.getElementById('notify-panel');
      const btn = document.getElementById('notify-btn');
      if (panel && btn && !panel.contains(e.target) && !btn.contains(e.target)) {
        panel.classList.add('hidden');
      }
    });

    function updateNotifyBtnState() {
      updateNotifyPanelUI();
    }

    function toggleNotifications() {
      toggleNotificationPanel();
    }

    // ==================== FILE TRANSFER & DRAG-AND-DROP ====================
    let dragCounter = 0;
    let currentCwd = '/root';
    let pendingUploadFiles = [];

    async function fetchSuggestData(params = {}) {
      const qsParts = [];
      if (params.dir) qsParts.push(`dir=${encodeURIComponent(params.dir)}`);
      if (params.type) qsParts.push(`type=${encodeURIComponent(params.type)}`);
      if (params.depth) qsParts.push(`depth=${encodeURIComponent(params.depth)}`);
      if (params.tab) qsParts.push(`tab=${encodeURIComponent(params.tab)}`);
      if (typeof sessionToken !== 'undefined' && sessionToken) qsParts.push(`token=${encodeURIComponent(sessionToken)}`);
      const res = await fetch(`/api/suggest${qsParts.length ? '?' + qsParts.join('&') : ''}`);
      let data = null;
      try { data = await res.json(); } catch (_) {}
      return { ok: res.ok, status: res.status, data };
    }

    // ==================== FAST 0-LATENCY DIRECTORY AUTOCOMPLETE ====================
    // Caches directory listings so keystrokes filter instantly in-memory without network calls
    const fsDirCache = new Map(); // dirPath -> { items: [], ts: Date.now() }
    const fsDirInFlight = new Map();
    const FS_CACHE_TTL = 30000; // 30 seconds cache

    async function fetchDirListing(dirPath, filterType = 'all', forceRefresh = false) {
      const cacheKey = `${filterType}:${dirPath}`;
      const cached = fsDirCache.get(cacheKey);
      if (!forceRefresh && cached && (Date.now() - cached.ts < FS_CACHE_TTL)) {
        return cached.items;
      }
      if (!forceRefresh && fsDirInFlight.has(cacheKey)) {
        return fsDirInFlight.get(cacheKey);
      }

      const promise = (async () => {
        try {
          const { ok, data } = await fetchSuggestData({
            dir: dirPath,
            type: filterType,
            tab: activeTabId || undefined
          });
          if (ok && data && data.success && Array.isArray(data.items)) {
            fsDirCache.set(cacheKey, { items: data.items, ts: Date.now() });
            return data.items;
          }
        } catch (e) {}
        return cached ? cached.items : [];
      })();
      fsDirInFlight.set(cacheKey, promise);
      try {
        return await promise;
      } finally {
        fsDirInFlight.delete(cacheKey);
      }
    }

    class PathAutocomplete {
      constructor(options) {
        this.inputEl = options.inputEl;
        this.dropdownEl = options.dropdownEl;
        this.spinnerEl = options.spinnerEl;
        this.countBadgeEl = options.countBadgeEl;
        this.filterType = options.filterType || 'all'; // 'all' or 'dir_only'
        this.onSelect = options.onSelect || null;
        this.items = [];
        this.selectedIndex = -1;
        this.debounceTimer = null;
        this.isFetching = false;

        this.init();
      }

      init() {
        if (!this.inputEl || !this.dropdownEl) return;

        this.inputEl.addEventListener('input', () => this.handleInput());
        this.inputEl.addEventListener('focus', () => this.handleFocus());
        this.inputEl.addEventListener('keydown', (e) => this.handleKeyDown(e));

        document.addEventListener('click', (e) => {
          if (!this.inputEl.contains(e.target) && !this.dropdownEl.contains(e.target)) {
            this.hide();
          }
        });
      }

      parseInputPath(val) {
        const raw = val.trim();
        if (!raw) {
          return { parentDir: currentCwd, baseName: '', isAbsolute: false };
        }
        const isAbs = raw.startsWith('/') || raw.startsWith('~');
        if (raw === '/' || raw === '~') {
          return { parentDir: raw, baseName: '', isAbsolute: true };
        }
        if (raw.endsWith('/')) {
          return { parentDir: raw.slice(0, -1) || '/', baseName: '', isAbsolute: isAbs };
        }
        const lastSlash = raw.lastIndexOf('/');
        if (lastSlash === -1) {
          return { parentDir: currentCwd, baseName: raw, isAbsolute: false };
        }
        const parent = raw.slice(0, lastSlash) || '/';
        const base = raw.slice(lastSlash + 1);
        return { parentDir: parent, baseName: base, isAbsolute: isAbs };
      }

      async handleFocus() {
        await this.refreshSuggestions();
      }

      handleInput() {
        clearTimeout(this.debounceTimer);
        // Instant local filter if we already have items from the parent directory
        const { parentDir, baseName } = this.parseInputPath(this.inputEl.value);
        const cacheKey = `${this.filterType}:${parentDir}`;
        const cached = fsDirCache.get(cacheKey);

        if (cached) {
          this.renderList(cached.items, baseName, parentDir);
        }

        // Slight debounce for fetching new directory if not in cache
        this.debounceTimer = setTimeout(() => {
          this.refreshSuggestions();
        }, 120);
      }

      async refreshSuggestions(force = false) {
        const { parentDir, baseName } = this.parseInputPath(this.inputEl.value);
        if (this.spinnerEl) this.spinnerEl.classList.remove('hidden');

        const items = await fetchDirListing(parentDir, this.filterType, force);
        if (this.spinnerEl) this.spinnerEl.classList.add('hidden');

        this.renderList(items, baseName, parentDir);
      }

      renderList(items, query, parentDir) {
        if (!items || !items.length) {
          this.dropdownEl.innerHTML = '<div class="px-3 py-2 text-[11px] text-slate-500 italic">No matching files or directories</div>';
          this.dropdownEl.classList.remove('hidden');
          if (this.countBadgeEl) this.countBadgeEl.textContent = '';
          this.items = [];
          this.selectedIndex = -1;
          return;
        }

        const q = (query || '').toLowerCase();
        // Instant matching: prefix matches first, then substring matches
        let matches = items.filter(item => {
          const name = item.name.toLowerCase();
          return !q || name.includes(q);
        });

        // Sort exact prefix matches first
        matches.sort((a, b) => {
          const aName = a.name.toLowerCase();
          const bName = b.name.toLowerCase();
          const aPrefix = aName.startsWith(q);
          const bPrefix = bName.startsWith(q);
          if (aPrefix && !bPrefix) return -1;
          if (!aPrefix && bPrefix) return 1;
          if (a.is_dir && !b.is_dir) return -1;
          if (!a.is_dir && b.is_dir) return 1;
          return aName.localeCompare(bName);
        });

        // Limit dropdown items to 40 for DOM performance
        matches = matches.slice(0, 40);
        this.items = matches;
        this.selectedIndex = matches.length > 0 ? 0 : -1;

        if (matches.length === 0) {
          this.dropdownEl.innerHTML = `<div class="px-3 py-2 text-[11px] text-slate-500 italic">No files matching "${query}"</div>`;
          this.dropdownEl.classList.remove('hidden');
          if (this.countBadgeEl) this.countBadgeEl.textContent = '0 items';
          return;
        }

        if (this.countBadgeEl) {
          this.countBadgeEl.textContent = `${matches.length} item${matches.length === 1 ? '' : 's'}`;
        }

        this.dropdownEl.innerHTML = matches.map((item, idx) => {
          const icon = item.is_dir ? '📁' : '📄';
          const sizeStr = item.is_dir ? '' : `<span class="text-[10px] text-slate-500 font-mono">${formatBytes(item.size || 0)}</span>`;
          const isSelected = idx === this.selectedIndex;
          const activeClass = isSelected ? 'bg-orange-500/20 text-orange-200 border-l-2 border-orange-500' : 'text-slate-300 hover:bg-slate-900 border-l-2 border-transparent';
          const safeName = escapeHtml(item.name || '');

          return `
            <div data-idx="${idx}" class="suggestion-item px-3 py-1.5 cursor-pointer flex items-center justify-between transition text-xs font-mono select-none ${activeClass}">
              <div class="flex items-center gap-2 truncate">
                <span>${icon}</span>
                <span class="truncate ${item.is_dir ? 'font-medium text-white' : ''}">${safeName}${item.is_dir ? '/' : ''}</span>
              </div>
              ${sizeStr}
            </div>
          `;
        }).join('');

        this.dropdownEl.querySelectorAll('.suggestion-item').forEach(el => {
          el.addEventListener('mousedown', (e) => {
            e.preventDefault(); // keep input focused
            const idx = parseInt(el.getAttribute('data-idx'), 10);
            this.selectItem(idx);
          });
        });

        this.dropdownEl.classList.remove('hidden');
        this.scrollSelectedIntoView();
      }

      scrollSelectedIntoView() {
        const active = this.dropdownEl.querySelector(`.suggestion-item[data-idx="${this.selectedIndex}"]`);
        if (active) {
          active.scrollIntoView({ block: 'nearest' });
        }
      }

      updateSelectionUI() {
        const items = this.dropdownEl.querySelectorAll('.suggestion-item');
        items.forEach((el, idx) => {
          if (idx === this.selectedIndex) {
            el.className = 'suggestion-item px-3 py-1.5 cursor-pointer flex items-center justify-between transition text-xs font-mono select-none bg-orange-500/20 text-orange-200 border-l-2 border-orange-500';
          } else {
            el.className = 'suggestion-item px-3 py-1.5 cursor-pointer flex items-center justify-between transition text-xs font-mono select-none text-slate-300 hover:bg-slate-900 border-l-2 border-transparent';
          }
        });
        this.scrollSelectedIntoView();
      }

      selectItem(idx) {
        if (idx < 0 || idx >= this.items.length) return;
        const item = this.items[idx];
        const val = this.inputEl.value.trim();
        const lastSlash = val.lastIndexOf('/');

        let newPath = '';
        if (lastSlash === -1) {
          newPath = item.name;
        } else {
          newPath = val.slice(0, lastSlash + 1) + item.name;
        }

        if (item.is_dir) {
          newPath += '/';
        }

        this.inputEl.value = newPath;

        if (item.is_dir) {
          // Immediately prefetch directory contents for the next stage
          this.refreshSuggestions(false);
        } else {
          this.hide();
        }

        if (this.onSelect) this.onSelect(item, newPath);
      }

      handleKeyDown(e) {
        const isVisible = !this.dropdownEl.classList.contains('hidden');

        if (e.key === 'ArrowDown') {
          if (!isVisible) {
            this.refreshSuggestions();
            return;
          }
          e.preventDefault();
          if (this.items.length > 0) {
            this.selectedIndex = (this.selectedIndex + 1) % this.items.length;
            this.updateSelectionUI();
          }
        } else if (e.key === 'ArrowUp') {
          if (!isVisible) return;
          e.preventDefault();
          if (this.items.length > 0) {
            this.selectedIndex = (this.selectedIndex - 1 + this.items.length) % this.items.length;
            this.updateSelectionUI();
          }
        } else if (e.key === 'Tab') {
          if (isVisible && this.items.length > 0) {
            e.preventDefault();
            this.selectItem(this.selectedIndex >= 0 ? this.selectedIndex : 0);
          }
        } else if (e.key === 'Enter') {
          if (isVisible && this.selectedIndex >= 0 && this.items.length > 0) {
            const item = this.items[this.selectedIndex];
            if (item.is_dir) {
              const currentVal = this.inputEl.value.trim().replace(/\/+$/, '');
              if (currentVal.endsWith(item.name) && this.filterType === 'dir_only') {
                this.hide();
                return;
              }
              e.preventDefault();
              this.selectItem(this.selectedIndex);
              return;
            }
          }
          this.hide();
        } else if (e.key === 'Escape') {
          if (isVisible) {
            e.preventDefault();
            this.hide();
          }
        }
      }

      hide() {
        this.dropdownEl.classList.add('hidden');
        if (this.countBadgeEl) this.countBadgeEl.textContent = '';
      }
    }

    let downloadAutoComp = null;
    let uploadDestAutoComp = null;

    async function updateCwd() {
      try {
        const tabParam = activeTabId ? `tab=${encodeURIComponent(activeTabId)}` : '';
        const tokenParam = sessionToken ? `token=${encodeURIComponent(sessionToken)}` : '';
        const qs = [tabParam, tokenParam].filter(Boolean).join('&');
        const res = await fetch(`/api/cwd${qs ? '?' + qs : ''}`);
        if (res.ok) {
          const data = await res.json();
          if (data && data.cwd) {
            currentCwd = data.cwd;
            const dropDirEl = document.getElementById('drop-target-dir');
            if (dropDirEl) dropDirEl.textContent = currentCwd;
            const dlHintEl = document.getElementById('download-cwd-hint');
            if (dlHintEl) dlHintEl.textContent = currentCwd;
            const upDestInput = document.getElementById('upload-dest-input');
            if (upDestInput && !upDestInput.value) upDestInput.value = currentCwd;
          }
        }
      } catch(e) {}
    }

    function formatBytes(bytes) {
      if (bytes === 0) return '0 B';
      const k = 1024;
      const sizes = ['B', 'KB', 'MB', 'GB', 'TB'];
      const i = Math.floor(Math.log(bytes) / Math.log(k));
      return parseFloat((bytes / Math.pow(k, i)).toFixed(1)) + ' ' + sizes[i];
    }

    // Drag and Drop Event Listeners
    function isFileDragEvent(e) {
      if (typeof draggedTabId !== 'undefined' && draggedTabId) return false;
      if (!e || !e.dataTransfer) return false;
      const types = e.dataTransfer.types;
      if (!types) return false;
      for (let i = 0; i < types.length; i++) {
        if (types[i] === 'Files' || types[i] === 'application/x-moz-file') {
          return true;
        }
      }
      return false;
    }

    window.addEventListener('dragenter', (e) => {
      if (window.IS_READONLY) return;
      if (!isFileDragEvent(e)) return;
      e.preventDefault();
      dragCounter++;
      if (dragCounter === 1) {
        updateCwd();
        const overlay = document.getElementById('drop-overlay');
        if (overlay) overlay.classList.remove('hidden');
      }
    });

    window.addEventListener('dragover', (e) => {
      if (window.IS_READONLY) return;
      if (!isFileDragEvent(e)) return;
      e.preventDefault();
      if (e.dataTransfer) e.dataTransfer.dropEffect = 'copy';
    });

    window.addEventListener('dragleave', (e) => {
      if (window.IS_READONLY) return;
      if (!isFileDragEvent(e)) return;
      e.preventDefault();
      dragCounter--;
      if (dragCounter <= 0) {
        dragCounter = 0;
        const overlay = document.getElementById('drop-overlay');
        if (overlay) overlay.classList.add('hidden');
      }
    });

    window.addEventListener('drop', (e) => {
      if (window.IS_READONLY) return;
      if (!isFileDragEvent(e)) {
        dragCounter = 0;
        const overlay = document.getElementById('drop-overlay');
        if (overlay) overlay.classList.add('hidden');
        return;
      }
      e.preventDefault();
      dragCounter = 0;
      const overlay = document.getElementById('drop-overlay');
      if (overlay) overlay.classList.add('hidden');

      if (e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files.length > 0) {
        // Drop into upload modal to allow choosing/verifying target directory
        openUploadModal(e.dataTransfer.files);
      }
    });

    function triggerFileInput() {
      openUploadModal();
    }

    function handleFileSelect(e) {
      if (e.target && e.target.files && e.target.files.length > 0) {
        openUploadModal(e.target.files);
      }
    }

    // ==================== UPLOAD MODAL & DESTINATION SELECTION ====================
    async function openUploadModal(initialFiles = null) {
      if (window.IS_READONLY) return;
      await updateCwd();

      const modal = document.getElementById('upload-modal');
      const destInput = document.getElementById('upload-dest-input');

      if (modal) modal.classList.remove('hidden');
      if (destInput) {
        destInput.value = currentCwd;
      }

      if (!uploadDestAutoComp) {
        uploadDestAutoComp = new PathAutocomplete({
          inputEl: document.getElementById('upload-dest-input'),
          dropdownEl: document.getElementById('upload-dest-suggestions'),
          spinnerEl: document.getElementById('upload-dest-spinner'),
          filterType: 'dir_only'
        });
      }

      if (initialFiles && initialFiles.length > 0) {
        pendingUploadFiles = Array.from(initialFiles);
      } else {
        pendingUploadFiles = [];
      }
      renderUploadFilesList();

      setTimeout(() => {
        if (destInput) destInput.focus();
        if (uploadDestAutoComp) uploadDestAutoComp.refreshSuggestions();
      }, 50);
    }

    function closeUploadModal() {
      const modal = document.getElementById('upload-modal');
      if (modal) modal.classList.add('hidden');
      if (uploadDestAutoComp) uploadDestAutoComp.hide();
      pendingUploadFiles = [];
    }

    function handleModalFileSelect(e) {
      if (e.target && e.target.files && e.target.files.length > 0) {
        for (let i = 0; i < e.target.files.length; i++) {
          pendingUploadFiles.push(e.target.files[i]);
        }
        renderUploadFilesList();
      }
    }

    function removePendingFile(idx) {
      if (idx >= 0 && idx < pendingUploadFiles.length) {
        pendingUploadFiles.splice(idx, 1);
        renderUploadFilesList();
      }
    }

    function renderUploadFilesList() {
      const listEl = document.getElementById('upload-files-list');
      const startBtn = document.getElementById('start-upload-btn');
      if (!listEl) return;

      if (!pendingUploadFiles.length) {
        listEl.innerHTML = '<div class="text-slate-500 text-[11px] text-center py-3">No files selected. Drag & drop files here or click "+ Select More".</div>';
        if (startBtn) startBtn.disabled = true;
        return;
      }

      if (startBtn) startBtn.disabled = false;
      let totalSize = 0;
      listEl.innerHTML = pendingUploadFiles.map((file, idx) => {
        totalSize += file.size || 0;
        const safeName = escapeHtml(file.name || 'unnamed');
        return `
          <div class="flex items-center justify-between px-2 py-1 bg-slate-900 rounded-lg text-slate-300">
            <span class="truncate max-w-[280px]">${safeName}</span>
            <div class="flex items-center gap-2 shrink-0">
              <span class="text-[10px] text-slate-500">${formatBytes(file.size || 0)}</span>
              <button type="button" onclick="removePendingFile(${idx})" class="text-slate-400 hover:text-red-400 transition text-xs">✕</button>
            </div>
          </div>
        `;
      }).join('');
    }

    async function handleUploadSubmit(e) {
      e.preventDefault();
      if (!pendingUploadFiles || !pendingUploadFiles.length) {
        showToast('Please select at least one file to upload');
        return;
      }

      const destInput = document.getElementById('upload-dest-input');
      const targetDest = (destInput && destInput.value.trim()) ? destInput.value.trim() : currentCwd;
      const filesToUpload = [...pendingUploadFiles];

      closeUploadModal();
      await executeFileUpload(filesToUpload, targetDest);
    }

    async function executeFileUpload(files, destDirectory) {
      if (!files || files.length === 0) return;

      const progressCard = document.getElementById('upload-progress-card');
      const filenameEl = document.getElementById('upload-filename');
      const percentEl = document.getElementById('upload-percent');
      const barEl = document.getElementById('upload-bar');
      const bytesEl = document.getElementById('upload-bytes');

      let successCount = 0;
      for (let i = 0; i < files.length; i++) {
        const file = files[i];
        if (progressCard) progressCard.classList.remove('hidden');
        if (filenameEl) filenameEl.textContent = files.length > 1 ? `(${i + 1}/${files.length}) ${file.name}` : file.name;
        if (percentEl) percentEl.textContent = '0%';
        if (barEl) barEl.style.width = '0%';
        if (bytesEl) bytesEl.textContent = `0 B / ${formatBytes(file.size)}`;

        try {
          await new Promise((resolve, reject) => {
            const xhr = new XMLHttpRequest();
            const tabParam = activeTabId ? `tab=${encodeURIComponent(activeTabId)}` : '';
            const tokenParam = sessionToken ? `token=${encodeURIComponent(sessionToken)}` : '';
            const nameParam = `name=${encodeURIComponent(file.name)}`;
            const destParam = `dest=${encodeURIComponent(destDirectory)}`;
            const qs = [nameParam, destParam, tabParam, tokenParam].filter(Boolean).join('&');
            const url = `/api/upload?${qs}`;
            xhr.open('POST', url, true);

            xhr.upload.onprogress = (evt) => {
              if (evt.lengthComputable) {
                const pct = Math.round((evt.loaded / evt.total) * 100);
                if (percentEl) percentEl.textContent = `${pct}%`;
                if (barEl) barEl.style.width = `${pct}%`;
                if (bytesEl) bytesEl.textContent = `${formatBytes(evt.loaded)} / ${formatBytes(evt.total)}`;
              }
            };

            xhr.onload = () => {
              if (xhr.status === 200) {
                successCount++;
                showToast(`Uploaded ${file.name} to ${destDirectory}`);
                resolve();
              } else {
                let errMsg = `Upload failed (${xhr.status})`;
                try {
                  const res = JSON.parse(xhr.responseText);
                  if (res && res.error) errMsg = res.error;
                } catch(e) {
                  const titleMatch = xhr.responseText.match(/<title>(.*?)<\/title>/i);
                  if (titleMatch && titleMatch[1]) errMsg = titleMatch[1];
                  else if (xhr.responseText.length > 0 && xhr.responseText.length < 150) errMsg = xhr.responseText.trim();
                }
                showToast(`Upload failed: ${errMsg}`);
                reject(new Error(errMsg));
              }
            };

            xhr.onerror = () => {
              showToast(`Network error uploading ${file.name}`);
              reject(new Error('Network error'));
            };

            xhr.send(file);
          });
        } catch(err) {
          console.error('File upload error:', err);
        }
      }

      if (progressCard) {
        setTimeout(() => {
          progressCard.classList.add('hidden');
        }, 1200);
      }

      if (successCount > 0) {
        playNotificationChime();
        if ('Notification' in window && Notification.permission === 'granted') {
          new Notification('Fire SSH', {
            body: `Uploaded ${successCount} file(s) to ${destDirectory}`
          });
        }
      }
    }

    // ==================== DOWNLOAD MODAL & FILE AUTOCOMPLETE ====================
    async function openDownloadModal() {
      await updateCwd();
      const modal = document.getElementById('download-modal');
      const input = document.getElementById('download-path-input');
      const errorBanner = document.getElementById('download-error-banner');
      if (modal) modal.classList.remove('hidden');
      if (errorBanner) errorBanner.classList.add('hidden');

      if (!downloadAutoComp) {
        downloadAutoComp = new PathAutocomplete({
          inputEl: document.getElementById('download-path-input'),
          dropdownEl: document.getElementById('download-suggestions'),
          spinnerEl: document.getElementById('download-spinner'),
          countBadgeEl: document.getElementById('download-count-badge'),
          filterType: 'all',
          onSelect: () => {
            const errorBanner = document.getElementById('download-error-banner');
            if (errorBanner) errorBanner.classList.add('hidden');
          }
        });
      }

      if (input) {
        input.value = '';
        setTimeout(() => {
          input.focus();
          if (downloadAutoComp) downloadAutoComp.refreshSuggestions();
        }, 50);
      }
    }

    function closeDownloadModal() {
      const modal = document.getElementById('download-modal');
      const errorBanner = document.getElementById('download-error-banner');
      if (modal) modal.classList.add('hidden');
      if (errorBanner) errorBanner.classList.add('hidden');
      if (downloadAutoComp) downloadAutoComp.hide();
    }

    function showDownloadModalError(msg) {
      const errorBanner = document.getElementById('download-error-banner');
      const errorMsgEl = document.getElementById('download-error-msg');
      if (errorBanner && errorMsgEl) {
        errorMsgEl.textContent = msg;
        errorBanner.classList.remove('hidden');
      }
      showToast(msg);
    }

    async function handleDownloadSubmit(e) {
      e.preventDefault();
      const input = document.getElementById('download-path-input');
      const submitBtn = document.getElementById('download-submit-btn');
      const errorBanner = document.getElementById('download-error-banner');
      if (!input) return;
      const val = input.value.trim();
      if (!val) return;

      if (errorBanner) errorBanner.classList.add('hidden');
      const tabParam = activeTabId ? `tab=${encodeURIComponent(activeTabId)}` : '';
      const tokenParam = sessionToken ? `token=${encodeURIComponent(sessionToken)}` : '';
      const fileParam = `file=${encodeURIComponent(val)}`;
      const qs = [fileParam, tabParam, tokenParam].filter(Boolean).join('&');
      const dlUrl = `/api/download?${qs}`;

      if (submitBtn) {
        submitBtn.disabled = true;
        submitBtn.classList.add('opacity-75');
      }

      try {
        // Fast preflight check (~10ms) to ensure file/directory exists and auth is valid
        const res = await fetch(dlUrl, { method: 'HEAD' });

        if (!res.ok) {
          let errMsg = `Download failed (HTTP ${res.status})`;
          try {
            const errRes = await fetch(dlUrl, { method: 'GET' });
            const data = await errRes.json();
            if (data && data.error) errMsg = data.error;
          } catch(e) {}
          showDownloadModalError(errMsg);
          return;
        }

        // Verified valid: close modal immediately and trigger native browser streaming
        closeDownloadModal();
        const a = document.createElement('a');
        a.href = dlUrl;
        document.body.appendChild(a);
        a.click();
        document.body.removeChild(a);
        showToast('Download started');
      } catch(err) {
        showDownloadModalError(`Download error: ${err.message || 'connection failed'}`);
      } finally {
        if (submitBtn) {
          submitBtn.disabled = false;
          submitBtn.classList.remove('opacity-75');
        }
      }
    }

    // ==================== READ-ONLY LIVE SESSION SHARING ====================
    function openShareModal() {
      const modal = document.getElementById('share-modal');
      if (modal) {
        modal.classList.remove('hidden');
        loadShareLinks();
      }
    }

    function closeShareModal() {
      const modal = document.getElementById('share-modal');
      if (modal) modal.classList.add('hidden');
    }

    async function loadShareLinks() {
      const container = document.getElementById('active-shares-container');
      if (!container) return;
      try {
        const res = await fetch('/api/share/list');
        if (!res.ok) {
          container.innerHTML = '<div class="text-slate-500 text-center py-2">Failed to load share links</div>';
          return;
        }
        const data = await res.json();
        const shares = data.shares || [];
        if (shares.length === 0) {
          container.innerHTML = '<div class="text-slate-500 text-center py-3">No active share links. Generate one above!</div>';
          return;
        }

        const now = Date.now() / 1000;
        container.innerHTML = shares.map(s => {
          let expText = 'Until session ends';
          if (s.expires_at) {
            const rem = Math.max(0, Math.round(s.expires_at - now));
            if (rem <= 0) expText = 'Expired';
            else if (rem < 3600) expText = `${Math.round(rem / 60)}m remaining`;
            else expText = `${(rem / 3600).toFixed(1)}h remaining`;
          }
          const fullUrl = `${window.location.origin}/?share=${encodeURIComponent(s.token)}`;
          const safeLabel = escapeHtml(s.label || 'Shared Session');
          return `
            <div class="flex items-center justify-between p-2.5 rounded-lg bg-slate-950/60 border border-slate-800 gap-2 font-mono">
              <div class="min-w-0 flex-1">
                <div class="flex items-center gap-2">
                  <span class="font-semibold text-slate-200 truncate">${safeLabel}</span>
                  <span class="text-[10px] px-1.5 py-0.5 rounded bg-slate-800 text-slate-400">${expText}</span>
                  ${s.active_viewers > 0 ? `<span class="text-[10px] px-1.5 py-0.5 rounded bg-emerald-500/20 text-emerald-400 font-sans">${s.active_viewers} live viewer(s)</span>` : ''}
                </div>
                <div class="text-[11px] text-slate-500 truncate mt-0.5 select-all">${fullUrl}</div>
              </div>
              <div class="flex items-center gap-1.5 shrink-0">
                <button type="button" onclick="navigator.clipboard.writeText('${fullUrl}'); showToast('Share link copied!');" class="p-1 px-2 rounded bg-slate-800 hover:bg-slate-700 text-slate-300 text-[11px] transition">Copy</button>
                <button type="button" onclick="handleRevokeShare('${s.token}')" class="p-1 px-2 rounded bg-red-500/10 hover:bg-red-500/20 text-red-400 text-[11px] transition">Revoke</button>
              </div>
            </div>
          `;
        }).join('');
      } catch(e) {
        container.innerHTML = '<div class="text-slate-500 text-center py-2">Error loading share links</div>';
      }
    }

    async function handleCreateShare(e) {
      e.preventDefault();
      const labelInput = document.getElementById('share-label-input');
      const expirySelect = document.getElementById('share-expiry-select');
      const label = labelInput ? labelInput.value.trim() : '';
      const exp = expirySelect ? parseInt(expirySelect.value, 10) : 3600;

      const btn = document.getElementById('create-share-btn');
      if (btn) btn.disabled = true;

      try {
        const res = await fetch('/api/share/create', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ label, expires_in: exp })
        });
        const data = await res.json();
        if (data.success && data.share_token) {
          const fullUrl = `${window.location.origin}/?share=${encodeURIComponent(data.share_token)}`;
          const resBox = document.getElementById('new-share-result');
          const urlInput = document.getElementById('new-share-url');
          if (resBox && urlInput) {
            urlInput.value = fullUrl;
            resBox.classList.remove('hidden');
          }
          if (labelInput) labelInput.value = '';
          loadShareLinks();
          showToast('Share link generated!');
          navigator.clipboard.writeText(fullUrl).catch(() => {});
        } else {
          showToast(`Failed: ${data.error || 'Could not create link'}`);
        }
      } catch(err) {
        showToast('Network error creating share link');
      } finally {
        if (btn) btn.disabled = false;
      }
    }

    function copyShareUrl() {
      const urlInput = document.getElementById('new-share-url');
      if (!urlInput) return;
      navigator.clipboard.writeText(urlInput.value).then(() => {
        showToast('Share link copied to clipboard!');
      }).catch(() => {
        urlInput.select();
        document.execCommand('copy');
        showToast('Share link copied!');
      });
    }

    async function handleRevokeShare(token) {
      if (!confirm('Revoke this share link? Connected viewers will be disconnected immediately.')) return;
      try {
        const res = await fetch('/api/share/revoke', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ share_token: token })
        });
        const data = await res.json();
        if (data.success) {
          showToast('Share link revoked');
          loadShareLinks();
        } else {
          showToast(`Error: ${data.error || 'Failed to revoke'}`);
        }
      } catch(e) {
        showToast('Network error revoking share link');
      }
    }

    function applyReadonlyUI() {
      const roBadge = document.getElementById('readonly-badge');
      if (roBadge) roBadge.classList.remove('hidden');

      const toHide = [
        'share-btn', 'upload-btn', 'download-btn', 'logout-btn',
        'settings-btn', 'new-tab-btn', 'mobile-accessory-bar'
      ];
      toHide.forEach(id => {
        const el = document.getElementById(id);
        if (el) el.classList.add('hidden');
      });

      const ctxNewTab = document.getElementById('ctx-new-tab');
      const ctxCloseTab = document.getElementById('ctx-close-tab');
      if (ctxNewTab) ctxNewTab.classList.add('hidden');
      if (ctxCloseTab) ctxCloseTab.classList.add('hidden');
    }

    // ==================== TERMINAL FILE HOVER QUICK ACTIONS & IMAGE LIGHTBOX ====================
    let currentPreviewPath = '';
    let currentPreviewTabId = '';
    let activePreviewSeq = 0;
    let imageZoom = 1.0;
    let imagePanX = 0;
    let imagePanY = 0;
    let isPanningImage = false;
    let panStartX = 0;
    let panStartY = 0;
    let fileMenuHideTimer = null;
    let imageChipTimer = null;
    const recentDetectedImages = new Set();

    const BLOCKED_EXTENSIONS = new Set([
      'exe', 'bin', 'dll', 'so', 'dylib', 'o', 'a', 'obj', 'pyc', 'pyo', 'class', 'wasm',
      'zip', 'tar', 'gz', 'tgz', 'bz2', 'xz', '7z', 'rar', 'zst', 'iso', 'dmg', 'deb', 'rpm', 'apk', 'msi',
      'mkv', 'avi', 'mov', 'flv', 'wmv',
      'docx', 'xlsx', 'pptx'
    ]);

    const PDF_EXTENSIONS = new Set(['pdf']);

    const DB_EXTENSIONS = new Set([
      'db', 'sqlite', 'sqlite3', 'db3', 's3db', 'sl3'
    ]);

    const IMAGE_EXTENSIONS = new Set([
      'png', 'jpg', 'jpeg', 'gif', 'webp', 'svg', 'bmp', 'ico', 'tiff'
    ]);

    const VIDEO_EXTENSIONS = new Set([
      'mp4', 'webm'
    ]);

    const AUDIO_EXTENSIONS = new Set([
      'mp3', 'wav', 'ogg', 'flac', 'aac', 'm4a'
    ]);

    function formatDuration(sec) {
      if (!sec || isNaN(sec)) return '00:00';
      const s = Math.floor(sec);
      const m = Math.floor(s / 60);
      const remS = s % 60;
      const h = Math.floor(m / 60);
      const remM = m % 60;
      if (h > 0) {
        return `${h}:${remM.toString().padStart(2, '0')}:${remS.toString().padStart(2, '0')}`;
      }
      return `${remM.toString().padStart(2, '0')}:${remS.toString().padStart(2, '0')}`;
    }

    const KNOWN_SPECIAL_FILES = new Set(['dockerfile', 'makefile', 'license', 'procfile', 'gemfile']);

    function parseCandidatePath(p) {
      if (!p) return { path: '', line: null, col: null, raw: '' };
      let s = p.trim();
      s = s.replace(/^["'`]+|["'`]+$/g, '');
      s = s.replace(/["'`]/g, '');
      if (s.toLowerCase().startsWith('file://')) {
        s = s.slice(7);
        if (s.toLowerCase().startsWith('localhost/')) {
          s = s.slice(9);
        }
        try {
          s = decodeURIComponent(s);
        } catch(e) {}
      }
      if (s.includes('#')) {
        s = s.split('#')[0];
      }
      if (s.includes('?')) {
        s = s.split('?')[0];
      }
      let line = null;
      let col = null;
      const lineMatch = s.match(/:(\d+)(?::(\d+))?$/);
      if (lineMatch) {
        line = parseInt(lineMatch[1], 10);
        if (lineMatch[2]) col = parseInt(lineMatch[2], 10);
        s = s.slice(0, lineMatch.index);
      }
      if (s.length > 1 && s.endsWith('/')) {
        s = s.replace(/\/+$/, '') || '/';
      }
      return { path: s, line, col, raw: p };
    }

    function cleanCandidatePath(p) {
      return parseCandidatePath(p).path;
    }

    const cwdEntriesCache = new Map();
    const cwdEntriesInFlight = new Map();
    const cwdRefreshTimers = new Map();
    const CWD_ENTRIES_TTL = 300000;

    function clearTabPathCaches(tabId) {
      const tid = tabId || (typeof activeTabId !== 'undefined' ? activeTabId : 'default');
      cwdEntriesCache.delete(tid);
      const prefix = `${tid}:`;
      for (const k of Array.from(pathStatCache.keys())) {
        if (k.startsWith(prefix)) pathStatCache.delete(k);
      }
    }

    function scheduleCwdEntriesRefresh(tabId) {
      // CWD entries stay cached until cwd_changed arrives from the backend.
      // Keep this hook for backward compatibility without invalidating on every Enter.
      const tid = tabId || (typeof activeTabId !== 'undefined' ? activeTabId : 'default');
      if (cwdRefreshTimers.has(tid)) {
        clearTimeout(cwdRefreshTimers.get(tid));
        cwdRefreshTimers.delete(tid);
      }
    }

    async function fetchCwdEntries(tabId, forceRefresh = false) {
      const tid = tabId || (typeof activeTabId !== 'undefined' ? activeTabId : 'default');
      const cached = cwdEntriesCache.get(tid);
      if (!forceRefresh && cached && (Date.now() - cached.ts < CWD_ENTRIES_TTL)) {
        return cached.names;
      }
      if (!forceRefresh && cwdEntriesInFlight.has(tid)) {
        return cwdEntriesInFlight.get(tid);
      }
      const promise = (async () => {
        try {
          const { ok, data } = await fetchSuggestData({ tab: tabId || activeTabId || undefined });
          if (ok && data && data.success && Array.isArray(data.items)) {
            const names = new Set();
            const entries = new Map();
            const dirBase = (data.cwd || data.dir || '').replace(/\/+$/, '');
            const ts = Date.now();
            data.items.forEach(item => {
              if (!item || !item.name) return;
              names.add(item.name);
              const fullPath = dirBase ? `${dirBase}/${item.name}` : item.name;
              const statObj = {
                success: true,
                exists: true,
                is_dir: !!item.is_dir,
                is_file: !item.is_dir,
                path: fullPath,
                name: item.name,
                from_cwd_cache: true,
              };
              entries.set(item.name, statObj);
              pathStatCache.set(`${tid}:${item.name}`, { data: statObj, ts });
              if (item.is_dir) {
                pathStatCache.set(`${tid}:${item.name}/`, { data: statObj, ts });
              }
              if (fullPath !== item.name) {
                pathStatCache.set(`${tid}:${fullPath}`, { data: statObj, ts });
              }
            });
            cwdEntriesCache.set(tid, { cwd: dirBase, names, entries, ts });
            return names;
          }
        } catch (err) {
          console.debug('fetchCwdEntries error', err);
        }
        return cached ? cached.names : new Set();
      })();
      cwdEntriesInFlight.set(tid, promise);
      try {
        return await promise;
      } finally {
        cwdEntriesInFlight.delete(tid);
      }
    }

    function isPathValidCandidate(candidate, tabId) {
      if (!candidate || candidate.length < 2) return false;
      const parsed = parseCandidatePath(candidate);
      const s = parsed.path;
      if (!s) return false;
      if (s.startsWith('http://') || s.startsWith('https://') || s.startsWith('ftp://') || s.startsWith('git@')) return false;
      if (s.startsWith('-')) return false;
      if (/^[0-9.]+$/.test(s)) return false;
      if (s.includes(':') && !/^[a-zA-Z]:[/\\]/.test(s)) return false;

      const hasSlash = candidate.includes('/') || s.includes('/') || s.startsWith('~');
      const base = s.split('/').pop();
      if (hasSlash) return true;
      if (base.startsWith('.') && base.length > 2) return true;
      if (KNOWN_SPECIAL_FILES.has(base.toLowerCase())) return true;
      if (base.includes('.')) {
        const ext = base.split('.').pop().toLowerCase();
        if (/^[a-z0-9_+-]{1,12}$/.test(ext) && !/^\d+$/.test(ext)) return true;
      }

      // Check if bare candidate matches an existing file/directory in the current directory
      const tid = tabId || (typeof activeTabId !== 'undefined' ? activeTabId : 'default');
      const cached = cwdEntriesCache.get(tid);
      if (cached && cached.names && (cached.names.has(s) || cached.names.has(base))) {
        return true;
      }

      return false;
    }

    const pathStatCache = new Map();
    const pathStatInFlight = new Map();
    const PATH_STAT_TTL = 300000;

    function getCachedPathStat(path, tabId) {
      const clean = cleanCandidatePath(path);
      if (!clean) return null;
      const tid = tabId || (typeof activeTabId !== 'undefined' ? activeTabId : 'default');
      const cacheKey = `${tid}:${clean}`;
      const cached = pathStatCache.get(cacheKey);
      if (cached && (Date.now() - cached.ts < PATH_STAT_TTL)) {
        return cached.data;
      }
      const cwdEntry = cwdEntriesCache.get(tid);
      if (cwdEntry && cwdEntry.entries) {
        const bare = clean.replace(/\/+$/, '');
        if (cwdEntry.entries.has(bare)) {
          return cwdEntry.entries.get(bare);
        }
      }
      return null;
    }

    async function fetchPathStatBatch(paths, tabId) {
      const tid = tabId || (typeof activeTabId !== 'undefined' ? activeTabId : 'default');
      const now = Date.now();
      const missing = [];
      const seenMissing = new Set();
      const outMap = new Map();

      (Array.isArray(paths) ? paths : []).forEach(rawPath => {
        const clean = cleanCandidatePath(rawPath);
        if (!clean) return;
        const cacheKey = `${tid}:${clean}`;
        const cached = pathStatCache.get(cacheKey);
        if (cached && (now - cached.ts < PATH_STAT_TTL)) {
          outMap.set(clean, cached.data);
          return;
        }
        if (!seenMissing.has(clean)) {
          seenMissing.add(clean);
          missing.push(clean);
        }
      });

      if (missing.length === 0) return outMap;

      let batchResults = null;
      try {
        const tokenParam = sessionToken ? `?token=${encodeURIComponent(sessionToken)}` : '';
        const res = await fetch(`/api/stat/batch${tokenParam}`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ paths: missing, tab: tabId || activeTabId || undefined })
        });
        if (res.ok) {
          const data = await res.json();
          if (data && data.results) batchResults = data.results;
        }
      } catch (err) {
        console.debug('fetchPathStatBatch error', err);
      }

      if (batchResults && typeof batchResults === 'object') {
        const ts = Date.now();
        for (const [k, statData] of Object.entries(batchResults)) {
          const cacheKey = `${tid}:${k}`;
          pathStatCache.set(cacheKey, { data: statData, ts });
          outMap.set(k, statData);
        }
      }
      return outMap;
    }

    async function fetchPathStat(path, tabId) {
      const clean = cleanCandidatePath(path);
      if (!clean) return null;
      const tid = tabId || (typeof activeTabId !== 'undefined' ? activeTabId : 'default');
      const cacheKey = `${tid}:${clean}`;
      if (pathStatCache.has(cacheKey)) {
        const cached = pathStatCache.get(cacheKey);
        if (cached && (Date.now() - cached.ts < PATH_STAT_TTL)) {
          return cached.data;
        }
        pathStatCache.delete(cacheKey);
      }
      if (pathStatInFlight.has(cacheKey)) {
        return pathStatInFlight.get(cacheKey);
      }
      const promise = (async () => {
        try {
          const fileParam = encodeURIComponent(clean);
          const tabParam = (tabId || activeTabId) ? `tab=${encodeURIComponent(tabId || activeTabId)}` : '';
          const tokenParam = sessionToken ? `token=${encodeURIComponent(sessionToken)}` : '';
          const qs = [fileParam ? `file=${fileParam}` : '', tabParam, tokenParam].filter(Boolean).join('&');
          const res = await fetch(`/api/stat?${qs}`);
          if (res.ok) {
            const data = await res.json();
            pathStatCache.set(cacheKey, { data, ts: Date.now() });
            return data;
          }
        } catch (err) {
          console.debug('fetchPathStat error', err);
        }
        return null;
      })();
      pathStatInFlight.set(cacheKey, promise);
      try {
        return await promise;
      } finally {
        pathStatInFlight.delete(cacheKey);
      }
    }

    function getFileCategory(path) {
      const clean = cleanCandidatePath(path);
      const base = clean.split('/').pop() || clean;
      const parts = base.split('.');
      const ext = (parts.length > 1 ? parts.pop() : '').toLowerCase();

      if (IMAGE_EXTENSIONS.has(ext)) {
        return { type: 'image', ext: ext, canEdit: false, canCat: false, isImage: true, isVideo: false, isAudio: false, isHtml: false, isMarkdown: false };
      }
      if (VIDEO_EXTENSIONS.has(ext)) {
        return { type: 'video', ext: ext, canEdit: false, canCat: false, isImage: false, isVideo: true, isAudio: false, isHtml: false, isMarkdown: false, badge: 'VIDEO' };
      }
      if (AUDIO_EXTENSIONS.has(ext)) {
        return { type: 'audio', ext: ext, canEdit: false, canCat: false, isImage: false, isVideo: false, isAudio: true, isHtml: false, isMarkdown: false, isDb: false, badge: 'AUDIO' };
      }
      if (PDF_EXTENSIONS.has(ext)) {
        return { type: 'pdf', ext: ext, canEdit: false, canCat: false, isImage: false, isVideo: false, isAudio: false, isHtml: false, isMarkdown: false, isDb: false, isPdf: true, badge: 'PDF' };
      }
      if (DB_EXTENSIONS.has(ext)) {
        return { type: 'db', ext: ext, canEdit: false, canCat: false, isImage: false, isVideo: false, isAudio: false, isHtml: false, isMarkdown: false, isDb: true, badge: 'DATABASE' };
      }
      if (BLOCKED_EXTENSIONS.has(ext)) {
        let badge = 'BINARY';
        if (['zip', 'tar', 'gz', 'tgz', 'bz2', 'xz', '7z', 'rar', 'zst', 'iso', 'dmg', 'deb', 'rpm', 'apk', 'msi'].includes(ext)) badge = 'ARCHIVE';
        else if (['mkv', 'avi', 'mov', 'flv', 'wmv'].includes(ext)) badge = 'VIDEO';
        return { type: 'blocked', ext: ext, badge: badge, canEdit: false, canCat: false, isImage: false, isVideo: false, isAudio: false, isHtml: false, isMarkdown: false, isDb: false };
      }
      const isHtml = ['html', 'htm', 'xhtml'].includes(ext);
      const isMarkdown = ['md', 'markdown'].includes(ext);
      let badge = undefined;
      if (isHtml) badge = 'HTML';
      else if (isMarkdown) badge = 'MARKDOWN';
      return { type: 'text', ext: ext, canEdit: true, canCat: true, isImage: false, isVideo: false, isAudio: false, isHtml: isHtml, isMarkdown: isMarkdown, isDb: false, badge: badge };
    }

    function quoteShellArg(arg) {
      if (!arg) return '""';
      const escDouble = (s) => s.replace(/([\\"$`!])/g, '\\$1');
      if (arg === '~') return '~';
      if (arg.startsWith('~/')) {
        return '~/"' + escDouble(arg.slice(2)) + '"';
      }
      return '"' + escDouble(arg) + '"';
    }

    const SHELL_NAMES = new Set(['bash', 'sh', 'zsh', 'fish', 'dash', 'ash']);

    function applyServerTabTitle(tab, serverTitle) {
      if (!tab || !serverTitle) return false;
      if (tab.lockedTitle) {
        if (SHELL_NAMES.has(serverTitle)) {
          if (tab.commandRunning) {
            tab.lockedTitle = null;
            tab.commandRunning = false;
            tab.awaitingCommandStart = false;
          } else {
            return false;
          }
        } else {
          tab.commandRunning = true;
          tab.awaitingCommandStart = false;
          if (tab.title !== tab.lockedTitle) {
            tab.title = tab.lockedTitle;
            return true;
          }
          return false;
        }
      }
      if (tab.title !== serverTitle) {
        tab.title = serverTitle;
        return true;
      }
      return false;
    }

    function openTabWithCommand(title, command) {
      if (window.IS_READONLY) {
        showToast('Cannot run command in read-only mode');
        return;
      }
      const newTab = createNewTab(title, null, true);
      if (!newTab) return;
      if (title) {
        newTab.lockedTitle = title;
        newTab.awaitingCommandStart = true;
        newTab.commandRunning = false;
      }

      let executed = false;
      const sendCmd = () => {
        if (executed) return;
        if (newTab.socket && newTab.socket.readyState === WebSocket.OPEN) {
          executed = true;
          newTab.socket.send(new TextEncoder().encode(command + '\r'));
        } else {
          setTimeout(sendCmd, 80);
        }
      };

      setTimeout(sendCmd, 350);
    }

    function buildImageUrl(path, tabId, isDownload = false) {
      const endpoint = isDownload ? '/api/download' : '/api/preview';
      const fileParam = `file=${encodeURIComponent(path)}`;
      const tabParam = (tabId || activeTabId) ? `tab=${encodeURIComponent(tabId || activeTabId)}` : '';
      const tokenParam = sessionToken ? `token=${encodeURIComponent(sessionToken)}` : '';
      const qs = [fileParam, tabParam, tokenParam].filter(Boolean).join('&');
      return `${endpoint}?${qs}`;
    }

    function registerFileLinkProvider(term, tabId) {
      if (!term || typeof term.registerLinkProvider !== 'function') return;

      term.registerLinkProvider({
        async provideLinks(bufferLineNumber, callback) {
          const line = term.buffer.active.getLine(bufferLineNumber - 1);
          if (!line) {
            callback(undefined);
            return;
          }
          const lineText = line.translateToString(true);
          if (!lineText) {
            callback(undefined);
            return;
          }

          // Ensure CWD entries are discovered once per directory (invalidated on cwd_changed)
          const tid = tabId || activeTabId || 'default';
          if (!cwdEntriesCache.has(tid)) {
            await fetchCwdEntries(tid);
          }

          const rawRegex = /(?:^|[\s"'`(\[<])((?:file:\/\/(?:localhost)?\/|[~.A-Za-z0-9_-]*\/)?(?:[A-Za-z0-9_.~%+-]+\/)*[A-Za-z0-9_.~%+-]+(?:\.[A-Za-z0-9_+-]+)?\/?(?::\d+(?::\d+)?)?)(?=[\s"'`()\[\]<>{},;:!?.#]|$)/gi;
          const validLinks = [];
          let match;

          while ((match = rawRegex.exec(lineText)) !== null) {
            const fullMatch = match[0];
            const candidate = match[1];
            if (!isPathValidCandidate(candidate, tabId)) continue;

            const startOffset = match.index + fullMatch.indexOf(candidate);
            const endOffset = startOffset + candidate.length;
            const pInfo = parseCandidatePath(candidate);
            const clean = pInfo.path;
            const targetLine = pInfo.line;
            const cachedStat = getCachedPathStat(clean, tabId);
            if (cachedStat && cachedStat.exists === false) {
              continue;
            }

            let hoverSeq = 0;
            validLinks.push({
              range: {
                start: { x: startOffset + 1, y: bufferLineNumber },
                end: { x: endOffset, y: bufferLineNumber }
              },
              text: candidate,
              activate: async (e, text) => {
                const innerParsed = parseCandidatePath(text);
                const targetClean = innerParsed.path;
                const innerLine = innerParsed.line || targetLine;
                let targetStat = getCachedPathStat(targetClean, tabId);
                if (!targetStat || targetStat.from_cwd_cache) {
                  targetStat = await fetchPathStat(targetClean, tabId) || targetStat;
                }
                if (!targetStat || targetStat.exists === false) {
                  return;
                }
                if (targetStat.is_dir) {
                  openFolderInModal(targetStat.path || targetClean, tabId);
                  return;
                }
                const cat = getFileCategory(targetClean);
                if (cat.isImage || cat.isVideo || cat.isAudio) {
                  openImagePreviewModal(targetClean, tabId);
                } else if (cat.isDb) {
                  openDatabaseModal(targetStat.path || targetClean, tabId);
                } else if (cat.isPdf) {
                  openPdfModal(targetStat.path || targetClean, tabId);
                } else if ((cat.canCat || (targetStat.is_text && !targetStat.is_binary)) && cat.type !== 'blocked') {
                  openFileContentModal(targetStat.path || targetClean, tabId, targetStat, (cat.isHtml || cat.isMarkdown) ? 'preview' : 'code', null, innerLine);
                } else {
                  showFileHoverMenu(e, text, tabId, targetStat, innerLine);
                }
              },
              hover: async (e, text) => {
                const mySeq = ++hoverSeq;
                const innerParsed = parseCandidatePath(text);
                const targetClean = innerParsed.path;
                const innerLine = innerParsed.line || targetLine;
                let stat = getCachedPathStat(targetClean, tabId);
                if (!stat) {
                  stat = await fetchPathStat(targetClean, tabId);
                }
                if (mySeq !== hoverSeq || !stat || stat.exists === false) {
                  return;
                }
                showFileHoverMenu(e, text, tabId, stat, innerLine);
              },
              leave: () => {
                hoverSeq++;
                hideFileHoverMenu();
              }
            });
          }

          validLinks.sort((a, b) => a.range.start.x - b.range.start.x);
          callback(validLinks.length > 0 ? validLinks : undefined);
        }
      });
    }

    const registerImageLinkProvider = registerFileLinkProvider;

    function showFileHoverMenu(event, rawPath, tabId, prefetchedStat, targetLine = null) {
      clearTimeout(fileMenuHideTimer);
      const menu = document.getElementById('file-hover-menu');
      if (!menu) return;

      const pInfo = parseCandidatePath(rawPath);
      const path = pInfo.path;
      const line = targetLine || pInfo.line;
      const fileName = path.split('/').pop() || path;
      const cat = getFileCategory(path);

      const nameEl = document.getElementById('file-hover-name');
      const pathEl = document.getElementById('file-hover-path');
      const iconEl = document.getElementById('file-hover-icon');
      const thumbEl = document.getElementById('file-hover-thumb');
      const badgeEl = document.getElementById('file-hover-badge');
      const btnCat = document.getElementById('file-hover-btn-cat');
      const btnCatText = document.getElementById('file-hover-btn-cat-text');
      const btnEdit = document.getElementById('file-hover-btn-edit');
      const btnDir = document.getElementById('file-hover-btn-dir');
      const btnImg = document.getElementById('file-hover-btn-img');
      const btnCopy = document.getElementById('file-hover-btn-copy');
      const btnDl = document.getElementById('file-hover-btn-dl');

      if (nameEl) nameEl.textContent = line ? `${fileName}:${line}` : fileName;
      if (pathEl) pathEl.textContent = line ? `${path}:${line}` : path;
      if (btnDir) btnDir.classList.add('hidden');

      // Icon & thumbnail
      if (cat.isImage) {
        if (iconEl) iconEl.classList.add('hidden');
        if (thumbEl) {
          thumbEl.src = buildImageUrl(path, tabId);
          thumbEl.classList.remove('hidden');
        }
      } else {
        if (thumbEl) { thumbEl.classList.add('hidden'); thumbEl.src = ''; }
        if (iconEl) {
          iconEl.classList.remove('hidden');
          if (cat.badge === 'ARCHIVE') iconEl.textContent = '📦';
          else if (cat.badge === 'VIDEO') iconEl.textContent = '🎬';
          else if (cat.badge === 'AUDIO') iconEl.textContent = '🎵';
          else if (cat.badge === 'DATABASE') iconEl.textContent = '🗄️';
          else if (cat.badge === 'PDF') iconEl.textContent = '📕';
          else if (cat.badge === 'BINARY') iconEl.textContent = '⚙️';
          else if (cat.isHtml) iconEl.textContent = '🌐';
          else iconEl.textContent = '📄';
        }
      }

      // Badge
      if (badgeEl) {
        if (line) {
          badgeEl.textContent = `L${line}`;
          badgeEl.classList.remove('hidden');
        } else if (cat.badge) {
          badgeEl.textContent = cat.badge;
          badgeEl.classList.remove('hidden');
        } else {
          badgeEl.classList.add('hidden');
        }
      }

      // View File / Explore DB (in-tab modal)
      if (btnCat) {
        if (cat.canCat || cat.isDb || cat.isPdf) {
          btnCat.classList.remove('hidden');
          const previewLabel = cat.isDb ? 'Explore DB' : (cat.isPdf ? 'View PDF' : (cat.isHtml ? 'Preview HTML' : (cat.isMarkdown ? 'Preview Markdown' : (line ? `Jump to L${line}` : 'View File'))));
          if (btnCatText) btnCatText.textContent = previewLabel;
          btnCat.title = cat.isDb ? 'Explore SQLite database tables and run queries' : (cat.isPdf ? 'View PDF document in modal' : ((cat.isHtml || cat.isMarkdown) ? `Preview rendered ${cat.isMarkdown ? 'Markdown' : 'HTML'} or view code` : (line ? `Jump to line ${line} in modal` : 'View file content in modal')));
          btnCat.onclick = (e) => {
            e.stopPropagation();
            hideFileHoverMenu();
            if (cat.isDb) {
              openDatabaseModal(path, tabId);
            } else if (cat.isPdf) {
              openPdfModal(path, tabId);
            } else {
              openFileContentModal(path, tabId, null, (cat.isHtml || cat.isMarkdown) ? 'preview' : 'code', null, line);
            }
          };
        } else {
          btnCat.classList.add('hidden');
        }
      }

      // Edit (nano)
      if (btnEdit) {
        if (cat.canEdit && !cat.isDb) {
          btnEdit.classList.remove('hidden');
          btnEdit.onclick = (e) => {
            e.stopPropagation();
            hideFileHoverMenu();
            const nanoCmd = line ? `nano +${line} ${quoteShellArg(path)}` : `nano ${quoteShellArg(path)}`;
            openTabWithCommand(`edit ${fileName}${line ? `:${line}` : ''}`, nanoCmd);
          };
        } else {
          btnEdit.classList.add('hidden');
        }
      }

      // View Image / Preview Video / Play Audio (for media)
      if (btnImg) {
        if (cat.isImage || cat.isVideo || cat.isAudio) {
          btnImg.classList.remove('hidden');
          const iconSpan = btnImg.querySelector('span:first-child');
          const textSpan = btnImg.querySelector('span:last-child');
          if (iconSpan) iconSpan.textContent = cat.isAudio ? '🎵' : (cat.isVideo ? '🎬' : '🖼️');
          if (textSpan) textSpan.textContent = cat.isAudio ? 'Play Audio' : (cat.isVideo ? 'Preview Video' : 'View Image');
          btnImg.title = cat.isAudio ? 'Play audio track' : (cat.isVideo ? 'Preview MP4 video' : 'Preview image in Lightbox viewer');
          btnImg.onclick = (e) => {
            e.stopPropagation();
            hideFileHoverMenu();
            openImagePreviewModal(path, tabId);
          };
        } else {
          btnImg.classList.add('hidden');
        }
      }

      // Copy Path
      if (btnCopy) {
        btnCopy.onclick = (e) => {
          e.stopPropagation();
          hideFileHoverMenu();
          navigator.clipboard.writeText(path).then(() => {
            showToast('Path copied to clipboard!');
          }).catch(() => {
            showToast(path);
          });
        };
      }

      // Download
      if (btnDl) {
        btnDl.onclick = (e) => {
          e.stopPropagation();
          hideFileHoverMenu();
          const dlUrl = buildImageUrl(path, tabId, true);
          const a = document.createElement('a');
          a.href = dlUrl;
          document.body.appendChild(a);
          a.click();
          document.body.removeChild(a);
          showToast(`Downloading ${fileName}...`);
        };
      }

      // Position
      const posX = Math.min(event.clientX + 10, window.innerWidth - 340);
      let posY = event.clientY + 14;
      if (posY + 140 > window.innerHeight) {
        posY = Math.max(10, event.clientY - 95);
      }
      menu.style.left = `${posX}px`;
      menu.style.top = `${posY}px`;
      menu.classList.remove('hidden');

      menu.onmouseenter = () => clearTimeout(fileMenuHideTimer);
      menu.onmouseleave = () => {
        fileMenuHideTimer = setTimeout(hideFileHoverMenu, 250);
      };

      function applyStat(stat) {
        if (!stat || menu.classList.contains('hidden')) return;
        if (stat.exists === false) {
          hideFileHoverMenu();
          return;
        }

        if (stat.is_dir) {
          if (nameEl) nameEl.textContent = (stat.name || fileName) + '/';
          if (pathEl) pathEl.textContent = stat.path || path;
          if (iconEl) {
            iconEl.classList.remove('hidden');
            iconEl.textContent = '📁';
          }
          if (thumbEl) thumbEl.classList.add('hidden');
          if (badgeEl) {
            badgeEl.textContent = 'DIR';
            badgeEl.classList.remove('hidden');
          }
          if (btnCat) btnCat.classList.add('hidden');
          if (btnEdit) btnEdit.classList.add('hidden');
          if (btnImg) btnImg.classList.add('hidden');
          if (btnDir) {
            btnDir.classList.remove('hidden');
            btnDir.onclick = (e) => {
              e.stopPropagation();
              hideFileHoverMenu();
              openFolderInModal(stat.path || path, tabId);
            };
          }
        } else if (stat.is_file) {
          if (btnDir) btnDir.classList.add('hidden');
          if (!cat.isImage && !cat.badge && stat.is_text && !stat.is_binary && cat.type !== 'blocked') {
            if (btnCat) {
              btnCat.classList.remove('hidden');
              if (btnCatText) btnCatText.textContent = line ? `Jump to L${line}` : 'View File';
              btnCat.title = line ? `Jump to line ${line} in modal` : `View file content in modal${stat.lines !== null ? ` (${stat.lines} lines)` : ''}`;
              btnCat.onclick = (e) => {
                e.stopPropagation();
                hideFileHoverMenu();
                openFileContentModal(stat.path || path, tabId, stat, null, null, line);
              };
            }
            if (badgeEl) {
              badgeEl.textContent = line ? `L${line}` : (stat.lines !== null ? `${stat.lines}L` : '');
              if (badgeEl.textContent) badgeEl.classList.remove('hidden');
            }
          } else if (stat.is_binary && badgeEl && !cat.badge) {
            badgeEl.textContent = 'BINARY';
            badgeEl.classList.remove('hidden');
            if (btnCat) btnCat.classList.add('hidden');
          }
        }
      }

      if (prefetchedStat) {
        applyStat(prefetchedStat);
      } else {
        fetchPathStat(path, tabId).then(applyStat).catch(() => {});
      }
    }

    function hideFileHoverMenu() {
      fileMenuHideTimer = setTimeout(() => {
        const menu = document.getElementById('file-hover-menu');
        if (menu) menu.classList.add('hidden');
      }, 150);
    }

    let currentModalFilePath = '';
    let currentModalFileTabId = '';
    let currentModalFileContent = '';
    let currentModalFileMode = 'code';
    let currentModalFileType = 'text';
    let currentModalDirPath = '';
    let currentModalIsDir = false;
    let modalParentDirPath = null;
    let mediaModalParentDirPath = null;
    let modalNavStack = [];
    let isRestoringModalHistory = false;
    let previewEnhanceSeq = 0;
    let fileRefsStripCollapsed = true;
    let hideImageHeaders = (() => {
      try {
        return localStorage.getItem('fire_ssh_hide_image_headers') === 'true';
      } catch (_) {
        return false;
      }
    })();
    let showImagesInPreview = (() => {
      try {
        return localStorage.getItem('fire_ssh_show_images_preview') !== 'false';
      } catch (_) {
        return true;
      }
    })();

    function parseGitHubAlerts(html) {
      if (!html) return '';
      const alertTypes = {
        NOTE: { label: 'Note', icon: 'ℹ️', cls: 'markdown-alert-note' },
        TIP: { label: 'Tip', icon: '💡', cls: 'markdown-alert-tip' },
        IMPORTANT: { label: 'Important', icon: '🟣', cls: 'markdown-alert-important' },
        WARNING: { label: 'Warning', icon: '⚠️', cls: 'markdown-alert-warning' },
        CAUTION: { label: 'Caution', icon: '🛑', cls: 'markdown-alert-caution' }
      };

      return html.replace(/<blockquote>\s*<p>\s*\[!(NOTE|TIP|IMPORTANT|WARNING|CAUTION)\](?:\s*<br\s*\/?>)?([\s\S]*?)<\/p>\s*<\/blockquote>/gi, (match, type, content) => {
        const t = alertTypes[type.toUpperCase()] || alertTypes.NOTE;
        return `<div class="markdown-alert ${t.cls}"><div class="markdown-alert-title"><span>${t.icon}</span> ${t.label}</div><div class="markdown-alert-content">${content.trim()}</div></div>`;
      });
    }

    function renderMarkdownFallback(md) {
      if (!md) return '';
      let text = md.replace(/\r\n/g, '\n');

      // Preserve fenced code blocks
      const codeBlocks = [];
      text = text.replace(/```([a-zA-Z0-9_-]*)\n([\s\S]*?)```/g, (m, lang, code) => {
        const escaped = code.replace(/\n$/, '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
        const placeholder = `\x00CODEBLOCK_${codeBlocks.length}\x00`;
        codeBlocks.push(`<pre><code class="language-${lang}">${escaped}</code></pre>`);
        return placeholder;
      });

      // Escape remaining html
      text = text.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');

      // Blockquotes: match lines starting with &gt;
      text = text.replace(/(?:^&gt;[ \t]?.*(?:\n|$))+/gm, (block) => {
        const inner = block.split('\n')
          .map(l => l.replace(/^&gt;[ \t]?/, ''))
          .filter(l => l.length > 0)
          .join('<br>');
        return `<blockquote><p>${inner}</p></blockquote>\n`;
      });

      // Headers
      text = text.replace(/^###### (.*$)/gm, '<h6>$1</h6>')
                 .replace(/^##### (.*$)/gm, '<h5>$1</h5>')
                 .replace(/^#### (.*$)/gm, '<h4>$1</h4>')
                 .replace(/^### (.*$)/gm, '<h3>$1</h3>')
                 .replace(/^## (.*$)/gm, '<h2>$1</h2>')
                 .replace(/^# (.*$)/gm, '<h1>$1</h1>');

      // Inline styles
      text = text.replace(/\*\*\*(.*?)\*\*\*/g, '<strong><em>$1</em></strong>')
                 .replace(/\*\*(.*?)\*\*/g, '<strong>$1</strong>')
                 .replace(/\*(.*?)\*/g, '<em>$1</em>')
                 .replace(/~~(.*?)~~/g, '<del>$1</del>')
                 .replace(/`([^`]+)`/g, '<code>$1</code>');

      // Images (must run before Links)
      text = text.replace(/!\[([^\]]*)\]\(([^)]+)\)/g, '<img src="$2" alt="$1" />');

      // Links
      text = text.replace(/\[([^\]]+)\]\(([^)]+)\)/g, '<a href="$2" target="_blank" rel="noopener">$1</a>');

      // Task lists
      text = text.replace(/^\s*-\s*\[ \]\s*(.*$)/gm, '<li class="task-list-item"><input type="checkbox" disabled /> $1</li>')
                 .replace(/^\s*-\s*\[x\]\s*(.*$)/gm, '<li class="task-list-item"><input type="checkbox" checked disabled /> $1</li>');

      // Lists
      text = text.replace(/^\s*-\s*(.*$)/gm, '<li>$1</li>');

      // Paragraphs
      text = text.replace(/\n\n+/g, '</p><p>');

      // Restore code blocks
      codeBlocks.forEach((cb, idx) => {
        text = text.replace(`\x00CODEBLOCK_${idx}\x00`, cb);
      });

      return `<p>${text}</p>`;
    }

    function getLanguageFromPath(filePath) {
      if (!filePath) return null;
      const clean = filePath.split('?')[0].split('#')[0].replace(/\\/g, '/');
      const fileName = clean.split('/').filter(Boolean).pop() || clean;
      const lower = fileName.toLowerCase();

      // Special filenames
      if (lower === 'dockerfile') return 'dockerfile';
      if (lower === 'makefile') return 'makefile';
      if (lower === 'cmakelists.txt') return 'cmake';
      if (['.bashrc', '.zshrc', '.bash_profile', '.profile'].includes(lower)) return 'bash';
      if (lower.startsWith('.env')) return 'ini';

      const dotIdx = lower.lastIndexOf('.');
      if (dotIdx === -1 || dotIdx === lower.length - 1) return null;
      const ext = lower.slice(dotIdx + 1);

      const map = {
        py: 'python',
        pyw: 'python',
        wsgi: 'python',
        js: 'javascript',
        mjs: 'javascript',
        cjs: 'javascript',
        jsx: 'javascript',
        ts: 'typescript',
        mts: 'typescript',
        cts: 'typescript',
        tsx: 'typescript',
        json: 'json',
        jsonc: 'json',
        json5: 'json',
        sh: 'bash',
        bash: 'bash',
        zsh: 'bash',
        fish: 'bash',
        yaml: 'yaml',
        yml: 'yaml',
        html: 'xml',
        htm: 'xml',
        xml: 'xml',
        svg: 'xml',
        css: 'css',
        scss: 'scss',
        less: 'less',
        c: 'c',
        h: 'c',
        cpp: 'cpp',
        cc: 'cpp',
        cxx: 'cpp',
        hpp: 'cpp',
        rs: 'rust',
        go: 'go',
        sql: 'sql',
        md: 'markdown',
        markdown: 'markdown',
        toml: 'ini',
        ini: 'ini',
        conf: 'ini',
        cfg: 'ini',
        java: 'java',
        php: 'php',
        rb: 'ruby',
        swift: 'swift',
        kt: 'kotlin',
        dart: 'dart',
        lua: 'lua'
      };

      return map[ext] || null;
    }

    function getLanguageLabel(lang, filePath) {
      const labels = {
        python: 'Python',
        javascript: 'JavaScript (Node.js)',
        typescript: 'TypeScript',
        json: 'JSON',
        bash: 'Shell / Bash',
        yaml: 'YAML',
        xml: 'HTML / XML',
        css: 'CSS',
        scss: 'SCSS',
        c: 'C',
        cpp: 'C++',
        rust: 'Rust',
        go: 'Go',
        sql: 'SQL',
        markdown: 'Markdown',
        dockerfile: 'Dockerfile',
        makefile: 'Makefile',
        ini: 'Config / INI'
      };
      if (lang && labels[lang]) return labels[lang];
      if (filePath) {
        const clean = filePath.split('?')[0].split('#')[0];
        const ext = clean.split('.').pop();
        if (ext && ext !== clean) return ext.toUpperCase();
      }
      return 'Plain Text';
    }

    function sanitizeMarkdownHtml(rawHtml) {
      if (!rawHtml) return '';
      if (typeof DOMParser === 'undefined') {
        return rawHtml.replace(/<script\b[^<]*(?:(?!<\/script>)<[^<]*)*<\/script>/gi, '');
      }
      try {
        const doc = new DOMParser().parseFromString(rawHtml, 'text/html');
        const blockedTags = new Set(['script', 'iframe', 'object', 'embed', 'style', 'link', 'meta', 'base', 'form', 'svg', 'math']);
        const walk = (node) => {
          const children = Array.from(node.childNodes);
          for (const child of children) {
            if (child.nodeType === 1) {
              const tag = child.tagName.toLowerCase();
              if (blockedTags.has(tag)) {
                child.remove();
                continue;
              }
              for (const attr of Array.from(child.attributes)) {
                const name = attr.name.toLowerCase();
                const val = (attr.value || '').trim();
                if (name.startsWith('on') || name === 'srcdoc') {
                  child.removeAttribute(attr.name);
                } else if (['href', 'src', 'action', 'formaction', 'xlink:href'].includes(name)) {
                  const normalized = val.replace(/[\s\x00-\x1f]+/g, '').toLowerCase();
                  if (normalized.startsWith('javascript:') || normalized.startsWith('vbscript:') || normalized.startsWith('data:text/html')) {
                    child.removeAttribute(attr.name);
                  }
                }
              }
              walk(child);
            }
          }
        };
        walk(doc.body);
        return doc.body.innerHTML;
      } catch (_) {
        return rawHtml.replace(/<script\b[^<]*(?:(?!<\/script>)<[^<]*)*<\/script>/gi, '');
      }
    }

    function renderMarkdownContent(md) {
      if (!md) return '';
      let rendered = '';
      if (typeof marked !== 'undefined' && typeof marked.parse === 'function') {
        try {
          if (typeof hljs !== 'undefined' && !window._markedHljsConfigured) {
            window._markedHljsConfigured = true;
            marked.use({
              renderer: {
                code(codeOrToken, langArg) {
                  const rawCode = (codeOrToken && typeof codeOrToken === 'object') ? (codeOrToken.text || '') : String(codeOrToken || '');
                  const rawLangStr = (codeOrToken && typeof codeOrToken === 'object') ? (codeOrToken.lang || '') : String(langArg || '');
                  const rawLang = rawLangStr.trim().split(/\s+/)[0].toLowerCase();
                  if (rawLang === 'mermaid' || rawLang === 'mmd') {
                    const escapedMermaid = rawCode.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
                    return `<pre><code class="language-mermaid">${escapedMermaid}</code></pre>`;
                  }
                  const language = (rawLang && hljs.getLanguage(rawLang)) ? rawLang : null;
                  let highlighted = rawCode;
                  try {
                    highlighted = language ? hljs.highlight(rawCode, { language, ignoreIllegals: true }).value : (hljs.highlightAuto(rawCode).value || rawCode);
                  } catch (_) {
                    highlighted = rawCode.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
                  }
                  return `<pre><code class="hljs ${language ? `language-${language}` : ''}">${highlighted}</code></pre>`;
                }
              }
            });
          }
          rendered = marked.parse(md, { gfm: true, breaks: true });
        } catch(e) {
          console.debug('marked.parse error, using fallback', e);
          rendered = renderMarkdownFallback(md);
        }
      } else {
        rendered = renderMarkdownFallback(md);
      }
      return sanitizeMarkdownHtml(parseGitHubAlerts(rendered));
    }

    function normalizePosixPath(p) {
      if (!p) return '';
      const isAbs = p.startsWith('/');
      const parts = p.split('/');
      const stack = [];
      for (const part of parts) {
        if (!part || part === '.') continue;
        if (part === '..') {
          if (stack.length > 0 && stack[stack.length - 1] !== '..') {
            stack.pop();
          } else if (!isAbs) {
            stack.push('..');
          }
        } else {
          stack.push(part);
        }
      }
      return (isAbs ? '/' : '') + stack.join('/');
    }

    function resolvePreviewPath(rawRef, baseFilePath) {
      const raw = String(rawRef || '').trim();
      if (!raw) return { path: '', line: null, isExternal: false, isAnchor: false, isUnsafe: false, raw };
      if (raw.startsWith('#')) {
        return { path: '', line: null, isExternal: false, isAnchor: true, isUnsafe: false, raw };
      }
      const lower = raw.replace(/[\s\x00-\x1f]+/g, '').toLowerCase();
      if (lower.startsWith('javascript:') || lower.startsWith('vbscript:') || lower.startsWith('data:text/html')) {
        return { path: '', line: null, isExternal: false, isAnchor: false, isUnsafe: true, raw };
      }
      if (/^(https?:|mailto:|tel:|data:|blob:)/i.test(raw)) {
        return { path: raw, line: null, isExternal: true, isAnchor: false, isUnsafe: false, raw };
      }

      let line = null;
      let s = raw;
      if (s.toLowerCase().startsWith('file://localhost/')) {
        s = '/' + s.slice(17);
      } else if (s.toLowerCase().startsWith('file://')) {
        s = s.slice(7);
      }

      const hashIdx = s.indexOf('#');
      if (hashIdx !== -1) {
        const frag = s.slice(hashIdx + 1);
        const lm = frag.match(/^L(\d+)/i);
        if (lm) line = parseInt(lm[1], 10);
        s = s.slice(0, hashIdx);
      }
      const qIdx = s.indexOf('?');
      if (qIdx !== -1) {
        s = s.slice(0, qIdx);
      }
      try {
        s = decodeURIComponent(s);
      } catch (_) {}

      const colonLineMatch = s.match(/:(\d+)(?::(\d+))?$/);
      if (colonLineMatch && !/^[a-zA-Z]:[/\\]/.test(s)) {
        if (!line) line = parseInt(colonLineMatch[1], 10);
        s = s.slice(0, colonLineMatch.index);
      }

      if (s.length > 1 && s.endsWith('/')) {
        s = s.replace(/\/+$/, '') || '/';
      }
      if (!s) {
        return { path: '', line, isExternal: false, isAnchor: false, isUnsafe: false, raw };
      }

      if (s.startsWith('~')) {
        return { path: s, line, isExternal: false, isAnchor: false, isUnsafe: false, raw };
      }
      if (s.startsWith('/')) {
        return { path: normalizePosixPath(s) || '/', line, isExternal: false, isAnchor: false, isUnsafe: false, raw };
      }

      const cleanBase = cleanCandidatePath(baseFilePath || '');
      const baseDir = cleanBase.includes('/') ? (cleanBase.substring(0, cleanBase.lastIndexOf('/')) || '/') : '';
      const joined = baseDir ? (baseDir === '/' ? `/${s}` : `${baseDir}/${s}`) : s;
      return {
        path: joined.startsWith('/') ? (normalizePosixPath(joined) || '/') : joined,
        line,
        isExternal: false,
        isAnchor: false,
        isUnsafe: false,
        raw
      };
    }

    function updateHideImageHeadersUI() {
      const modal = document.getElementById('file-content-modal');
      if (modal) {
        modal.classList.toggle('hide-image-headers', !!hideImageHeaders);
      }
      const btn = document.getElementById('file-modal-hide-headers-btn');
      const label = document.getElementById('file-modal-hide-headers-label');
      if (!btn) return;
      btn.setAttribute('aria-pressed', hideImageHeaders ? 'true' : 'false');
      if (hideImageHeaders) {
        btn.className = 'px-2.5 py-1.5 bg-amber-500/20 hover:bg-amber-500/30 border border-amber-500/40 rounded-xl text-xs text-amber-300 transition flex items-center gap-1 font-mono cursor-pointer';
        if (label) label.textContent = 'Headers: Hidden';
      } else {
        btn.className = 'px-2.5 py-1.5 bg-slate-900 hover:bg-slate-800 border border-slate-700 rounded-xl text-xs text-slate-400 hover:text-white transition flex items-center gap-1 font-mono cursor-pointer';
        if (label) label.textContent = 'Hide Headers';
      }
    }

    function toggleHideImageHeaders() {
      hideImageHeaders = !hideImageHeaders;
      try {
        localStorage.setItem('fire_ssh_hide_image_headers', hideImageHeaders ? 'true' : 'false');
      } catch (_) {}
      updateHideImageHeadersUI();
      showToast(hideImageHeaders ? 'Image headers hidden' : 'Image headers shown');
    }

    function updateShowImagesButtonUI() {
      const btn = document.getElementById('file-modal-show-images-btn');
      const label = document.getElementById('file-modal-show-images-label');
      if (!btn) return;
      btn.setAttribute('aria-pressed', showImagesInPreview ? 'true' : 'false');
      if (showImagesInPreview) {
        btn.className = 'px-2.5 py-1.5 bg-sky-500/20 hover:bg-sky-500/30 border border-sky-500/40 rounded-xl text-xs text-sky-300 transition flex items-center gap-1 font-mono cursor-pointer';
        if (label) label.textContent = 'Show Images: ON';
      } else {
        btn.className = 'px-2.5 py-1.5 bg-slate-900 hover:bg-slate-800 border border-slate-700 rounded-xl text-xs text-slate-400 hover:text-white transition flex items-center gap-1 font-mono cursor-pointer';
        if (label) label.textContent = 'Show Images: OFF';
      }
    }

    function setEmbeddedImageCardExpanded(card, expanded) {
      if (!card) return;
      const body = card.querySelector('.md-embedded-image-body');
      const img = card.querySelector('img[data-preview-src]');
      const toggleBtn = card.querySelector('.md-img-toggle-btn');
      card.dataset.expanded = expanded ? '1' : '0';
      if (expanded) {
        if (img && !img.getAttribute('src') && img.dataset.previewSrc) {
          img.setAttribute('src', img.dataset.previewSrc);
        }
        if (body) body.classList.remove('hidden');
        if (toggleBtn) toggleBtn.textContent = '▾ Hide';
      } else {
        if (body) body.classList.add('hidden');
        if (toggleBtn) toggleBtn.textContent = '▸ Expand';
      }
    }

    function togglePreviewShowImages() {
      showImagesInPreview = !showImagesInPreview;
      try {
        localStorage.setItem('fire_ssh_show_images_preview', showImagesInPreview ? 'true' : 'false');
      } catch (_) {}
      updateShowImagesButtonUI();
      document.querySelectorAll('.md-embedded-image-card').forEach(card => {
        setEmbeddedImageCardExpanded(card, showImagesInPreview);
      });
      if (currentModalFileType === 'html' && currentModalFileMode === 'preview') {
        const previewFrame = document.getElementById('file-modal-preview-frame');
        if (previewFrame && currentModalFileContent) {
          previewFrame.removeAttribute('srcdoc');
          previewFrame.srcdoc = rewriteHtmlPreviewContent(currentModalFileContent, currentModalFilePath, currentModalFileTabId);
        }
      }
      showToast(showImagesInPreview ? 'Inline image previews enabled' : 'Inline image previews collapsed');
    }

    let pendingCodeRefsRender = null;

    function renderPendingCodeRefsBody() {
      const bodyEl = document.getElementById('file-modal-refs-body');
      if (!bodyEl || !pendingCodeRefsRender) return;
      const { verifiedList, tabId } = pendingCodeRefsRender;
      pendingCodeRefsRender = null;
      bodyEl.innerHTML = '';

      verifiedList.forEach(item => {
        const cat = getFileCategory(item.path);
        const icon = getCategoryIcon(cat, item.stat);
        if (cat.isImage) {
          const card = buildEmbeddedImageCard(item.path, buildImageUrl(item.path, tabId), item.path.split('/').pop() || item.path, item.raw, tabId, false);
          bodyEl.appendChild(card);
        } else {
          const rowWrap = document.createElement('div');
          rowWrap.className = 'flex flex-col gap-1';

          const row = document.createElement('div');
          row.className = 'flex items-center justify-between gap-2 px-2.5 py-1.5 rounded-lg bg-slate-950/80 border border-slate-800/80 hover:border-slate-700 text-xs font-mono';

          const left = document.createElement('div');
          left.className = 'flex items-center gap-2 min-w-0 truncate';
          const ic = document.createElement('span');
          ic.textContent = icon;
          const linkBtn = document.createElement('button');
          linkBtn.type = 'button';
          linkBtn.className = 'text-sky-300 hover:text-orange-300 truncate text-left cursor-pointer';
          linkBtn.textContent = item.raw;
          linkBtn.title = item.path;
          linkBtn.onclick = () => openReferencedTargetFromModal(item.path, tabId, item.line);
          left.appendChild(ic);
          left.appendChild(linkBtn);

          const meta = document.createElement('span');
          meta.className = 'text-[10px] text-slate-500 shrink-0 hidden sm:inline';
          if (item.stat.is_dir) meta.textContent = 'Folder';
          else if (item.stat.size !== undefined) {
            meta.textContent = formatBytes(item.stat.size) + (item.stat.lines !== null && item.stat.lines !== undefined ? ` • ${item.stat.lines}L` : '');
          }
          left.appendChild(meta);

          const right = document.createElement('div');
          right.className = 'flex items-center gap-1.5 shrink-0';

          let drawer = null;
          if (item.stat.is_file && !item.stat.is_binary && cat.type === 'text') {
            drawer = createInlineFilePreviewDrawer(item.path, item.stat, tabId, item.line);
            const pBtn = document.createElement('button');
            pBtn.type = 'button';
            pBtn.className = 'px-2 py-0.5 rounded bg-sky-500/15 hover:bg-sky-500/25 border border-sky-500/30 text-sky-300 text-[11px] cursor-pointer';
            pBtn.textContent = '👁️ Preview';
            pBtn.onclick = () => {
              const willOpen = drawer.classList.contains('hidden');
              pBtn.textContent = willOpen ? '▾ Hide' : '👁️ Preview';
              toggleInlineFilePreviewDrawer(drawer, item.path, tabId, item.line);
            };
            right.appendChild(pBtn);
          }

          const openBtn = document.createElement('button');
          openBtn.type = 'button';
          openBtn.className = 'px-2 py-0.5 rounded bg-slate-800 hover:bg-slate-700 text-slate-200 text-[11px] cursor-pointer';
          openBtn.textContent = 'Open →';
          openBtn.onclick = () => openReferencedTargetFromModal(item.path, tabId, item.line);
          right.appendChild(openBtn);

          row.appendChild(left);
          row.appendChild(right);
          rowWrap.appendChild(row);
          if (drawer) rowWrap.appendChild(drawer);
          bodyEl.appendChild(rowWrap);
        }
      });
    }

    function toggleFileRefsStripExpanded() {
      fileRefsStripCollapsed = !fileRefsStripCollapsed;
      const body = document.getElementById('file-modal-refs-body');
      const btn = document.getElementById('file-modal-refs-toggle-btn');
      if (!fileRefsStripCollapsed && pendingCodeRefsRender) {
        renderPendingCodeRefsBody();
      }
      if (body) {
        if (fileRefsStripCollapsed) body.classList.add('hidden');
        else body.classList.remove('hidden');
      }
      if (btn) {
        btn.textContent = fileRefsStripCollapsed ? '▸ Expand' : '▾ Collapse';
      }
    }

    function buildEmbeddedImageCard(resolvedPath, previewUrl, displayLabel, altText, tabId, isExternal = false) {
      const card = document.createElement('div');
      card.className = 'md-embedded-image-card';

      const bar = document.createElement('div');
      bar.className = 'md-embedded-image-bar';

      const left = document.createElement('div');
      left.className = 'flex items-center gap-2 min-w-0 truncate';
      const icon = document.createElement('span');
      icon.textContent = '🖼️';
      const title = document.createElement('span');
      title.className = 'text-sky-300 truncate';
      title.textContent = displayLabel || resolvedPath.split('/').pop() || resolvedPath;
      title.title = resolvedPath || previewUrl;
      left.appendChild(icon);
      left.appendChild(title);
      if (altText && altText !== title.textContent) {
        const altSpan = document.createElement('span');
        altSpan.className = 'text-slate-500 truncate hidden sm:inline';
        altSpan.textContent = `— ${altText}`;
        left.appendChild(altSpan);
      }

      const actions = document.createElement('div');
      actions.className = 'flex items-center gap-1.5 shrink-0';

      const toggleBtn = document.createElement('button');
      toggleBtn.type = 'button';
      toggleBtn.className = 'md-img-toggle-btn px-2 py-0.5 rounded bg-slate-800 hover:bg-slate-700 text-slate-300 hover:text-white transition cursor-pointer';
      toggleBtn.onclick = (e) => {
        e.preventDefault();
        e.stopPropagation();
        setEmbeddedImageCardExpanded(card, card.dataset.expanded !== '1');
      };
      actions.appendChild(toggleBtn);

      if (!isExternal && resolvedPath) {
        const lbBtn = document.createElement('button');
        lbBtn.type = 'button';
        lbBtn.className = 'px-2 py-0.5 rounded bg-orange-500/20 hover:bg-orange-500/30 border border-orange-500/30 text-orange-300 transition cursor-pointer';
        lbBtn.textContent = '🔍 Lightbox';
        lbBtn.onclick = (e) => {
          e.preventDefault();
          e.stopPropagation();
          openReferencedTargetFromModal(resolvedPath, tabId);
        };
        actions.appendChild(lbBtn);
      }

      bar.appendChild(left);
      bar.appendChild(actions);

      const body = document.createElement('div');
      body.className = 'md-embedded-image-body';

      const img = document.createElement('img');
      img.alt = altText || displayLabel || '';
      img.loading = 'lazy';
      img.dataset.previewSrc = previewUrl;
      img.onerror = () => {
        body.innerHTML = '';
        const errDiv = document.createElement('div');
        errDiv.className = 'text-xs text-slate-400 font-mono py-2';
        errDiv.textContent = `⚠️ Unable to load image: ${resolvedPath || previewUrl}`;
        body.appendChild(errDiv);
      };
      if (!isExternal && resolvedPath) {
        img.onclick = (e) => {
          e.preventDefault();
          e.stopPropagation();
          openReferencedTargetFromModal(resolvedPath, tabId);
        };
      }
      body.appendChild(img);

      card.appendChild(bar);
      card.appendChild(body);
      setEmbeddedImageCardExpanded(card, showImagesInPreview);
      return card;
    }

    async function toggleInlineFilePreviewDrawer(drawer, targetPath, tabId, targetLine = null) {
      if (!drawer) return;
      const isHidden = drawer.classList.contains('hidden');
      if (!isHidden) {
        drawer.classList.add('hidden');
        return;
      }
      drawer.classList.remove('hidden');
      if (drawer.dataset.loaded === '1') return;

      const bodyEl = drawer.querySelector('.md-inline-file-preview-code');
      const metaEl = drawer.querySelector('.md-inline-preview-meta');
      if (bodyEl) bodyEl.textContent = 'Loading preview...';

      try {
        const fileParam = `file=${encodeURIComponent(targetPath)}`;
        const tabParam = (tabId || activeTabId) ? `tab=${encodeURIComponent(tabId || activeTabId)}` : '';
        const tokenParam = sessionToken ? `token=${encodeURIComponent(sessionToken)}` : '';
        const rangeParam = targetLine ? `line=${targetLine}&window=40` : 'start_line=1&end_line=120';
        const qs = [fileParam, tabParam, tokenParam, 'inline=1', rangeParam].filter(Boolean).join('&');
        const res = await fetch(`/api/view?${qs}`);
        if (!res.ok) {
          throw new Error(`HTTP ${res.status}`);
        }
        const totalLines = res.headers.get('X-Total-Lines');
        const startLine = parseInt(res.headers.get('X-Start-Line') || '1', 10);
        const endLine = parseInt(res.headers.get('X-End-Line') || '0', 10);
        const txt = await res.text();
        if (txt.includes('\x00')) {
          if (bodyEl) bodyEl.textContent = '[Binary file — click Open to inspect/download]';
          drawer.dataset.loaded = '1';
          return;
        }
        if (metaEl && totalLines) {
          metaEl.textContent = `Lines ${startLine}–${endLine} of ${totalLines}`;
        }
        if (bodyEl) {
          const lang = getLanguageFromPath(targetPath);
          const trimmed = txt.replace(/\n$/, '');
          if (lang && typeof hljs !== 'undefined' && hljs.getLanguage(lang) && trimmed.length <= 65536) {
            try {
              const hl = hljs.highlight(trimmed, { language: lang, ignoreIllegals: true }).value;
              bodyEl.innerHTML = `<code class="hljs language-${escapeHtml(lang)}">${hl}</code>`;
            } catch (_) {
              bodyEl.textContent = trimmed;
            }
          } else {
            bodyEl.textContent = trimmed;
          }
        }
        drawer.dataset.loaded = '1';
      } catch (err) {
        if (bodyEl) bodyEl.textContent = `Failed to load preview (${err.message || err})`;
      }
    }

    function createInlineFilePreviewDrawer(targetPath, stat, tabId, targetLine = null) {
      const drawer = document.createElement('div');
      drawer.className = 'md-inline-file-preview hidden';

      const hdr = document.createElement('div');
      hdr.className = 'md-inline-file-preview-hdr';

      const titleWrap = document.createElement('div');
      titleWrap.className = 'flex items-center gap-2 min-w-0 truncate';
      const pathSpan = document.createElement('span');
      pathSpan.className = 'text-slate-300 truncate';
      pathSpan.textContent = targetPath + (targetLine ? `:${targetLine}` : '');
      const metaSpan = document.createElement('span');
      metaSpan.className = 'md-inline-preview-meta text-slate-500 shrink-0';
      if (stat && stat.size !== undefined) {
        metaSpan.textContent = formatBytes(stat.size) + (stat.lines !== null && stat.lines !== undefined ? ` • ${stat.lines} lines` : '');
      }
      titleWrap.appendChild(pathSpan);
      titleWrap.appendChild(metaSpan);

      const btns = document.createElement('div');
      btns.className = 'flex items-center gap-1.5 shrink-0';

      const openBtn = document.createElement('button');
      openBtn.type = 'button';
      openBtn.className = 'px-2 py-0.5 rounded bg-orange-500/20 hover:bg-orange-500/30 border border-orange-500/30 text-orange-300 text-[10px] cursor-pointer';
      openBtn.textContent = 'Open Full →';
      openBtn.onclick = (e) => {
        e.preventDefault();
        e.stopPropagation();
        openReferencedTargetFromModal(targetPath, tabId, targetLine);
      };

      const closeBtn = document.createElement('button');
      closeBtn.type = 'button';
      closeBtn.className = 'px-1.5 py-0.5 rounded bg-slate-800 hover:bg-slate-700 text-slate-400 hover:text-white text-[10px] cursor-pointer';
      closeBtn.textContent = '✕';
      closeBtn.onclick = (e) => {
        e.preventDefault();
        e.stopPropagation();
        drawer.classList.add('hidden');
      };

      btns.appendChild(openBtn);
      btns.appendChild(closeBtn);
      hdr.appendChild(titleWrap);
      hdr.appendChild(btns);

      const pre = document.createElement('pre');
      pre.className = 'md-inline-file-preview-code';

      drawer.appendChild(hdr);
      drawer.appendChild(pre);
      return drawer;
    }

    function extractPathCandidatesFromText(text, maxCandidates = 100) {
      if (!text) return [];
      const found = [];
      const seen = new Set();
      const addCand = (raw) => {
        if (!raw || found.length >= maxCandidates) return;
        const clean = raw.trim().replace(/[),.;:'"`]+$/, '');
        if (!clean || clean.length < 2) return;
        if (/^(https?:|mailto:|tel:|data:|blob:|#)/i.test(clean)) return;
        if (/^[0-9.]+$/.test(clean)) return;
        if (seen.has(clean)) return;
        seen.add(clean);
        found.push(clean);
      };

      // 1. Markdown image/link refs: ![alt](<path with spaces>), ![alt](path), and [label](path)
      const mdAngleRe = /!?\[[^\]]*\]\(\s*<([^>\r\n]+)>(?:\s+"[^"]*")?\s*\)/g;
      let m;
      while ((m = mdAngleRe.exec(text)) !== null && found.length < maxCandidates) {
        addCand(m[1]);
      }
      const mdLinkRe = /!?\[[^\]]*\]\(([^)\s]+)(?:\s+"[^"]*")?\)/g;
      while ((m = mdLinkRe.exec(text)) !== null && found.length < maxCandidates) {
        addCand(m[1]);
      }

      // 2. HTML src/href/srcset refs (quoted and unquoted)
      const attrRe = /(?:src|href)=["']([^"']+)["']/gi;
      while ((m = attrRe.exec(text)) !== null && found.length < maxCandidates) {
        addCand(m[1]);
      }
      const unquotedAttrRe = /\b(?:src|href)=([^\s"'=<>`]+)/gi;
      while ((m = unquotedAttrRe.exec(text)) !== null && found.length < maxCandidates) {
        addCand(m[1]);
      }
      const srcsetRe = /\bsrcset=["']([^"']+)["']/gi;
      while ((m = srcsetRe.exec(text)) !== null && found.length < maxCandidates) {
        m[1].split(',').forEach(part => {
          const urlPart = part.trim().split(/\s+/)[0];
          if (urlPart) addCand(urlPart);
        });
      }
      const cssUrlRe = /\burl\(\s*['"]?([^)'"\s]+)['"]?\s*\)/gi;
      while ((m = cssUrlRe.exec(text)) !== null && found.length < maxCandidates) {
        addCand(m[1]);
      }

      // 3. Local file://, relative/absolute paths, or files with extensions
      const pathRe = /(?:^|[\s"'`(\[<,=])((?:file:\/\/(?:localhost)?\/|[~.]?\/|\.\/|\.\.\/)?(?:[A-Za-z0-9_.~%+-]+\/)*[A-Za-z0-9_.~%+-]+\.[A-Za-z0-9_+-]{1,10}(?:#L\d+|:\d+(?::\d+)?)?|(?:file:\/\/(?:localhost)?\/|\/|~\/|\.\/|\.\.\/)[A-Za-z0-9_.~%+/+-]+\/?)/gm;
      while ((m = pathRe.exec(text)) !== null && found.length < maxCandidates) {
        const cand = m[1];
        if (cand && (cand.includes('/') || /\.(png|jpe?g|gif|webp|svg|bmp|ico|avif|mp4|webm|mp3|wav|ogg|flac|pdf|db|sqlite3?|md|markdown|html?|txt|log|json|ya?ml|toml|ini|py|js|ts|tsx|jsx|sh|css|sql)$/i.test(cand.split(/[:#?]/)[0]))) {
          addCand(cand);
        }
      }
      return found;
    }

    function updateModalBackButtons() {
      const hasBack = modalNavStack.length > 0 || Boolean(modalParentDirPath) || Boolean(mediaModalParentDirPath);
      const fileBack = document.getElementById('file-modal-back-btn');
      const imgBack = document.getElementById('image-modal-back-btn');
      if (fileBack) {
        if (modalNavStack.length > 0 || (modalParentDirPath && !currentModalIsDir)) fileBack.classList.remove('hidden');
        else fileBack.classList.add('hidden');
      }
      if (imgBack) {
        if (modalNavStack.length > 0 || mediaModalParentDirPath) imgBack.classList.remove('hidden');
        else imgBack.classList.add('hidden');
      }
      return hasBack;
    }

    function captureCurrentModalSnapshot() {
      const imgModal = document.getElementById('image-preview-modal');
      if (imgModal && !imgModal.classList.contains('hidden') && currentPreviewPath) {
        return {
          kind: 'media',
          path: currentPreviewPath,
          tabId: currentPreviewTabId,
          parentDir: mediaModalParentDirPath
        };
      }
      const fileModal = document.getElementById('file-content-modal');
      if (fileModal && !fileModal.classList.contains('hidden')) {
        if (currentModalIsDir && currentModalDirPath) {
          return {
            kind: 'dir',
            path: currentModalDirPath,
            tabId: currentModalFileTabId
          };
        }
        if (currentModalFilePath) {
          return {
            kind: currentModalFileType === 'pdf' ? 'pdf' : (currentModalFileType === 'database' ? 'db' : 'file'),
            path: currentModalFilePath,
            tabId: currentModalFileTabId,
            mode: currentModalFileMode,
            parentDir: modalParentDirPath,
            targetLine: currentModalFileTargetLine
          };
        }
      }
      return null;
    }

    async function navigateModalBack() {
      if (modalNavStack.length === 0) {
        const imgModal = document.getElementById('image-preview-modal');
        if (imgModal && !imgModal.classList.contains('hidden')) {
          closeImagePreviewModal(false);
        } else {
          closeFileContentModal(false);
        }
        return;
      }
      const prev = modalNavStack.pop();
      isRestoringModalHistory = true;
      try {
        if (prev.kind === 'media') {
          const fileModal = document.getElementById('file-content-modal');
          if (fileModal && !fileModal.classList.contains('hidden')) {
            cleanupFileModalView();
            fileModal.classList.add('hidden');
          }
          openImagePreviewModal(prev.path, prev.tabId, prev.parentDir || null);
        } else if (prev.kind === 'dir') {
          await openFolderInModal(prev.path, prev.tabId);
        } else if (prev.kind === 'pdf') {
          await openPdfModal(prev.path, prev.tabId, prev.parentDir || null);
        } else if (prev.kind === 'db') {
          await openDatabaseModal(prev.path, prev.tabId, null, prev.parentDir || null);
        } else {
          await openFileContentModal(prev.path, prev.tabId, null, prev.mode || null, prev.parentDir || null, prev.targetLine || null);
        }
      } finally {
        isRestoringModalHistory = false;
        updateModalBackButtons();
      }
    }

    async function openReferencedTargetFromModal(targetPath, tabId, targetLine = null) {
      if (!targetPath) return;
      const tid = tabId || currentModalFileTabId || currentPreviewTabId || activeTabId;
      const stat = await fetchPathStat(targetPath, tid);
      if (stat && stat.exists === false) {
        showToast(`Path not found: ${targetPath}`);
        return;
      }
      const finalPath = (stat && stat.path) ? stat.path : cleanCandidatePath(targetPath);
      const snap = captureCurrentModalSnapshot();
      if (snap) {
        modalNavStack.push(snap);
      }

      isRestoringModalHistory = true;
      try {
        if (stat && stat.is_dir) {
          await openFolderInModal(finalPath, tid);
          return;
        }
        const cat = getFileCategory(finalPath);
        if (cat.isImage || cat.isVideo || cat.isAudio) {
          const fileModal = document.getElementById('file-content-modal');
          if (fileModal && !fileModal.classList.contains('hidden')) {
            cleanupFileModalView();
            fileModal.classList.add('hidden');
          }
          openImagePreviewModal(finalPath, tid, null);
        } else if (cat.isDb) {
          await openDatabaseModal(finalPath, tid, stat, null);
        } else if (cat.isPdf) {
          await openPdfModal(finalPath, tid, null);
        } else {
          const mode = (cat.isHtml || cat.isMarkdown) ? 'preview' : 'code';
          await openFileContentModal(finalPath, tid, stat, mode, null, targetLine);
        }
      } finally {
        isRestoringModalHistory = false;
        updateModalBackButtons();
      }
    }

    function rewriteSrcsetAttr(el, baseFilePath, tabId) {
      if (!el || !el.getAttribute) return;
      const rawSrcset = el.getAttribute('srcset');
      if (!rawSrcset) return;
      const parts = rawSrcset.split(',').map(part => {
        const trimmed = part.trim();
        if (!trimmed) return '';
        const wsIdx = trimmed.search(/\s/);
        const urlPart = wsIdx === -1 ? trimmed : trimmed.slice(0, wsIdx);
        const descPart = wsIdx === -1 ? '' : trimmed.slice(wsIdx);
        const res = resolvePreviewPath(urlPart, baseFilePath);
        if (res.isUnsafe) return '';
        if (!res.isExternal && !res.isAnchor && res.path) {
          return `${buildImageUrl(res.path, tabId)}${descPart}`;
        }
        return trimmed;
      }).filter(Boolean);
      if (parts.length > 0) {
        el.setAttribute('srcset', parts.join(', '));
      } else {
        el.removeAttribute('srcset');
      }
    }

    function rewriteHtmlPreviewContent(rawHtml, baseFilePath, tabId) {
      if (!rawHtml) return '';
      try {
        const doc = new DOMParser().parseFromString(rawHtml, 'text/html');
        doc.querySelectorAll('img, video, audio, source').forEach(el => {
          const rawSrc = el.getAttribute('src');
          if (!rawSrc && !el.getAttribute('srcset')) return;
          const res = rawSrc ? resolvePreviewPath(rawSrc, baseFilePath) : { path: '', isExternal: false, isAnchor: false, isUnsafe: false };
          if (res.isUnsafe) {
            el.removeAttribute('src');
            el.removeAttribute('srcset');
            return;
          }
          if (el.tagName.toLowerCase() === 'img' && !showImagesInPreview) {
            const ph = doc.createElement('span');
            ph.textContent = `[🖼️ Image hidden: ${el.getAttribute('alt') || res.path || rawSrc}]`;
            ph.style.cssText = 'display:inline-block;padding:4px 8px;margin:4px 0;border:1px dashed #64748b;border-radius:6px;font-family:monospace;font-size:12px;color:#334155;background:#f8fafc;';
            el.replaceWith(ph);
            return;
          }
          if (rawSrc && !res.isExternal && !res.isAnchor && res.path) {
            el.setAttribute('src', buildImageUrl(res.path, tabId));
          }
          rewriteSrcsetAttr(el, baseFilePath, tabId);
        });
        doc.querySelectorAll('a[href]').forEach(a => {
          const rawHref = a.getAttribute('href');
          if (!rawHref) return;
          const res = resolvePreviewPath(rawHref, baseFilePath);
          if (res.isUnsafe) {
            a.removeAttribute('href');
          } else if (res.isExternal) {
            a.setAttribute('target', '_blank');
            a.setAttribute('rel', 'noopener noreferrer');
          } else if (!res.isAnchor && res.path) {
            a.setAttribute('data-fire-local-path', res.path);
            if (res.line) a.setAttribute('data-fire-local-line', String(res.line));
          }
        });
        const bridgeScript = doc.createElement('script');
        bridgeScript.textContent = "document.addEventListener('click',function(e){var a=e.target&&e.target.closest?e.target.closest('a[data-fire-local-path]'):null;if(a){e.preventDefault();window.parent.postMessage({type:'fire-preview-open-ref',path:a.getAttribute('data-fire-local-path'),line:a.getAttribute('data-fire-local-line')},'*');}});";
        if (doc.body) doc.body.appendChild(bridgeScript);
        return '<!DOCTYPE html>\n' + doc.documentElement.outerHTML;
      } catch (_) {
        return rawHtml;
      }
    }

    function getCategoryIcon(cat, stat) {
      if (stat && stat.is_dir) return '📁';
      if (!cat) return '📄';
      if (cat.isImage) return '🖼️';
      if (cat.isVideo) return '🎬';
      if (cat.isAudio) return '🎵';
      if (cat.isPdf) return '📕';
      if (cat.isDb) return '🗄️';
      if (cat.isHtml) return '🌐';
      if (cat.isMarkdown) return '📖';
      if (cat.badge === 'ARCHIVE') return '📦';
      if (cat.badge === 'BINARY') return '⚙️';
      return '📄';
    }

    let mermaidRenderSeq = 0;

    async function renderMermaidBlocksInPreview(mdBody, seq) {
      if (!mdBody || typeof mermaid === 'undefined') return;
      const mermaidCodes = Array.from(mdBody.querySelectorAll('pre > code.language-mermaid, pre > code.language-mmd'));
      if (mermaidCodes.length === 0) return;

      try {
        if (!window._mermaidInitialized) {
          mermaid.initialize({
            startOnLoad: false,
            theme: 'dark',
            securityLevel: 'strict'
          });
          window._mermaidInitialized = true;
        }
      } catch (err) {
        console.debug('mermaid.initialize error', err);
        return;
      }

      for (const codeEl of mermaidCodes) {
        if (seq !== previewEnhanceSeq) return;
        const preEl = codeEl.parentElement;
        if (!preEl || !preEl.parentNode) continue;
        const source = (codeEl.textContent || '').trim();
        if (!source) continue;

        try {
          const renderId = `fire-mermaid-${++mermaidRenderSeq}`;
          const rendered = await mermaid.render(renderId, source);
          if (seq !== previewEnhanceSeq) return;
          const svg = rendered && rendered.svg ? rendered.svg : '';
          if (!svg) continue;

          const card = document.createElement('div');
          card.className = 'md-mermaid-card';

          const diagramWrap = document.createElement('div');
          diagramWrap.className = 'md-mermaid-diagram';
          diagramWrap.innerHTML = svg;

          const rawPre = preEl.cloneNode(true);
          rawPre.classList.add('hidden');
          rawPre.style.margin = '0';

          const toggleBtn = document.createElement('button');
          toggleBtn.type = 'button';
          toggleBtn.className = 'md-mermaid-src-toggle';
          toggleBtn.textContent = '</> Source';
          toggleBtn.title = 'Toggle Mermaid source / rendered diagram';
          toggleBtn.onclick = (e) => {
            e.preventDefault();
            e.stopPropagation();
            const showingDiagram = !diagramWrap.classList.contains('hidden');
            if (showingDiagram) {
              diagramWrap.classList.add('hidden');
              rawPre.classList.remove('hidden');
              toggleBtn.textContent = '📊 Diagram';
            } else {
              rawPre.classList.add('hidden');
              diagramWrap.classList.remove('hidden');
              toggleBtn.textContent = '</> Source';
            }
          };

          card.appendChild(toggleBtn);
          card.appendChild(diagramWrap);
          card.appendChild(rawPre);
          preEl.replaceWith(card);
        } catch (err) {
          console.debug('mermaid.render error', err);
        }
      }
    }

    async function enhanceMarkdownPreview(mdBody, baseFilePath, tabId) {
      if (!mdBody || !baseFilePath) return;
      const seq = ++previewEnhanceSeq;

      // 0. Render Mermaid fenced blocks (flowchart TD, sequenceDiagram, etc.)
      await renderMermaidBlocksInPreview(mdBody, seq);
      if (seq !== previewEnhanceSeq) return;

      // 0.5. Rewrite <picture><source srcset="..."> attributes
      mdBody.querySelectorAll('picture source[srcset], img[srcset]').forEach(el => {
        rewriteSrcsetAttr(el, baseFilePath, tabId);
      });

      // 1. Upgrade standalone <img> elements to expandable embedded cards; keep linked badge <img> inline
      const imgs = Array.from(mdBody.querySelectorAll('img'));
      imgs.forEach(img => {
        if (img.closest('.md-embedded-image-card')) return;
        const rawSrc = img.getAttribute('src') || '';
        const altText = img.getAttribute('alt') || '';
        const res = resolvePreviewPath(rawSrc, baseFilePath);
        if (res.isUnsafe) {
          img.remove();
          return;
        }
        const previewUrl = res.isExternal ? rawSrc : buildImageUrl(res.path, tabId);
        const parentAnchor = img.closest('a');
        if (parentAnchor) {
          if (!showImagesInPreview) {
            const ph = document.createElement('span');
            ph.className = 'text-xs font-mono text-slate-400 px-1.5 py-0.5 rounded border border-slate-700 bg-slate-900/70';
            ph.textContent = `[🖼️ ${altText || res.path || rawSrc}]`;
            img.replaceWith(ph);
            return;
          }
          if (!res.isExternal && res.path) {
            img.setAttribute('src', previewUrl);
          }
          img.classList.add('md-badge-img');
          return;
        }
        const label = res.isExternal ? (rawSrc.split('/').pop() || rawSrc) : (res.path.split('/').pop() || res.path);
        const card = buildEmbeddedImageCard(res.path, previewUrl, label, altText, tabId, res.isExternal);
        const parentP = img.parentElement;
        if (parentP && parentP.tagName === 'P' && parentP.childNodes.length === 1) {
          parentP.replaceWith(card);
        } else {
          img.replaceWith(card);
        }
      });

      // Pre-batch all local <a> and inline <code> path stats into 1 WS RPC instead of N HTTP calls
      const anchors = Array.from(mdBody.querySelectorAll('a[href]'));
      const inlineCodes = Array.from(mdBody.querySelectorAll('code')).filter(c => !c.closest('pre') && !c.closest('a'));
      if (typeof fetchPathStatBatch === 'function') {
        const batchPaths = [];
        anchors.forEach(a => {
          const r = resolvePreviewPath(a.getAttribute('href') || '', baseFilePath);
          if (r.path && !r.isExternal && !r.isAnchor && !r.isUnsafe) batchPaths.push(r.path);
        });
        inlineCodes.forEach(c => {
          const cand = (c.textContent || '').trim();
          if (!cand || cand.length > 260 || /\s/.test(cand) || /^(https?:|mailto:|#)/i.test(cand)) return;
          const looksPath = cand.includes('/') || cand.startsWith('~') || cand.startsWith('file://') || /\.[a-z0-9]{1,8}(?::\d+(?::\d+)?)?$/i.test(cand);
          if (!looksPath) return;
          const r = resolvePreviewPath(cand, baseFilePath);
          if (r.path && !r.isExternal && !r.isAnchor && !r.isUnsafe) batchPaths.push(r.path);
        });
        if (batchPaths.length > 0) {
          await fetchPathStatBatch(batchPaths, tabId);
          if (seq !== previewEnhanceSeq) return;
        }
      }

      // 2. Enhance <a> links (local files, folders, images, text inline previews, anchors, external links)
      await Promise.all(anchors.map(async (a) => {
        const rawHref = a.getAttribute('href') || '';
        const res = resolvePreviewPath(rawHref, baseFilePath);
        if (res.isUnsafe) {
          a.removeAttribute('href');
          return;
        }
        if (res.isAnchor) {
          a.onclick = (e) => {
            e.preventDefault();
            const slug = rawHref.slice(1).toLowerCase();
            const targetEl = mdBody.querySelector(`[id="${CSS.escape(rawHref.slice(1))}"]`)
              || Array.from(mdBody.querySelectorAll('h1,h2,h3,h4,h5,h6')).find(h =>
                h.textContent.trim().toLowerCase().replace(/[^a-z0-9\s-]/g, '').replace(/\s+/g, '-') === slug
              );
            if (targetEl) targetEl.scrollIntoView({ behavior: 'smooth', block: 'start' });
          };
          return;
        }
        if (res.isExternal) {
          a.setAttribute('target', '_blank');
          a.setAttribute('rel', 'noopener noreferrer');
          return;
        }
        if (!res.path) return;
        const stat = await fetchPathStat(res.path, tabId);
        if (seq !== previewEnhanceSeq || !stat || !stat.exists) return;

        const targetPath = stat.path || res.path;
        const cat = getFileCategory(targetPath);
        const icon = getCategoryIcon(cat, stat);
        a.classList.add('md-local-file-link');
        a.setAttribute('title', `${icon} ${targetPath}${stat.size ? ` (${formatBytes(stat.size)})` : ''}`);
        a.onclick = (e) => {
          e.preventDefault();
          e.stopPropagation();
          openReferencedTargetFromModal(targetPath, tabId, res.line);
        };

        if (a.querySelector('img, .md-badge-img')) {
          return;
        }

        const containerBlock = a.closest('p, li, blockquote, td, div') || a.parentElement;
        if (cat.isImage) {
          const card = buildEmbeddedImageCard(targetPath, buildImageUrl(targetPath, tabId), targetPath.split('/').pop() || targetPath, a.textContent.trim(), tabId, false);
          if (containerBlock && containerBlock.parentNode) {
            containerBlock.insertAdjacentElement('afterend', card);
          }
        } else if (stat.is_file && !stat.is_binary && cat.type === 'text') {
          const drawer = createInlineFilePreviewDrawer(targetPath, stat, tabId, res.line);
          const previewBtn = document.createElement('button');
          previewBtn.type = 'button';
          previewBtn.className = 'md-inline-preview-btn';
          previewBtn.textContent = '👁️ Preview';
          previewBtn.title = 'Toggle inline text preview';
          previewBtn.onclick = (e) => {
            e.preventDefault();
            e.stopPropagation();
            const willOpen = drawer.classList.contains('hidden');
            previewBtn.textContent = willOpen ? '▾ Hide' : '👁️ Preview';
            toggleInlineFilePreviewDrawer(drawer, targetPath, tabId, res.line);
          };
          a.insertAdjacentElement('afterend', previewBtn);
          if (containerBlock && containerBlock.parentNode) {
            containerBlock.insertAdjacentElement('afterend', drawer);
          }
        }
      }));

      if (seq !== previewEnhanceSeq) return;

      // 3. Linkify inline <code> references that point to real local files/images
      await Promise.all(inlineCodes.map(async (codeEl) => {
        const cand = (codeEl.textContent || '').trim();
        if (!cand || cand.length > 260 || /\s/.test(cand)) return;
        if (/^(https?:|mailto:|#)/i.test(cand)) return;
        const looksPath = cand.includes('/') || cand.startsWith('~') || cand.startsWith('file://') || /\.[a-z0-9]{1,8}(?::\d+(?::\d+)?)?$/i.test(cand);
        if (!looksPath) return;
        const res = resolvePreviewPath(cand, baseFilePath);
        if (!res.path || res.isExternal || res.isAnchor || res.isUnsafe) return;
        const stat = await fetchPathStat(res.path, tabId);
        if (seq !== previewEnhanceSeq || !stat || !stat.exists) return;

        const targetPath = stat.path || res.path;
        const cat = getFileCategory(targetPath);
        codeEl.classList.add('md-local-file-link');
        codeEl.title = `Click to open ${targetPath}`;
        codeEl.onclick = (e) => {
          e.preventDefault();
          e.stopPropagation();
          openReferencedTargetFromModal(targetPath, tabId, res.line);
        };
        const block = codeEl.closest('p, li, blockquote, td') || codeEl.parentElement;
        if (cat.isImage && block && block.parentNode) {
          const card = buildEmbeddedImageCard(targetPath, buildImageUrl(targetPath, tabId), targetPath.split('/').pop() || targetPath, cand, tabId, false);
          block.insertAdjacentElement('afterend', card);
        } else if (stat.is_file && !stat.is_binary && cat.type === 'text' && block && block.parentNode) {
          const drawer = createInlineFilePreviewDrawer(targetPath, stat, tabId, res.line);
          const previewBtn = document.createElement('button');
          previewBtn.type = 'button';
          previewBtn.className = 'md-inline-preview-btn';
          previewBtn.textContent = '👁️ Preview';
          previewBtn.onclick = (e) => {
            e.preventDefault();
            e.stopPropagation();
            const willOpen = drawer.classList.contains('hidden');
            previewBtn.textContent = willOpen ? '▾ Hide' : '👁️ Preview';
            toggleInlineFilePreviewDrawer(drawer, targetPath, tabId, res.line);
          };
          codeEl.insertAdjacentElement('afterend', previewBtn);
          block.insertAdjacentElement('afterend', drawer);
        }
      }));
    }

    function linkifyCodeElementPaths(codeTextEl, verifiedByRaw, tabId) {
      if (!codeTextEl || !verifiedByRaw || verifiedByRaw.size === 0 || isModalEditing) return;
      const entries = Array.from(verifiedByRaw.entries()).sort((a, b) => b[0].length - a[0].length);
      const walker = document.createTreeWalker(codeTextEl, NodeFilter.SHOW_TEXT, null);
      const textNodes = [];
      let n;
      while ((n = walker.nextNode())) {
        if (n.parentElement && n.parentElement.closest('a.code-inline-file-link')) continue;
        if (n.nodeValue && n.nodeValue.length >= 2) textNodes.push(n);
      }

      textNodes.forEach(node => {
        const text = node.nodeValue;
        let matches = [];
        for (const [rawToken, info] of entries) {
          let idx = text.indexOf(rawToken);
          while (idx !== -1) {
            const end = idx + rawToken.length;
            const overlaps = matches.some(m => !(end <= m.start || idx >= m.end));
            if (!overlaps) {
              matches.push({ start: idx, end, token: rawToken, info });
            }
            idx = text.indexOf(rawToken, end);
          }
        }
        if (matches.length === 0) return;
        matches.sort((a, b) => a.start - b.start);

        const frag = document.createDocumentFragment();
        let cursor = 0;
        for (const m of matches) {
          if (m.start > cursor) {
            frag.appendChild(document.createTextNode(text.slice(cursor, m.start)));
          }
          const a = document.createElement('a');
          a.className = 'code-inline-file-link';
          a.href = '#';
          a.textContent = m.token;
          a.title = `Open ${m.info.path}`;
          a.onclick = (e) => {
            e.preventDefault();
            e.stopPropagation();
            openReferencedTargetFromModal(m.info.path, tabId, m.info.line);
          };
          frag.appendChild(a);
          cursor = m.end;
        }
        if (cursor < text.length) {
          frag.appendChild(document.createTextNode(text.slice(cursor)));
        }
        node.parentNode.replaceChild(frag, node);
      });
    }

    async function enhanceCodeAndRefsPreview(text, baseFilePath, tabId) {
      const strip = document.getElementById('file-modal-refs-strip');
      const bodyEl = document.getElementById('file-modal-refs-body');
      const countEl = document.getElementById('file-modal-refs-count');
      if (!strip || !bodyEl) return;

      bodyEl.innerHTML = '';
      strip.classList.add('hidden');
      if (!text || !baseFilePath || currentModalIsDir) return;

      const seq = previewEnhanceSeq;
      const candidates = extractPathCandidatesFromText(text, 100);
      if (candidates.length === 0) return;

      const resolvedCandidates = [];
      const batchPaths = [];
      const cleanBasePath = cleanCandidatePath(baseFilePath);
      candidates.forEach((rawCand) => {
        const res = resolvePreviewPath(rawCand, baseFilePath);
        if (!res.path || res.isExternal || res.isAnchor || res.isUnsafe) return;
        if (res.path === cleanBasePath) return;
        resolvedCandidates.push({ rawCand, res });
        batchPaths.push(res.path);
      });
      if (resolvedCandidates.length === 0) return;

      if (typeof fetchPathStatBatch === 'function') {
        await fetchPathStatBatch(batchPaths, tabId);
        if (seq !== previewEnhanceSeq) return;
      }

      const verifiedList = [];
      const seenResolved = new Set();
      const verifiedByRaw = new Map();

      await Promise.all(resolvedCandidates.map(async ({ rawCand, res }) => {
        const stat = await fetchPathStat(res.path, tabId);
        if (seq !== previewEnhanceSeq || !stat || !stat.exists) return;

        const targetPath = stat.path || res.path;
        verifiedByRaw.set(rawCand, { path: targetPath, line: res.line, stat });
        if (seenResolved.has(targetPath)) return;
        seenResolved.add(targetPath);
        verifiedList.push({ raw: rawCand, path: targetPath, line: res.line, stat });
      }));

      if (seq !== previewEnhanceSeq || verifiedList.length === 0) return;

      if (countEl) countEl.textContent = String(verifiedList.length);
      fileRefsStripCollapsed = true;
      pendingCodeRefsRender = { verifiedList, tabId };
      bodyEl.classList.add('hidden');
      const toggleBtn = document.getElementById('file-modal-refs-toggle-btn');
      if (toggleBtn) toggleBtn.textContent = '▸ Expand';

      if (!currentModalIsDir && currentModalFileMode === 'code') {
        strip.classList.remove('hidden');
      }

      const codeTextEl = document.getElementById('file-modal-code-text');
      linkifyCodeElementPaths(codeTextEl, verifiedByRaw, tabId);
    }

    function setFileModalViewMode(mode) {
      currentModalFileMode = mode;
      const btnCode = document.getElementById('file-modal-btn-code');
      const btnPreview = document.getElementById('file-modal-btn-preview');
      const codeWrap = document.getElementById('file-modal-code-wrap');
      const previewWrap = document.getElementById('file-modal-preview-wrap');
      const previewFrame = document.getElementById('file-modal-preview-frame');
      const mdWrap = document.getElementById('file-modal-markdown-wrap');
      const mdBody = document.getElementById('file-modal-markdown-body');
      const dirWrap = document.getElementById('file-modal-dir-wrap');
      const metaEncoding = document.getElementById('file-modal-meta-encoding');

      let isHtml = currentModalFileType === 'html';
      let isMd = currentModalFileType === 'markdown';
      if (!isHtml && !isMd && currentModalFilePath) {
        const cleanBase = (cleanCandidatePath(currentModalFilePath).split('/').pop() || '').toLowerCase();
        const ext = cleanBase.includes('.') ? cleanBase.split('.').pop() : '';
        isHtml = ['html', 'htm', 'xhtml'].includes(ext);
        isMd = ['md', 'markdown'].includes(ext);
        if (isMd) currentModalFileType = 'markdown';
        else if (isHtml) currentModalFileType = 'html';
      }

      // Always hide dir wrap when switching to a file mode
      if (dirWrap) dirWrap.classList.add('hidden');
      const showImagesBtn = document.getElementById('file-modal-show-images-btn');
      const hideHeadersBtn = document.getElementById('file-modal-hide-headers-btn');
      const refsStrip = document.getElementById('file-modal-refs-strip');
      if (showImagesBtn) {
        if (!currentModalIsDir && currentModalFilePath) {
          showImagesBtn.classList.remove('hidden');
          updateShowImagesButtonUI();
        } else {
          showImagesBtn.classList.add('hidden');
        }
      }
      if (hideHeadersBtn) {
        if (!currentModalIsDir && currentModalFilePath) {
          hideHeadersBtn.classList.remove('hidden');
          updateHideImageHeadersUI();
        } else {
          hideHeadersBtn.classList.add('hidden');
        }
      }

      if (mode === 'preview') {
        if (btnCode) {
          btnCode.className = 'px-2.5 py-1 rounded-lg transition text-slate-400 hover:text-white flex items-center gap-1';
        }
        if (btnPreview) {
          btnPreview.className = 'px-2.5 py-1 rounded-lg transition bg-orange-500/20 text-orange-300 font-medium flex items-center gap-1';
        }
        if (codeWrap) codeWrap.classList.add('hidden');
        if (refsStrip) refsStrip.classList.add('hidden');

        if (isMd) {
          if (previewWrap) previewWrap.classList.add('hidden');
          if (mdWrap) mdWrap.classList.remove('hidden');
          if (mdBody && currentModalFileContent) {
            mdBody.innerHTML = renderMarkdownContent(currentModalFileContent);
            enhanceMarkdownPreview(mdBody, currentModalFilePath, currentModalFileTabId);
          }
          if (metaEncoding) metaEncoding.textContent = 'Mode: Rendered Markdown (GitHub)';
        } else if (isHtml) {
          if (mdWrap) mdWrap.classList.add('hidden');
          if (previewWrap) previewWrap.classList.remove('hidden');
          if (previewFrame && currentModalFileContent) {
            previewFrame.removeAttribute('srcdoc');
            previewFrame.srcdoc = rewriteHtmlPreviewContent(currentModalFileContent, currentModalFilePath, currentModalFileTabId);
          }
          if (metaEncoding) metaEncoding.textContent = 'Mode: Rendered HTML Preview';
        } else {
          if (previewWrap) previewWrap.classList.add('hidden');
          if (mdWrap) mdWrap.classList.add('hidden');
          if (codeWrap) codeWrap.classList.remove('hidden');
        }
      } else {
        if (btnCode) {
          btnCode.className = 'px-2.5 py-1 rounded-lg transition bg-orange-500/20 text-orange-300 font-medium flex items-center gap-1';
        }
        if (btnPreview) {
          btnPreview.className = 'px-2.5 py-1 rounded-lg transition text-slate-400 hover:text-white flex items-center gap-1';
        }
        if (previewWrap) previewWrap.classList.add('hidden');
        if (mdWrap) mdWrap.classList.add('hidden');
        if (codeWrap) codeWrap.classList.remove('hidden');
        const refsBody = document.getElementById('file-modal-refs-body');
        if (refsStrip && refsBody && refsBody.children.length > 0 && !isModalEditing) {
          refsStrip.classList.remove('hidden');
        }
        const detectedLang = getLanguageFromPath(currentModalFilePath);
        const langLabel = getLanguageLabel(detectedLang, currentModalFilePath);
        if (metaEncoding) metaEncoding.textContent = `Mode: Source Code (${langLabel})`;
      }
    }

    let isModalEditing = false;
    let editorSuggestItems = [];
    let editorSuggestIndex = 0;
    let editorSuggestRange = { start: 0, end: 0 };
    let editorSuggestHideTimer = null;
    let editorCaretMirror = null;

    const EDITOR_LANG_KEYWORDS = {
      python: ['False', 'None', 'True', 'and', 'as', 'assert', 'async', 'await', 'break', 'class', 'continue', 'def', 'del', 'elif', 'else', 'except', 'finally', 'for', 'from', 'global', 'if', 'import', 'in', 'is', 'lambda', 'nonlocal', 'not', 'or', 'pass', 'raise', 'return', 'try', 'while', 'with', 'yield', 'self', 'cls', 'print', 'len', 'range', 'enumerate', 'isinstance', 'dict', 'list', 'set', 'tuple', 'str', 'int', 'float', 'bool', 'Exception'],
      javascript: ['async', 'await', 'break', 'case', 'catch', 'class', 'const', 'continue', 'debugger', 'default', 'delete', 'do', 'else', 'export', 'extends', 'false', 'finally', 'for', 'function', 'if', 'import', 'in', 'instanceof', 'let', 'new', 'null', 'of', 'return', 'static', 'super', 'switch', 'this', 'throw', 'true', 'try', 'typeof', 'undefined', 'var', 'void', 'while', 'yield', 'console', 'Promise', 'Array', 'Object', 'String', 'Number', 'Boolean', 'JSON', 'Math', 'document', 'window', 'fetch'],
      typescript: ['abstract', 'any', 'as', 'async', 'await', 'boolean', 'break', 'case', 'catch', 'class', 'const', 'continue', 'declare', 'default', 'delete', 'do', 'else', 'enum', 'export', 'extends', 'false', 'finally', 'for', 'from', 'function', 'if', 'implements', 'import', 'in', 'instanceof', 'interface', 'keyof', 'let', 'module', 'namespace', 'never', 'new', 'null', 'number', 'of', 'private', 'protected', 'public', 'readonly', 'return', 'static', 'string', 'super', 'switch', 'this', 'throw', 'true', 'try', 'type', 'typeof', 'undefined', 'unknown', 'var', 'void', 'while', 'Promise', 'Record', 'Partial'],
      bash: ['if', 'then', 'elif', 'else', 'fi', 'for', 'while', 'until', 'do', 'done', 'case', 'esac', 'in', 'function', 'select', 'local', 'export', 'readonly', 'declare', 'return', 'exit', 'break', 'continue', 'echo', 'printf', 'read', 'grep', 'sed', 'awk', 'find', 'curl', 'systemctl', 'true', 'false'],
      go: ['break', 'case', 'chan', 'const', 'continue', 'default', 'defer', 'else', 'fallthrough', 'for', 'func', 'go', 'goto', 'if', 'import', 'interface', 'map', 'package', 'range', 'return', 'select', 'struct', 'switch', 'type', 'var', 'true', 'false', 'nil', 'error', 'string', 'int', 'bool', 'make', 'len', 'append', 'fmt'],
      rust: ['as', 'async', 'await', 'break', 'const', 'continue', 'crate', 'dyn', 'else', 'enum', 'extern', 'false', 'fn', 'for', 'if', 'impl', 'in', 'let', 'loop', 'match', 'mod', 'move', 'mut', 'pub', 'ref', 'return', 'self', 'Self', 'static', 'struct', 'super', 'trait', 'true', 'type', 'unsafe', 'use', 'where', 'while', 'Option', 'Result', 'Some', 'None', 'Ok', 'Err', 'String', 'Vec', 'println'],
      sql: ['SELECT', 'FROM', 'WHERE', 'INSERT', 'INTO', 'VALUES', 'UPDATE', 'SET', 'DELETE', 'CREATE', 'TABLE', 'ALTER', 'DROP', 'JOIN', 'LEFT', 'RIGHT', 'INNER', 'ON', 'GROUP', 'BY', 'ORDER', 'ASC', 'DESC', 'LIMIT', 'OFFSET', 'HAVING', 'AS', 'AND', 'OR', 'NOT', 'NULL', 'PRIMARY', 'KEY', 'INDEX', 'COUNT', 'DISTINCT'],
      css: ['display', 'position', 'relative', 'absolute', 'fixed', 'sticky', 'flex', 'grid', 'align-items', 'justify-content', 'gap', 'margin', 'padding', 'border', 'border-radius', 'background', 'color', 'font-family', 'font-size', 'font-weight', 'line-height', 'width', 'height', 'overflow', 'z-index', 'transition', 'transform', 'opacity', 'cursor', 'pointer-events'],
      c: ['auto', 'break', 'case', 'char', 'const', 'continue', 'default', 'do', 'double', 'else', 'enum', 'extern', 'float', 'for', 'goto', 'if', 'inline', 'int', 'long', 'register', 'return', 'short', 'signed', 'sizeof', 'static', 'struct', 'switch', 'typedef', 'union', 'unsigned', 'void', 'volatile', 'while', 'NULL', 'printf'],
      cpp: ['auto', 'bool', 'break', 'case', 'catch', 'char', 'class', 'const', 'constexpr', 'continue', 'default', 'delete', 'do', 'double', 'else', 'enum', 'explicit', 'export', 'extern', 'false', 'float', 'for', 'friend', 'goto', 'if', 'inline', 'int', 'long', 'mutable', 'namespace', 'new', 'noexcept', 'nullptr', 'operator', 'private', 'protected', 'public', 'return', 'short', 'signed', 'sizeof', 'static', 'struct', 'switch', 'template', 'this', 'throw', 'true', 'try', 'typedef', 'typename', 'using', 'virtual', 'void', 'while', 'std', 'string', 'vector'],
      java: ['abstract', 'boolean', 'break', 'byte', 'case', 'catch', 'char', 'class', 'continue', 'default', 'do', 'double', 'else', 'enum', 'extends', 'false', 'final', 'finally', 'float', 'for', 'if', 'implements', 'import', 'instanceof', 'int', 'interface', 'long', 'new', 'null', 'package', 'private', 'protected', 'public', 'return', 'short', 'static', 'super', 'switch', 'this', 'throw', 'throws', 'true', 'try', 'void', 'while', 'String', 'System'],
      php: ['abstract', 'and', 'array', 'as', 'break', 'callable', 'case', 'catch', 'class', 'clone', 'const', 'continue', 'declare', 'default', 'do', 'echo', 'else', 'elseif', 'empty', 'extends', 'false', 'final', 'finally', 'fn', 'for', 'foreach', 'function', 'global', 'if', 'implements', 'include', 'instanceof', 'interface', 'isset', 'match', 'namespace', 'new', 'null', 'or', 'private', 'protected', 'public', 'require', 'return', 'static', 'switch', 'throw', 'trait', 'true', 'try', 'use', 'var', 'while'],
      ruby: ['alias', 'and', 'begin', 'break', 'case', 'class', 'def', 'defined', 'do', 'else', 'elsif', 'end', 'ensure', 'false', 'for', 'if', 'in', 'module', 'next', 'nil', 'not', 'or', 'redo', 'rescue', 'retry', 'return', 'self', 'super', 'then', 'true', 'undef', 'unless', 'until', 'when', 'while', 'yield', 'puts']
    };

    function isEditorSuggestOpen() {
      const popup = document.getElementById('editor-suggest-popup');
      return !!(popup && !popup.classList.contains('hidden') && editorSuggestItems.length > 0);
    }

    function closeEditorSuggest() {
      if (editorSuggestHideTimer) {
        clearTimeout(editorSuggestHideTimer);
        editorSuggestHideTimer = null;
      }
      editorSuggestItems = [];
      editorSuggestIndex = 0;
      const popup = document.getElementById('editor-suggest-popup');
      if (popup) popup.classList.add('hidden');
    }

    function scheduleCloseEditorSuggest() {
      if (editorSuggestHideTimer) clearTimeout(editorSuggestHideTimer);
      editorSuggestHideTimer = setTimeout(() => {
        const codeEditor = document.getElementById('file-modal-code-editor');
        if (!codeEditor || document.activeElement !== codeEditor) {
          closeEditorSuggest();
        }
      }, 150);
    }

    function onModalEditorCursorMove() {
      if (isEditorSuggestOpen()) {
        updateEditorSuggestFromInput(false);
      }
    }

    function extractEditorIdentifiers(text, wordStart, cursorPos) {
      const symbolMap = new Map();
      const src = text || '';
      const addSym = (name, kind, weightBoost) => {
        if (!name || name.length < 2) return;
        const prev = symbolMap.get(name);
        if (!prev) {
          symbolMap.set(name, { name, kind, count: 1, boost: weightBoost || 0 });
        } else {
          prev.count += 1;
          if (kind && prev.kind === 'var' && kind !== 'var') prev.kind = kind;
          if ((weightBoost || 0) > prev.boost) prev.boost = weightBoost;
        }
      };

      const declPatterns = [
        { re: /(?:^|\n)\s*(?:async\s+)?def\s+([A-Za-z_][A-Za-z0-9_]*)/g, kind: 'fn', boost: 3 },
        { re: /(?:^|\n)\s*class\s+([A-Za-z_$][A-Za-z0-9_$]*)/g, kind: 'cls', boost: 3 },
        { re: /(?:^|\n)\s*(?:export\s+)?(?:async\s+)?function\*?\s+([A-Za-z_$][A-Za-z0-9_$]*)/g, kind: 'fn', boost: 3 },
        { re: /(?:^|\n)\s*(?:pub\s+)?(?:async\s+)?(?:fn|func)\s+(?:\([^)]*\)\s*)?([A-Za-z_][A-Za-z0-9_]*)/g, kind: 'fn', boost: 3 },
        { re: /(?:^|\n)\s*(?:pub\s+)?(?:struct|interface|type|enum)\s+([A-Za-z_$][A-Za-z0-9_$]*)/g, kind: 'cls', boost: 3 },
        { re: /(?:^|\n)\s*(?:export\s+)?(?:const|let|var|local|readonly)\s+([A-Za-z_$][A-Za-z0-9_$]*)/g, kind: 'var', boost: 2 },
        { re: /(?:^|\n)\s*([A-Za-z_][A-Za-z0-9_]*)\s*=(?!=)/g, kind: 'var', boost: 2 }
      ];
      for (const pat of declPatterns) {
        let m;
        while ((m = pat.re.exec(src)) !== null) {
          addSym(m[1], pat.kind, pat.boost);
        }
      }

      const idRe = /[A-Za-z_$][A-Za-z0-9_$]{1,}/g;
      let match;
      while ((match = idRe.exec(src)) !== null) {
        const idx = match.index;
        const tok = match[0];
        if (idx === wordStart && idx + tok.length === cursorPos) {
          continue;
        }
        addSym(tok, 'var', 0);
      }

      return symbolMap;
    }

    function collectEditorSuggestions(text, cursorPos, lang, manual = false) {
      const before = (text || '').slice(0, cursorPos);
      const wordMatch = before.match(/([A-Za-z_$][A-Za-z0-9_$]*)$/);
      if (!wordMatch) return { prefix: '', start: cursorPos, end: cursorPos, items: [] };

      const prefix = wordMatch[1];
      const wordStart = cursorPos - prefix.length;
      const afterDot = wordStart > 0 && before.charAt(wordStart - 1) === '.';
      if (!manual && prefix.length < (afterDot ? 1 : 2)) {
        return { prefix, start: wordStart, end: cursorPos, items: [] };
      }

      const lowerPrefix = prefix.toLowerCase();
      const symbolMap = extractEditorIdentifiers(text, wordStart, cursorPos);
      const seen = new Set();
      const candidates = [];

      for (const entry of symbolMap.values()) {
        if (entry.name === prefix && entry.count <= 1 && entry.boost === 0) continue;
        if (entry.name === prefix) continue;
        if (entry.name.toLowerCase().startsWith(lowerPrefix)) {
          seen.add(entry.name);
          candidates.push({
            name: entry.name,
            kind: entry.kind,
            exactCase: entry.name.startsWith(prefix) ? 1 : 0,
            isLocal: 1,
            score: entry.boost * 10 + Math.min(entry.count, 20)
          });
        }
      }

      const kwList = (lang && EDITOR_LANG_KEYWORDS[lang]) ? EDITOR_LANG_KEYWORDS[lang] : [];
      for (const kw of kwList) {
        if (kw === prefix || seen.has(kw)) continue;
        if (kw.toLowerCase().startsWith(lowerPrefix)) {
          seen.add(kw);
          candidates.push({
            name: kw,
            kind: 'kw',
            exactCase: kw.startsWith(prefix) ? 1 : 0,
            isLocal: 0,
            score: 1
          });
        }
      }

      candidates.sort((a, b) => {
        if (b.exactCase !== a.exactCase) return b.exactCase - a.exactCase;
        if (b.isLocal !== a.isLocal) return b.isLocal - a.isLocal;
        if (b.score !== a.score) return b.score - a.score;
        if (a.name.length !== b.name.length) return a.name.length - b.name.length;
        return a.name.localeCompare(b.name);
      });

      return {
        prefix,
        start: wordStart,
        end: cursorPos,
        items: candidates.slice(0, 10)
      };
    }

    function getTextareaCaretCoords(textarea, pos) {
      if (!textarea) return { left: 16, top: 24, lineHeight: 24 };
      if (!editorCaretMirror) {
        editorCaretMirror = document.createElement('div');
        editorCaretMirror.setAttribute('aria-hidden', 'true');
        editorCaretMirror.style.position = 'absolute';
        editorCaretMirror.style.visibility = 'hidden';
        editorCaretMirror.style.pointerEvents = 'none';
        editorCaretMirror.style.top = '0';
        editorCaretMirror.style.left = '0';
        editorCaretMirror.style.whiteSpace = 'pre';
        editorCaretMirror.style.overflow = 'hidden';
        editorCaretMirror.style.zIndex = '-1';
      }
      const container = textarea.parentElement;
      if (container && editorCaretMirror.parentElement !== container) {
        container.appendChild(editorCaretMirror);
      }
      const cs = window.getComputedStyle(textarea);
      const props = ['fontFamily', 'fontSize', 'fontWeight', 'letterSpacing', 'lineHeight', 'paddingTop', 'paddingRight', 'paddingBottom', 'paddingLeft', 'tabSize', 'boxSizing'];
      props.forEach((p) => { editorCaretMirror.style[p] = cs[p]; });
      editorCaretMirror.style.width = textarea.scrollWidth ? `${textarea.scrollWidth}px` : cs.width;

      const textBefore = (textarea.value || '').slice(0, pos);
      editorCaretMirror.textContent = textBefore;
      const marker = document.createElement('span');
      marker.textContent = '\u200b';
      editorCaretMirror.appendChild(marker);

      const lineHeight = parseFloat(cs.lineHeight) || 24;
      const left = marker.offsetLeft;
      const top = marker.offsetTop;
      return { left, top, lineHeight };
    }

    function renderEditorSuggestPopup() {
      const popup = document.getElementById('editor-suggest-popup');
      const listEl = document.getElementById('editor-suggest-list');
      const codeEditor = document.getElementById('file-modal-code-editor');
      const viewport = document.getElementById('file-modal-viewport');
      if (!popup || !listEl || !codeEditor) return;

      if (!editorSuggestItems.length || !isModalEditing) {
        popup.classList.add('hidden');
        return;
      }

      const prefixLen = Math.max(0, editorSuggestRange.end - editorSuggestRange.start);
      listEl.innerHTML = '';
      editorSuggestItems.forEach((item, idx) => {
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'editor-suggest-item' + (idx === editorSuggestIndex ? ' is-active' : '');
        btn.dataset.suggestIdx = String(idx);
        btn.onmousedown = (ev) => {
          ev.preventDefault();
          editorSuggestIndex = idx;
          acceptEditorSuggestSelection();
        };

        const nameWrap = document.createElement('span');
        nameWrap.className = 'truncate';
        const matchPart = document.createElement('span');
        matchPart.className = 'text-sky-300 font-semibold';
        matchPart.textContent = item.name.slice(0, prefixLen);
        const restPart = document.createElement('span');
        restPart.textContent = item.name.slice(prefixLen);
        nameWrap.appendChild(matchPart);
        nameWrap.appendChild(restPart);

        const badge = document.createElement('span');
        const kind = item.kind || 'var';
        badge.className = `editor-suggest-kind editor-suggest-kind-${kind}`;
        badge.textContent = kind;

        btn.appendChild(nameWrap);
        btn.appendChild(badge);
        listEl.appendChild(btn);
      });

      const coords = getTextareaCaretCoords(codeEditor, editorSuggestRange.start);
      popup.classList.remove('hidden');

      const popupWidth = popup.offsetWidth || 230;
      const popupHeight = popup.offsetHeight || 200;
      let left = Math.max(8, coords.left);
      let top = coords.top + coords.lineHeight + 4;

      if (viewport) {
        const maxLeft = viewport.scrollLeft + viewport.clientWidth - popupWidth - 20;
        if (left > maxLeft) left = Math.max(8, maxLeft);
        const visibleBottom = viewport.scrollTop + viewport.clientHeight;
        if (top + popupHeight > visibleBottom - 8 && coords.top - popupHeight - 4 >= viewport.scrollTop) {
          top = coords.top - popupHeight - 4;
        }
      }

      popup.style.left = `${left}px`;
      popup.style.top = `${top}px`;

      const activeRow = listEl.children[editorSuggestIndex];
      if (activeRow && typeof activeRow.scrollIntoView === 'function') {
        activeRow.scrollIntoView({ block: 'nearest' });
      }
    }

    function updateEditorSuggestFromInput(manual = false) {
      const codeEditor = document.getElementById('file-modal-code-editor');
      if (!codeEditor || !isModalEditing) {
        closeEditorSuggest();
        return;
      }
      if (codeEditor.selectionStart !== codeEditor.selectionEnd) {
        closeEditorSuggest();
        return;
      }
      const lang = getLanguageFromPath(currentModalFilePath);
      const res = collectEditorSuggestions(codeEditor.value, codeEditor.selectionStart, lang, manual);
      if (!res.items.length) {
        closeEditorSuggest();
        return;
      }
      editorSuggestItems = res.items;
      editorSuggestIndex = 0;
      editorSuggestRange = { start: res.start, end: res.end };
      renderEditorSuggestPopup();
    }

    function moveEditorSuggestSelection(delta) {
      if (!editorSuggestItems.length) return;
      const len = editorSuggestItems.length;
      editorSuggestIndex = (editorSuggestIndex + delta + len) % len;
      renderEditorSuggestPopup();
    }

    function acceptEditorSuggestSelection() {
      const codeEditor = document.getElementById('file-modal-code-editor');
      if (!codeEditor || !editorSuggestItems.length) return false;
      const chosen = editorSuggestItems[editorSuggestIndex];
      if (!chosen) return false;

      const before = codeEditor.value.slice(0, editorSuggestRange.start);
      const after = codeEditor.value.slice(editorSuggestRange.end);
      codeEditor.value = before + chosen.name + after;
      const nextPos = editorSuggestRange.start + chosen.name.length;
      codeEditor.selectionStart = codeEditor.selectionEnd = nextPos;
      closeEditorSuggest();
      renderModalCodeContent(codeEditor.value, currentModalFilePath);
      codeEditor.focus();
      return true;
    }

    function handleEditorKeydown(e) {
      if ((e.ctrlKey || e.metaKey) && (e.key === 's' || e.key === 'S')) {
        e.preventDefault();
        closeEditorSuggest();
        saveModalFile();
        return;
      }
      if ((e.ctrlKey || e.metaKey) && !e.altKey && (e.key === 'k' || e.key === 'K')) {
        e.preventDefault();
        closeEditorSuggest();
        const val = this.value || '';
        const selStart = this.selectionStart ?? 0;
        const selEnd = this.selectionEnd ?? selStart;
        let cutStart, cutEnd;
        if (selEnd > selStart) {
          cutStart = selStart;
          cutEnd = selEnd;
        } else {
          const lineStart = val.lastIndexOf('\n', selStart - 1) + 1;
          const nextNl = val.indexOf('\n', selStart);
          cutStart = lineStart;
          cutEnd = nextNl !== -1 ? nextNl + 1 : val.length;
        }
        const cutText = val.slice(cutStart, cutEnd);
        if (cutText && navigator.clipboard && navigator.clipboard.writeText) {
          navigator.clipboard.writeText(cutText).catch(() => {});
        }
        this.value = val.slice(0, cutStart) + val.slice(cutEnd);
        this.selectionStart = this.selectionEnd = cutStart;
        onModalEditorInput();
        return;
      }
      if ((e.ctrlKey || e.metaKey) && !e.altKey && (e.key === 'w' || e.key === 'W')) {
        e.preventDefault();
        e.stopPropagation();
        closeEditorSuggest();
        if (typeof openFileFindBar === 'function') openFileFindBar();
        return;
      }
      if ((e.ctrlKey || e.metaKey) && !e.altKey && (e.key === 'x' || e.key === 'X')) {
        e.preventDefault();
        closeEditorSuggest();
        cancelFileModalEditor();
        return;
      }
      if (e.ctrlKey && !e.altKey && !e.metaKey && (e.code === 'Space' || e.key === ' ')) {
        e.preventDefault();
        updateEditorSuggestFromInput(true);
        return;
      }
      if (isEditorSuggestOpen()) {
        if (e.key === 'ArrowDown') {
          e.preventDefault();
          moveEditorSuggestSelection(1);
          return;
        }
        if (e.key === 'ArrowUp') {
          e.preventDefault();
          moveEditorSuggestSelection(-1);
          return;
        }
        if (e.key === 'Tab' || (e.key === 'Enter' && !e.shiftKey && !e.ctrlKey && !e.metaKey)) {
          e.preventDefault();
          acceptEditorSuggestSelection();
          return;
        }
        if (e.key === 'Escape') {
          e.preventDefault();
          e.stopPropagation();
          closeEditorSuggest();
          return;
        }
      }
      if (e.key === 'Escape') {
        e.preventDefault();
        cancelFileModalEditor();
        return;
      }
      if (e.key === 'Tab') {
        e.preventDefault();
        const start = this.selectionStart;
        const end = this.selectionEnd;
        this.value = this.value.substring(0, start) + '  ' + this.value.substring(end);
        this.selectionStart = this.selectionEnd = start + 2;
        onModalEditorInput();
      }
    }

    function onModalEditorInput() {
      const codeEditor = document.getElementById('file-modal-code-editor');
      if (!codeEditor) return;
      renderModalCodeContent(codeEditor.value, currentModalFilePath);
      updateEditorSuggestFromInput(false);
    }

    function updateEditorLineCount() {
      onModalEditorInput();
    }

    function renderModalCodeContent(text, filePath) {
      const codeTextEl = document.getElementById('file-modal-code-text');
      const lineNumEl = document.getElementById('file-modal-line-numbers');
      const lineBadge = document.getElementById('file-modal-line-badge');
      const sizeBadge = document.getElementById('file-modal-size-badge');
      const metaLines = document.getElementById('file-modal-meta-lines');
      const metaSize = document.getElementById('file-modal-meta-size');

      const normalized = (text || '').replace(/\r\n/g, '\n').replace(/\r/g, '\n');
      const rawLines = normalized.split('\n');
      const hasTrailingNewline = normalized.endsWith('\n');
      const contentLines = (hasTrailingNewline && rawLines.length > 1) ? rawLines.slice(0, -1) : rawLines;
      const lineCount = normalized.length === 0 ? 0 : contentLines.length;
      const byteSize = new Blob([text || '']).size;

      if (lineBadge) lineBadge.textContent = `${lineCount} line${lineCount === 1 ? '' : 's'}`;
      if (sizeBadge) sizeBadge.textContent = formatBytes(byteSize);
      if (metaLines) metaLines.textContent = `Lines: ${lineCount}`;
      if (metaSize) metaSize.textContent = `Size: ${formatBytes(byteSize)}`;

      let lineNums = '';
      for (let i = 1; i <= Math.max(1, lineCount); i++) {
        lineNums += (i === 1 ? '' : '\n') + i;
      }
      if (lineNumEl) lineNumEl.textContent = lineNums;

      let displayCode = normalized;
      if (isModalEditing && displayCode.endsWith('\n')) {
        displayCode += ' ';
      } else if (!isModalEditing && hasTrailingNewline && rawLines.length > 1) {
        displayCode = normalized.slice(0, -1);
      }
      const detectedLang = getLanguageFromPath(filePath);

      if (codeTextEl) {
        if (typeof hljs !== 'undefined' && displayCode) {
          try {
            let highlightedVal = '';
            if (detectedLang && hljs.getLanguage(detectedLang)) {
              highlightedVal = hljs.highlight(displayCode, { language: detectedLang, ignoreIllegals: true }).value;
            } else {
              highlightedVal = hljs.highlightAuto(displayCode).value;
            }
            codeTextEl.innerHTML = `<code class="hljs ${detectedLang ? `language-${detectedLang}` : ''}">${highlightedVal}</code>`;
          } catch (err) {
            codeTextEl.textContent = displayCode;
          }
        } else {
          codeTextEl.textContent = displayCode;
        }
      }
    }

    async function toggleFileModalEditor(enable) {
      if (currentModalIsDir || !currentModalFilePath) return;
      if (window.IS_READONLY) {
        showToast('Cannot edit file in read-only mode');
        return;
      }
      if (enable !== false && !isModalEditing) {
        if (currentModalFileStartLine > 1 || (currentModalFileTotalLines > 0 && currentModalFileEndLine < currentModalFileTotalLines)) {
          showToast('Loading full file for editing...');
          await loadFullFileContent();
        }
      }

      isModalEditing = (enable !== undefined) ? !!enable : !isModalEditing;

      const editBtn = document.getElementById('file-modal-edit-btn');
      const nanoBtn = document.getElementById('file-modal-nano-btn');
      const saveBtn = document.getElementById('file-modal-save-btn');
      const cancelBtn = document.getElementById('file-modal-cancel-edit-btn');
      const copyBtn = document.getElementById('file-modal-copy-btn');
      const dlBtn = document.getElementById('file-modal-dl-btn');
      const viewModeGroup = document.getElementById('file-modal-view-mode');
      const openTabBtn = document.getElementById('file-modal-open-tab-btn');
      const codeTextEl = document.getElementById('file-modal-code-text');
      const codeEditor = document.getElementById('file-modal-code-editor');
      const metaEncoding = document.getElementById('file-modal-meta-encoding');

      const detectedLang = getLanguageFromPath(currentModalFilePath);
      const langLabel = getLanguageLabel(detectedLang, currentModalFilePath);
      const showImagesBtn = document.getElementById('file-modal-show-images-btn');
      const hideHeadersBtn = document.getElementById('file-modal-hide-headers-btn');
      const refsStrip = document.getElementById('file-modal-refs-strip');

      if (isModalEditing) {
        setFileModalViewMode('code');

        if (viewModeGroup) viewModeGroup.classList.add('hidden');
        if (openTabBtn) openTabBtn.classList.add('hidden');
        if (showImagesBtn) showImagesBtn.classList.add('hidden');
        if (hideHeadersBtn) hideHeadersBtn.classList.add('hidden');
        if (refsStrip) refsStrip.classList.add('hidden');
        if (editBtn) editBtn.classList.add('hidden');
        if (nanoBtn) nanoBtn.classList.add('hidden');
        if (copyBtn) copyBtn.classList.add('hidden');
        if (dlBtn) dlBtn.classList.add('hidden');
        if (saveBtn) saveBtn.classList.remove('hidden');
        if (cancelBtn) cancelBtn.classList.remove('hidden');

        if (codeEditor) {
          codeEditor.classList.remove('hidden');
          codeEditor.value = currentModalFileContent;
          onModalEditorInput();
          setTimeout(() => {
            codeEditor.focus();
          }, 50);
        }
        if (codeTextEl) {
          codeTextEl.style.pointerEvents = 'none';
        }

        if (metaEncoding) metaEncoding.textContent = `Mode: Editing (${langLabel})`;
      } else {
        if (saveBtn) saveBtn.classList.add('hidden');
        if (cancelBtn) cancelBtn.classList.add('hidden');
        if (editBtn) editBtn.classList.remove('hidden');
        if (nanoBtn) nanoBtn.classList.remove('hidden');
        if (copyBtn) copyBtn.classList.remove('hidden');
        if (dlBtn) dlBtn.classList.remove('hidden');
        if (showImagesBtn && currentModalFilePath) {
          showImagesBtn.classList.remove('hidden');
          updateShowImagesButtonUI();
        }
        if (hideHeadersBtn && currentModalFilePath) {
          hideHeadersBtn.classList.remove('hidden');
          updateHideImageHeadersUI();
        }

        const isHtml = currentModalFileType === 'html';
        const isMd = currentModalFileType === 'markdown';
        if ((isHtml || isMd) && viewModeGroup) {
          viewModeGroup.classList.remove('hidden');
          viewModeGroup.classList.add('flex');
          if (isHtml && openTabBtn) openTabBtn.classList.remove('hidden');
        }

        if (codeEditor) codeEditor.classList.add('hidden');
        closeEditorSuggest();
        if (codeTextEl) {
          codeTextEl.style.pointerEvents = 'auto';
        }

        renderModalCodeContent(currentModalFileContent, currentModalFilePath);
        enhanceCodeAndRefsPreview(currentModalFileContent, currentModalFilePath, currentModalFileTabId);
        if (metaEncoding) metaEncoding.textContent = `Mode: Source Code (${langLabel})`;
      }
    }

    function cancelFileModalEditor() {
      toggleFileModalEditor(false);
    }

    async function saveModalFile() {
      if (!isModalEditing || !currentModalFilePath) return;
      const codeEditor = document.getElementById('file-modal-code-editor');
      const saveBtn = document.getElementById('file-modal-save-btn');
      if (!codeEditor) return;

      const newContent = codeEditor.value;
      const origBtnHtml = saveBtn ? saveBtn.innerHTML : '';
      if (saveBtn) {
        saveBtn.disabled = true;
        saveBtn.innerHTML = '<span>⟳</span> <span>Saving...</span>';
      }

      try {
        const payload = {
          file: currentModalFilePath,
          content: newContent,
          tab: currentModalFileTabId || activeTabId
        };
        const tokenParam = sessionToken ? `?token=${encodeURIComponent(sessionToken)}` : '';
        const res = await fetch(`/api/save${tokenParam}`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload)
        });

        const data = await res.json();
        if (!res.ok || !data.success) {
          throw new Error(data.error || `HTTP ${res.status}: Failed to save file`);
        }

        currentModalFileContent = newContent;
        const fileName = currentModalFilePath.split('/').pop() || currentModalFilePath;
        showToast(`Saved ${fileName}`);

        const isHtml = currentModalFileType === 'html';
        const isMd = currentModalFileType === 'markdown';
        if (isHtml) {
          const previewFrame = document.getElementById('file-modal-preview-frame');
          if (previewFrame) {
            previewFrame.removeAttribute('srcdoc');
            previewFrame.srcdoc = rewriteHtmlPreviewContent(newContent, currentModalFilePath, currentModalFileTabId);
          }
        } else if (isMd) {
          const mdBody = document.getElementById('file-modal-markdown-body');
          if (mdBody) {
            mdBody.innerHTML = renderMarkdownContent(newContent);
            enhanceMarkdownPreview(mdBody, currentModalFilePath, currentModalFileTabId);
          }
        }

        toggleFileModalEditor(false);
        enhanceCodeAndRefsPreview(newContent, currentModalFilePath, currentModalFileTabId);
      } catch (err) {
        showToast('Save failed: ' + (err.message || 'Unknown error'));
      } finally {
        if (saveBtn) {
          saveBtn.disabled = false;
          saveBtn.innerHTML = origBtnHtml;
        }
      }
    }

    function openModalFileInBrowser() {
      if (!currentModalFilePath) return;
      const fileParam = `file=${encodeURIComponent(currentModalFilePath)}`;
      const tabParam = currentModalFileTabId ? `tab=${encodeURIComponent(currentModalFileTabId)}` : '';
      const tokenParam = sessionToken ? `token=${encodeURIComponent(sessionToken)}` : '';
      const qs = [fileParam, tabParam, tokenParam, 'raw=1'].filter(Boolean).join('&');
      const url = `/api/view?${qs}`;
      window.open(url, '_blank');
    }

    function openModalDirInTab() {
      if (!currentModalDirPath) return;
      const parts = currentModalDirPath.split('/').filter(Boolean);
      const dirName = parts.pop() || currentModalDirPath;
      closeFileContentModal(true);
      openTabWithCommand(`cd ${dirName}`, `cd ${quoteShellArg(currentModalDirPath)}`);
    }

    async function openFolderInModal(path, tabId) {
      if (!path) return;
      path = cleanCandidatePath(path);
      hideFileHoverMenu();
      closeImagePreviewModal(false, true);
      if (!isRestoringModalHistory) {
        modalNavStack = [];
      }

      currentModalIsDir = true;
      currentModalDirPath = path;
      modalParentDirPath = null;
      mediaModalParentDirPath = null;
      currentModalFileTabId = tabId || activeTabId;
      currentModalFilePath = '';
      currentModalFileContent = '';
      currentModalFileType = 'text';
      updateModalBackButtons();
      const showImagesBtn = document.getElementById('file-modal-show-images-btn');
      if (showImagesBtn) showImagesBtn.classList.add('hidden');
      const hideHeadersBtn = document.getElementById('file-modal-hide-headers-btn');
      if (hideHeadersBtn) hideHeadersBtn.classList.add('hidden');
      const refsStrip = document.getElementById('file-modal-refs-strip');
      if (refsStrip) refsStrip.classList.add('hidden');

      const modal = document.getElementById('file-content-modal');
      const titleEl = document.getElementById('file-modal-title');
      const pathEl = document.getElementById('file-modal-path');
      const iconEl = document.getElementById('file-modal-icon');
      const lineBadge = document.getElementById('file-modal-line-badge');
      const sizeBadge = document.getElementById('file-modal-size-badge');
      const spinner = document.getElementById('file-modal-spinner');
      const errorEl = document.getElementById('file-modal-error');
      const errorMsg = document.getElementById('file-modal-error-msg');
      const codeWrap = document.getElementById('file-modal-code-wrap');
      const previewWrap = document.getElementById('file-modal-preview-wrap');
      const mdWrap = document.getElementById('file-modal-markdown-wrap');
      const dirWrap = document.getElementById('file-modal-dir-wrap');
      const viewModeGroup = document.getElementById('file-modal-view-mode');
      const openTabBtn = document.getElementById('file-modal-open-tab-btn');
      const cdBtn = document.getElementById('file-modal-cd-btn');
      const editBtn = document.getElementById('file-modal-edit-btn');
      const nanoBtn = document.getElementById('file-modal-nano-btn');
      const saveBtn = document.getElementById('file-modal-save-btn');
      const cancelBtn = document.getElementById('file-modal-cancel-edit-btn');
      const copyBtn = document.getElementById('file-modal-copy-btn');
      const dlBtn = document.getElementById('file-modal-dl-btn');
      const metaLines = document.getElementById('file-modal-meta-lines');
      const metaSize = document.getElementById('file-modal-meta-size');
      const metaEncoding = document.getElementById('file-modal-meta-encoding');

      const parts = path.split('/').filter(Boolean);
      const dirName = parts.pop() || path;
      if (titleEl) titleEl.textContent = dirName.endsWith('/') ? dirName : (dirName + '/');
      if (pathEl) pathEl.textContent = path;
      if (iconEl) iconEl.textContent = '📁';
      if (lineBadge) lineBadge.classList.add('hidden');
      if (sizeBadge) sizeBadge.classList.add('hidden');
      if (modal) modal.classList.remove('hidden');

      const binaryWrap = document.getElementById('file-modal-binary-wrap');
      if (binaryWrap) binaryWrap.classList.add('hidden');

      // Hide file-only toolbar elements, show dir elements
      if (viewModeGroup) { viewModeGroup.classList.add('hidden'); viewModeGroup.classList.remove('flex'); }
      if (openTabBtn) openTabBtn.classList.add('hidden');
      if (cdBtn) cdBtn.classList.remove('hidden');
      if (editBtn) editBtn.classList.add('hidden');
      if (nanoBtn) nanoBtn.classList.add('hidden');
      if (saveBtn) saveBtn.classList.add('hidden');
      if (cancelBtn) cancelBtn.classList.add('hidden');
      if (copyBtn) copyBtn.classList.add('hidden');
      if (dlBtn) dlBtn.classList.add('hidden');

      // Hide file content panels, show dir panel
      const dbWrap = document.getElementById('file-modal-db-wrap');
      if (dbWrap) dbWrap.classList.add('hidden');
      if (codeWrap) codeWrap.classList.add('hidden');
      if (previewWrap) previewWrap.classList.add('hidden');
      if (mdWrap) mdWrap.classList.add('hidden');
      if (dirWrap) dirWrap.classList.remove('hidden');

      if (spinner) spinner.classList.remove('hidden');
      if (errorEl) errorEl.classList.add('hidden');

      if (metaEncoding) metaEncoding.textContent = 'Mode: Directory Browser';

      try {
        const { ok, status, data } = await fetchSuggestData({
          dir: path,
          tab: tabId || activeTabId || undefined
        });
        if (!ok || !data) throw new Error(`HTTP ${status}: Failed to list directory`);
        if (!data.success) throw new Error(data.error || 'Failed to list directory');

        currentModalDirPath = data.dir || path;
        if (pathEl) pathEl.textContent = currentModalDirPath;
        buildBreadcrumb(currentModalDirPath);
        updateBookmarkStarUI();
        currentDirRawItems = data.items || [];
        currentDirDepthItems = [];
        currentDirLoadedDepth = 1;
        updateDirControlsUI();
        applyDirFiltersAndRender();
        setupDirDragAndDrop();
      } catch (err) {
        if (errorEl) errorEl.classList.remove('hidden');
        if (errorMsg) errorMsg.textContent = err.message || 'Unable to list directory';
      } finally {
        if (spinner) spinner.classList.add('hidden');
      }
    }

    let currentDirRawItems = [];
    let currentDirDepthItems = [];
    let currentDirLoadedDepth = 1;
    let showDirDotfiles = false;
    try {
      showDirDotfiles = localStorage.getItem('fire_ssh_show_dotfiles') === 'true';
    } catch (e) {}
    let dirSortBy = 'name-asc';
    try {
      dirSortBy = localStorage.getItem('fire_ssh_dir_sort') || 'name-asc';
    } catch (e) {}
    let dirViewMode = 'grid';
    try {
      dirViewMode = localStorage.getItem('fire_ssh_dir_view_mode') || 'grid';
    } catch (e) {}
    let dirBookmarks = [];
    try {
      dirBookmarks = JSON.parse(localStorage.getItem('fire_ssh_bookmarks') || '[]');
    } catch (e) {}
    let dirSearchQuery = '';
    let dirSearchDepth = 1;
    let dirSearchDebounceTimer = null;

    function downloadFilePath(p) {
      if (!p) return;
      const dlUrl = buildImageUrl(p, currentModalFileTabId, true);
      const a = document.createElement('a');
      a.href = dlUrl;
      document.body.appendChild(a);
      a.click();
      setTimeout(() => {
        try { document.body.removeChild(a); } catch (e) {}
      }, 100);
    }

    function toggleDirViewMode() {
      dirViewMode = dirViewMode === 'list' ? 'grid' : 'list';
      try {
        localStorage.setItem('fire_ssh_dir_view_mode', dirViewMode);
      } catch (e) {}
      updateDirControlsUI();
      applyDirFiltersAndRender();
    }

    function isCurrentDirBookmarked() {
      if (!currentModalDirPath) return false;
      return dirBookmarks.includes(currentModalDirPath);
    }

    function toggleCurrentDirBookmark() {
      if (!currentModalDirPath) return;
      const idx = dirBookmarks.indexOf(currentModalDirPath);
      if (idx >= 0) {
        dirBookmarks.splice(idx, 1);
        showToast('Bookmark removed');
      } else {
        dirBookmarks.push(currentModalDirPath);
        showToast('Folder bookmarked');
      }
      try {
        localStorage.setItem('fire_ssh_bookmarks', JSON.stringify(dirBookmarks));
      } catch (e) {}
      updateBookmarkStarUI();
    }

    function updateBookmarkStarUI() {
      const btn = document.getElementById('file-modal-dir-bookmark-btn');
      if (!btn) return;
      if (isCurrentDirBookmarked()) {
        btn.textContent = '⭐';
        btn.className = 'text-amber-400 text-sm px-1 transition cursor-pointer';
        btn.title = 'Remove bookmark';
      } else {
        btn.textContent = '☆';
        btn.className = 'text-slate-500 hover:text-amber-400 text-sm px-1 transition cursor-pointer';
        btn.title = 'Bookmark current folder';
      }
    }

    function toggleDirBookmarksMenu() {
      const menu = document.getElementById('file-modal-dir-bookmarks-menu');
      if (!menu) return;
      const isHidden = menu.classList.contains('hidden');
      closeDirNewMenu();
      if (isHidden) {
        renderBookmarksMenu();
        menu.classList.remove('hidden');
      } else {
        menu.classList.add('hidden');
      }
    }

    function closeDirBookmarksMenu() {
      const menu = document.getElementById('file-modal-dir-bookmarks-menu');
      if (menu) menu.classList.add('hidden');
    }

    function toggleDirNewMenu() {
      const menu = document.getElementById('file-modal-dir-new-menu');
      if (!menu) return;
      const isHidden = menu.classList.contains('hidden');
      closeDirBookmarksMenu();
      if (isHidden) {
        menu.classList.remove('hidden');
      } else {
        menu.classList.add('hidden');
      }
    }

    function closeDirNewMenu() {
      const menu = document.getElementById('file-modal-dir-new-menu');
      if (menu) menu.classList.add('hidden');
    }

    function renderBookmarksMenu() {
      const shortcutsList = document.getElementById('file-modal-dir-shortcuts-list');
      const bookmarksList = document.getElementById('file-modal-dir-bookmarks-list');
      if (!shortcutsList || !bookmarksList) return;

      shortcutsList.innerHTML = '';
      bookmarksList.innerHTML = '';

      const shortcuts = [
        { name: 'Root (/)', path: '/' },
        { name: 'Home (/root)', path: '/root' },
        { name: 'Logs (/var/log)', path: '/var/log' },
        { name: 'Config (/etc)', path: '/etc' },
        { name: 'Temp (/tmp)', path: '/tmp' }
      ];

      const curTab = getActiveTab();
      if (curTab && curTab.cwd && !shortcuts.some(s => s.path === curTab.cwd)) {
        shortcuts.unshift({ name: `Tab CWD (${curTab.cwd.split('/').pop() || '/'})`, path: curTab.cwd });
      }

      shortcuts.forEach(s => {
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'w-full text-left px-2 py-1 rounded hover:bg-slate-800 text-slate-300 hover:text-white flex items-center justify-between text-xs cursor-pointer';
        btn.innerHTML = `<span class="truncate">${escapeHtml(s.name)}</span><span class="text-[10px] text-slate-500 font-mono truncate max-w-[7rem] ml-1">${escapeHtml(s.path)}</span>`;
        btn.onclick = () => {
          closeDirBookmarksMenu();
          openFolderInModal(s.path, currentModalFileTabId);
        };
        shortcutsList.appendChild(btn);
      });

      if (dirBookmarks.length === 0) {
        const empty = document.createElement('div');
        empty.className = 'text-[11px] text-slate-500 italic px-2 py-1';
        empty.textContent = 'No pinned bookmarks. Click ☆ to pin.';
        bookmarksList.appendChild(empty);
      } else {
        dirBookmarks.forEach(bm => {
          const row = document.createElement('div');
          row.className = 'w-full flex items-center justify-between px-2 py-1 rounded hover:bg-slate-800 text-slate-300 hover:text-white text-xs group cursor-pointer';

          const link = document.createElement('span');
          link.className = 'truncate flex-1 font-mono text-[11px]';
          link.textContent = bm;
          link.title = bm;
          link.onclick = () => {
            closeDirBookmarksMenu();
            openFolderInModal(bm, currentModalFileTabId);
          };

          const del = document.createElement('button');
          del.type = 'button';
          del.textContent = '✕';
          del.className = 'text-slate-500 hover:text-red-400 px-1 opacity-0 group-hover:opacity-100 transition cursor-pointer text-xs ml-1';
          del.title = 'Remove pin';
          del.onclick = (e) => {
            e.stopPropagation();
            const idx = dirBookmarks.indexOf(bm);
            if (idx >= 0) dirBookmarks.splice(idx, 1);
            try { localStorage.setItem('fire_ssh_bookmarks', JSON.stringify(dirBookmarks)); } catch(e){}
            updateBookmarkStarUI();
            renderBookmarksMenu();
          };

          row.appendChild(link);
          row.appendChild(del);
          bookmarksList.appendChild(row);
        });
      }
    }

    let currentPromptConfirmHandler = null;

    function showFileModalPrompt({ title, desc, defaultValue = '', placeholder = '', confirmLabel = 'Confirm', isDanger = false, isConfirmOnly = false, onConfirm }) {
      const dialog = document.getElementById('file-modal-prompt-dialog');
      const titleEl = document.getElementById('file-modal-prompt-title');
      const descEl = document.getElementById('file-modal-prompt-desc');
      const inputEl = document.getElementById('file-modal-prompt-input');
      const confirmBtn = document.getElementById('file-modal-prompt-confirm-btn');
      if (!dialog || !confirmBtn) return;

      if (titleEl) titleEl.textContent = title;
      if (descEl) descEl.textContent = desc;
      if (inputEl) {
        inputEl.style.display = isConfirmOnly ? 'none' : 'block';
        inputEl.value = defaultValue;
        inputEl.placeholder = placeholder || '';
      }
      confirmBtn.textContent = confirmLabel;
      confirmBtn.className = isDanger
        ? 'px-3 py-1.5 rounded-xl bg-red-600 hover:bg-red-700 text-white font-medium transition cursor-pointer'
        : 'px-3 py-1.5 rounded-xl bg-sky-500 hover:bg-sky-600 text-white font-medium transition cursor-pointer';

      currentPromptConfirmHandler = () => {
        const val = inputEl ? inputEl.value.trim() : '';
        if (!isConfirmOnly && !val) return;
        closeFileModalPrompt();
        if (typeof onConfirm === 'function') {
          onConfirm(val);
        }
      };

      confirmBtn.onclick = currentPromptConfirmHandler;
      if (inputEl) {
        inputEl.onkeydown = (e) => {
          if (e.key === 'Enter') {
            e.preventDefault();
            currentPromptConfirmHandler();
          } else if (e.key === 'Escape') {
            e.preventDefault();
            closeFileModalPrompt();
          }
        };
      }

      dialog.classList.remove('hidden');
      if (inputEl && !isConfirmOnly) {
        setTimeout(() => {
          inputEl.focus();
          inputEl.select();
        }, 50);
      }
    }

    function closeFileModalPrompt() {
      const dialog = document.getElementById('file-modal-prompt-dialog');
      if (dialog) dialog.classList.add('hidden');
      currentPromptConfirmHandler = null;
    }

    function promptCreateDirItem(type) {
      closeDirNewMenu();
      const isFolder = type === 'folder';
      showFileModalPrompt({
        title: isFolder ? 'Create New Folder' : 'Create New File',
        desc: `Enter name for new ${isFolder ? 'folder' : 'file'} in ${currentModalDirPath}:`,
        placeholder: isFolder ? 'my-folder' : 'untitled.txt',
        confirmLabel: 'Create',
        onConfirm: async (name) => {
          if (!name) return;
          const targetPath = (currentModalDirPath.replace(/\/+$/, '') || '') + '/' + name;
          try {
            const res = await fetch('/api/file-op', {
              method: 'POST',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({
                op: isFolder ? 'mkdir' : 'touch',
                path: targetPath,
                tab: currentModalFileTabId || activeTabId
              })
            });
            const data = await res.json();
            if (data.success) {
              showToast(`${isFolder ? 'Folder' : 'File'} created`);
              openFolderInModal(currentModalDirPath, currentModalFileTabId);
            } else {
              alert(data.error || 'Operation failed');
            }
          } catch (err) {
            alert(err.message || 'Network error');
          }
        }
      });
    }

    function promptRenameDirItem(fullPath, currentName) {
      showFileModalPrompt({
        title: 'Rename',
        desc: `Rename "${currentName}":`,
        defaultValue: currentName,
        confirmLabel: 'Rename',
        onConfirm: async (newName) => {
          if (!newName || newName === currentName) return;
          try {
            const res = await fetch('/api/file-op', {
              method: 'POST',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({
                op: 'rename',
                path: fullPath,
                new_name: newName,
                tab: currentModalFileTabId || activeTabId
              })
            });
            const data = await res.json();
            if (data.success) {
              showToast('Renamed successfully');
              openFolderInModal(currentModalDirPath, currentModalFileTabId);
            } else {
              alert(data.error || 'Rename failed');
            }
          } catch (err) {
            alert(err.message || 'Network error');
          }
        }
      });
    }

    function promptDeleteDirItem(fullPath, isDir) {
      const name = fullPath.split('/').pop() || fullPath;
      showFileModalPrompt({
        title: isDir ? 'Delete Folder' : 'Delete File',
        desc: `Are you sure you want to permanently delete "${name}"? This cannot be undone.`,
        isConfirmOnly: true,
        isDanger: true,
        confirmLabel: 'Delete',
        onConfirm: async () => {
          try {
            const res = await fetch('/api/file-op', {
              method: 'POST',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({
                op: 'delete',
                path: fullPath,
                tab: currentModalFileTabId || activeTabId
              })
            });
            const data = await res.json();
            if (data.success) {
              showToast(`${isDir ? 'Folder' : 'File'} deleted`);
              openFolderInModal(currentModalDirPath, currentModalFileTabId);
            } else {
              alert(data.error || 'Delete failed');
            }
          } catch (err) {
            alert(err.message || 'Network error');
          }
        }
      });
    }

    async function duplicateDirItem(fullPath) {
      try {
        const res = await fetch('/api/file-op', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            op: 'duplicate',
            path: fullPath,
            tab: currentModalFileTabId || activeTabId
          })
        });
        const data = await res.json();
        if (data.success) {
          showToast('Duplicated successfully');
          openFolderInModal(currentModalDirPath, currentModalFileTabId);
        } else {
          alert(data.error || 'Duplicate failed');
        }
      } catch (err) {
        alert(err.message || 'Network error');
      }
    }

    let dirDragSetupDone = false;
    function setupDirDragAndDrop() {
      if (dirDragSetupDone) return;
      const dirWrap = document.getElementById('file-modal-dir-wrap');
      const dropOverlay = document.getElementById('file-modal-dir-drop-overlay');
      const dropTarget = document.getElementById('file-modal-dir-drop-target');
      if (!dirWrap || !dropOverlay) return;
      dirDragSetupDone = true;

      let dragCounter = 0;

      dirWrap.addEventListener('dragenter', (e) => {
        e.preventDefault();
        dragCounter++;
        if (dropOverlay && currentModalDirPath) {
          if (dropTarget) dropTarget.textContent = currentModalDirPath;
          dropOverlay.classList.remove('hidden');
        }
      });

      dirWrap.addEventListener('dragover', (e) => {
        e.preventDefault();
      });

      dirWrap.addEventListener('dragleave', (e) => {
        e.preventDefault();
        dragCounter--;
        if (dragCounter <= 0) {
          dragCounter = 0;
          if (dropOverlay) dropOverlay.classList.add('hidden');
        }
      });

      dirWrap.addEventListener('drop', async (e) => {
        e.preventDefault();
        dragCounter = 0;
        if (dropOverlay) dropOverlay.classList.add('hidden');
        const files = e.dataTransfer.files;
        if (!files || files.length === 0 || !currentModalDirPath) return;

        showToast(`Uploading ${files.length} file(s)...`);
        for (let i = 0; i < files.length; i++) {
          const file = files[i];
          const formData = new FormData();
          formData.append('file', file, file.name);
          try {
            const tabParam = (currentModalFileTabId || activeTabId) ? `tab=${encodeURIComponent(currentModalFileTabId || activeTabId)}` : '';
            const tokenParam = sessionToken ? `token=${encodeURIComponent(sessionToken)}` : '';
            const destParam = `dest=${encodeURIComponent(currentModalDirPath)}`;
            const nameParam = `name=${encodeURIComponent(file.name)}`;
            const qs = [destParam, nameParam, tabParam, tokenParam].filter(Boolean).join('&');
            await fetch(`/api/upload?${qs}`, {
              method: 'POST',
              body: formData
            });
          } catch (err) {}
        }
        showToast('Upload completed');
        openFolderInModal(currentModalDirPath, currentModalFileTabId);
      });
    }

    function fuzzyMatch(pattern, text) {
      if (!pattern) return 0;
      pattern = pattern.toLowerCase();
      text = text.toLowerCase();
      let pIdx = 0;
      let score = 0;
      let prevMatchIdx = -1;
      for (let tIdx = 0; tIdx < text.length && pIdx < pattern.length; tIdx++) {
        if (text[tIdx] === pattern[pIdx]) {
          score += 1;
          if (prevMatchIdx !== -1 && tIdx === prevMatchIdx + 1) {
            score += 3;
          }
          if (tIdx === 0 || text[tIdx - 1] === '/' || text[tIdx - 1] === '.' || text[tIdx - 1] === '_' || text[tIdx - 1] === '-') {
            score += 5;
          }
          prevMatchIdx = tIdx;
          pIdx++;
        }
      }
      return pIdx === pattern.length ? score : null;
    }

    function toggleDirDotfiles() {
      showDirDotfiles = !showDirDotfiles;
      try {
        localStorage.setItem('fire_ssh_show_dotfiles', showDirDotfiles ? 'true' : 'false');
      } catch (e) {}
      updateDirControlsUI();
      applyDirFiltersAndRender();
    }

    function onDirSortChange(val) {
      dirSortBy = val || 'name-asc';
      try {
        localStorage.setItem('fire_ssh_dir_sort', dirSortBy);
      } catch (e) {}
      applyDirFiltersAndRender();
    }

    function toggleDirSearchDepth() {
      dirSearchDepth = dirSearchDepth === 1 ? 3 : 1;
      updateDirControlsUI();
      if (dirSearchDepth === 3 && currentDirLoadedDepth < 3 && currentModalDirPath) {
        fetchDirDepthItems(currentModalDirPath).then(() => {
          applyDirFiltersAndRender();
        });
      } else {
        applyDirFiltersAndRender();
      }
    }

    async function fetchDirDepthItems(dirPath) {
      const spinner = document.getElementById('file-modal-spinner');
      if (spinner) spinner.classList.remove('hidden');
      try {
        const { ok, data } = await fetchSuggestData({
          dir: dirPath,
          depth: 3,
          tab: currentModalFileTabId || activeTabId || undefined
        });
        if (!ok || !data) return;
        if (data.success && Array.isArray(data.items)) {
          currentDirDepthItems = data.items;
          currentDirLoadedDepth = 3;
        }
      } catch (e) {
      } finally {
        if (spinner) spinner.classList.add('hidden');
      }
    }

    function onDirSearchInput() {
      const searchInput = document.getElementById('file-modal-dir-search');
      const clearBtn = document.getElementById('file-modal-dir-search-clear');
      if (!searchInput) return;
      dirSearchQuery = searchInput.value;
      if (clearBtn) {
        clearBtn.classList.toggle('hidden', !dirSearchQuery);
      }
      clearTimeout(dirSearchDebounceTimer);
      dirSearchDebounceTimer = setTimeout(async () => {
        if (dirSearchDepth === 3 && currentDirLoadedDepth < 3 && dirSearchQuery.trim() && currentModalDirPath) {
          await fetchDirDepthItems(currentModalDirPath);
        }
        applyDirFiltersAndRender();
      }, 150);
    }

    function onDirSearchKeydown(e) {
      if (e.key === 'Escape') {
        e.stopPropagation();
        if (dirSearchQuery) {
          clearDirSearch();
        } else {
          closeFileContentModal();
        }
      }
    }

    function clearDirSearch() {
      const searchInput = document.getElementById('file-modal-dir-search');
      const clearBtn = document.getElementById('file-modal-dir-search-clear');
      if (searchInput) searchInput.value = '';
      if (clearBtn) clearBtn.classList.add('hidden');
      dirSearchQuery = '';
      applyDirFiltersAndRender();
      if (searchInput) searchInput.focus();
    }

    function updateDirControlsUI() {
      const dotfileBtn = document.getElementById('file-modal-dir-dotfiles-btn');
      const dotfileLabel = document.getElementById('file-modal-dir-dotfiles-label');
      if (dotfileBtn && dotfileLabel) {
        if (showDirDotfiles) {
          dotfileBtn.className = 'px-2 py-1 rounded-lg text-xs font-mono border transition flex items-center gap-1 bg-amber-500/20 text-amber-300 border-amber-500/40 cursor-pointer shadow-sm';
          dotfileLabel.textContent = 'Dotfiles: ON';
        } else {
          dotfileBtn.className = 'px-2 py-1 rounded-lg text-xs font-mono border transition flex items-center gap-1 bg-slate-950/80 text-slate-400 border-slate-800 hover:text-slate-200 cursor-pointer';
          dotfileLabel.textContent = 'Hidden';
        }
      }

      const depthBtn = document.getElementById('file-modal-dir-depth-btn');
      const depthLabel = document.getElementById('file-modal-dir-depth-label');
      if (depthBtn && depthLabel) {
        if (dirSearchDepth === 3) {
          depthBtn.className = 'px-2 py-1 rounded-lg text-xs font-mono border transition flex items-center gap-1 bg-sky-500/20 text-sky-300 border-sky-500/40 cursor-pointer shadow-sm';
          depthLabel.textContent = 'D:3 (Deep)';
        } else {
          depthBtn.className = 'px-2 py-1 rounded-lg text-xs font-mono border transition flex items-center gap-1 bg-slate-950/80 text-slate-400 border-slate-800 hover:text-slate-200 cursor-pointer';
          depthLabel.textContent = 'D:1';
        }
      }

      const sortSelect = document.getElementById('file-modal-dir-sort-select');
      if (sortSelect && dirSortBy) {
        sortSelect.value = dirSortBy;
      }

      const viewBtn = document.getElementById('file-modal-dir-view-btn');
      const viewIcon = document.getElementById('file-modal-dir-view-icon');
      if (viewBtn && viewIcon) {
        if (dirViewMode === 'list') {
          viewIcon.textContent = '⊞';
          viewBtn.title = 'Switch to Grid View';
          viewBtn.className = 'px-2 py-1 rounded-lg text-xs font-mono border transition flex items-center gap-1 bg-sky-500/20 text-sky-300 border-sky-500/40 cursor-pointer shadow-sm';
        } else {
          viewIcon.textContent = '☰';
          viewBtn.title = 'Switch to List View';
          viewBtn.className = 'px-2 py-1 rounded-lg text-xs font-mono border transition flex items-center gap-1 bg-slate-950/80 text-slate-400 border-slate-800 hover:text-slate-200 cursor-pointer';
        }
      }

      updateBookmarkStarUI();
    }

    function applyDirFiltersAndRender() {
      const isDeep = dirSearchDepth === 3 && currentDirLoadedDepth === 3 && dirSearchQuery.trim() !== '';
      const sourceItems = isDeep ? currentDirDepthItems : currentDirRawItems;
      const query = dirSearchQuery.trim();
      const qLower = query.toLowerCase();
      const queryAllowsDotfiles = qLower.startsWith('.');

      let filtered = sourceItems.filter(item => {
        const itemName = item.name || '';
        if (!showDirDotfiles && !queryAllowsDotfiles && (itemName.startsWith('.') || (item.rel_path && item.rel_path.split('/').some(p => p.startsWith('.'))))) {
          return false;
        }

        if (query) {
          const matchTarget = item.rel_path || itemName;
          const score = fuzzyMatch(qLower, matchTarget);
          if (score === null) return false;
          item._fuzzyScore = score;
        } else {
          item._fuzzyScore = 0;
        }
        return true;
      });

      filtered.sort((a, b) => {
        if (query && a._fuzzyScore !== b._fuzzyScore) {
          return b._fuzzyScore - a._fuzzyScore;
        }
        if (a.is_dir !== b.is_dir) {
          return a.is_dir ? -1 : 1;
        }
        if (dirSortBy === 'name-desc') {
          return (b.name || '').localeCompare(a.name || '', undefined, { sensitivity: 'base' });
        }
        if (dirSortBy === 'size-desc') {
          return (b.size || 0) - (a.size || 0);
        }
        if (dirSortBy === 'size-asc') {
          return (a.size || 0) - (b.size || 0);
        }
        if (dirSortBy === 'date-desc') {
          return (b.mtime || 0) - (a.mtime || 0);
        }
        if (dirSortBy === 'type') {
          const extA = ((a.name || '').split('.').pop() || '').toLowerCase();
          const extB = ((b.name || '').split('.').pop() || '').toLowerCase();
          const cmp = extA.localeCompare(extB);
          if (cmp !== 0) return cmp;
          return (a.name || '').localeCompare(b.name || '', undefined, { sensitivity: 'base' });
        }
        return (a.name || '').localeCompare(b.name || '', undefined, { sensitivity: 'base' });
      });

      renderDirListing(filtered, currentModalDirPath);

      const metaLines = document.getElementById('file-modal-meta-lines');
      if (metaLines) {
        const total = sourceItems.length;
        const shown = filtered.length;
        const hidden = total - shown;
        if (query) {
          metaLines.textContent = `${shown} match${shown !== 1 ? 'es' : ''} (depth ${dirSearchDepth})`;
        } else if (hidden > 0) {
          metaLines.textContent = `${shown} item${shown !== 1 ? 's' : ''} (${hidden} hidden)`;
        } else {
          metaLines.textContent = `${shown} item${shown !== 1 ? 's' : ''}`;
        }
      }
    }

    function buildBreadcrumb(dirPath) {
      const breadcrumb = document.getElementById('file-modal-breadcrumb');
      if (!breadcrumb) return;
      breadcrumb.innerHTML = '';

      if (!dirPath) return;

      const isAbs = dirPath.startsWith('/');
      const cleanPath = dirPath.replace(/\/+$/, '');
      const parts = cleanPath.split('/').filter(Boolean);

      const items = [];
      if (isAbs) {
        items.push({ name: '/', path: '/' });
      }

      let curAcc = '';
      for (let i = 0; i < parts.length; i++) {
        const seg = parts[i];
        curAcc = isAbs ? `${curAcc}/${seg}` : (curAcc ? `${curAcc}/${seg}` : seg);
        items.push({ name: seg, path: curAcc });
      }

      if (items.length === 0) {
        items.push({ name: '/', path: '/' });
      }

      items.forEach((item, idx) => {
        const isLast = idx === items.length - 1;
        if (idx > 0) {
          const sep = document.createElement('span');
          sep.textContent = '/';
          sep.className = 'text-slate-600 select-none mx-1 text-[11px]';
          breadcrumb.appendChild(sep);
        }

        if (isLast) {
          const span = document.createElement('span');
          span.textContent = item.name;
          span.className = 'text-orange-300 font-semibold truncate max-w-[14rem]';
          span.title = item.path;
          breadcrumb.appendChild(span);
        } else {
          const btn = document.createElement('button');
          btn.type = 'button';
          btn.textContent = item.name;
          btn.className = 'hover:text-orange-300 text-slate-400 transition truncate max-w-[12rem] cursor-pointer underline-offset-2 hover:underline';
          btn.title = item.path;
          btn.onclick = () => openFolderInModal(item.path, currentModalFileTabId);
          breadcrumb.appendChild(btn);
        }
      });
    }

    function renderDirListing(items, dirPath) {
      const list = document.getElementById('file-modal-dir-list');
      const emptyEl = document.getElementById('file-modal-dir-empty');
      const emptyMsg = document.getElementById('file-modal-dir-empty-msg');
      if (!list) return;
      list.innerHTML = '';

      if (!items || items.length === 0) {
        if (emptyEl) {
          emptyEl.classList.remove('hidden');
          if (emptyMsg) {
            emptyMsg.textContent = dirSearchQuery ? 'No matching files or folders' : 'Empty directory';
          }
        }
        return;
      }
      if (emptyEl) emptyEl.classList.add('hidden');

      if (dirViewMode === 'list') {
        list.className = 'flex-1 overflow-auto p-2 flex flex-col gap-0.5';
      } else {
        list.className = 'flex-1 overflow-auto p-3 grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-1 content-start';
      }

      const baseClean = dirPath.replace(/\/+$/, '');

      items.forEach(item => {
        const itemRel = item.rel_path || item.name;
        const fullPath = (baseClean === '' || baseClean === '/') ? `/${itemRel}` : `${baseClean}/${itemRel}`;
        const displayName = (item.rel_path && item.rel_path.includes('/')) ? item.rel_path : item.name;
        const cat = item.is_dir ? null : getFileCategory(item.name);
        const icon = item.is_dir ? '📁' : (
          cat && cat.isImage ? '🖼️' :
          cat && cat.isVideo ? '🎬' :
          cat && cat.isAudio ? '🎵' :
          cat && cat.isDb ? '🗄️' :
          cat && cat.isPdf ? '📕' :
          cat && cat.isHtml ? '🌐' :
          cat && cat.isMarkdown ? '📖' :
          cat && cat.badge === 'ARCHIVE' ? '📦' :
          cat && cat.badge === 'BINARY' ? '⚙️' : '📄'
        );

        const actionsDiv = document.createElement('div');
        actionsDiv.className = 'flex items-center gap-0.5 opacity-0 group-hover:opacity-100 transition shrink-0 ml-1';
        actionsDiv.onclick = (e) => e.stopPropagation();

        const renameBtn = document.createElement('button');
        renameBtn.type = 'button';
        renameBtn.textContent = '✏️';
        renameBtn.title = 'Rename';
        renameBtn.className = 'p-1 hover:bg-slate-700/80 rounded text-slate-400 hover:text-white transition text-xs cursor-pointer';
        renameBtn.onclick = (e) => { e.stopPropagation(); promptRenameDirItem(fullPath, item.name); };

        const dupBtn = document.createElement('button');
        dupBtn.type = 'button';
        dupBtn.textContent = '📋';
        dupBtn.title = 'Duplicate';
        dupBtn.className = 'p-1 hover:bg-slate-700/80 rounded text-slate-400 hover:text-white transition text-xs cursor-pointer';
        dupBtn.onclick = (e) => { e.stopPropagation(); duplicateDirItem(fullPath); };

        const delBtn = document.createElement('button');
        delBtn.type = 'button';
        delBtn.textContent = '🗑️';
        delBtn.title = 'Delete';
        delBtn.className = 'p-1 hover:bg-red-500/20 rounded text-slate-400 hover:text-red-400 transition text-xs cursor-pointer';
        delBtn.onclick = (e) => { e.stopPropagation(); promptDeleteDirItem(fullPath, item.is_dir); };

        actionsDiv.appendChild(renameBtn);
        actionsDiv.appendChild(dupBtn);
        actionsDiv.appendChild(delBtn);

        if (!item.is_dir) {
          const dlBtn = document.createElement('button');
          dlBtn.type = 'button';
          dlBtn.textContent = '↓';
          dlBtn.title = 'Download file';
          dlBtn.className = 'p-1 hover:bg-slate-700/80 rounded text-slate-400 hover:text-white transition text-xs cursor-pointer';
          dlBtn.onclick = (e) => { e.stopPropagation(); downloadFilePath(fullPath); };
          actionsDiv.appendChild(dlBtn);
        }

        const iconSpan = document.createElement('span');
        iconSpan.textContent = icon;
        iconSpan.className = 'text-base shrink-0';

        const nameSpan = document.createElement('div');
        nameSpan.textContent = displayName + (item.is_dir ? '/' : '');
        nameSpan.className = `text-xs font-mono truncate ${item.is_dir ? 'text-sky-300 group-hover:text-sky-200 font-medium' : 'text-slate-200 group-hover:text-white'}`;
        if (item.rel_path && item.rel_path.includes('/')) {
          nameSpan.title = item.rel_path;
        }

        const arrow = document.createElement('span');
        arrow.textContent = '›';
        arrow.className = 'text-slate-600 group-hover:text-sky-400 font-bold text-sm transition shrink-0';

        const onItemClick = () => {
          if (item.is_dir) {
            openFolderInModal(fullPath, currentModalFileTabId);
          } else {
            const originFolder = currentModalDirPath;
            if (cat && (cat.isImage || cat.isVideo || cat.isAudio)) {
              closeFileContentModal(true);
              openImagePreviewModal(fullPath, currentModalFileTabId, originFolder);
            } else if (cat && cat.isDb) {
              openDatabaseModal(fullPath, currentModalFileTabId, null, originFolder);
            } else if (cat && cat.isPdf) {
              openPdfModal(fullPath, currentModalFileTabId, originFolder);
            } else {
              openFileContentModal(fullPath, currentModalFileTabId, null, (cat && (cat.isHtml || cat.isMarkdown)) ? 'preview' : 'code', originFolder);
            }
          }
        };

        if (dirViewMode === 'list') {
          const row = document.createElement('div');
          row.role = 'button';
          row.tabIndex = 0;
          row.className = `w-full text-left flex items-center justify-between gap-2 px-3 py-1.5 rounded-lg bg-slate-900/40 hover:bg-slate-800/90 border border-slate-800/40 hover:border-slate-700/80 transition group select-none text-xs font-mono cursor-pointer ${item.is_dir ? 'hover:border-sky-500/30' : 'hover:border-orange-500/20'}`;

          const leftSection = document.createElement('div');
          leftSection.className = 'flex items-center gap-2 min-w-0 flex-1';
          leftSection.appendChild(iconSpan);
          leftSection.appendChild(nameSpan);

          const metaSection = document.createElement('div');
          metaSection.className = 'flex items-center gap-4 text-[11px] text-slate-500 font-mono shrink-0';

          const statsSpan = document.createElement('span');
          if (item.is_dir) {
            const subInfo = [];
            if (item.sub_dirs !== undefined) subInfo.push(`📁 ${item.sub_dirs}`);
            if (item.sub_files !== undefined) subInfo.push(`📄 ${item.sub_files}`);
            if (item.sub_imgs) subInfo.push(`🖼️ ${item.sub_imgs}`);
            statsSpan.textContent = subInfo.length > 0 ? subInfo.join('  ') : '📁 0  📄 0';
          } else if (item.size !== undefined && item.size !== null) {
            statsSpan.textContent = formatBytes(item.size);
          }
          metaSection.appendChild(statsSpan);

          if (item.mtime) {
            const dateSpan = document.createElement('span');
            const d = new Date(item.mtime * 1000);
            const pad = (n) => String(n).padStart(2, '0');
            dateSpan.textContent = `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
            dateSpan.className = 'hidden md:inline text-slate-600';
            metaSection.appendChild(dateSpan);
          }

          row.appendChild(leftSection);
          row.appendChild(metaSection);
          row.appendChild(actionsDiv);
          if (item.is_dir) {
            row.appendChild(arrow);
          }

          row.onclick = onItemClick;
          row.onkeydown = (e) => { if (e.key === 'Enter') onItemClick(); };
          list.appendChild(row);
        } else {
          const card = document.createElement('div');
          card.setAttribute('role', 'button');
          card.tabIndex = 0;
          card.className = `w-full text-left flex items-center gap-2.5 px-3 py-2 rounded-xl bg-slate-900/60 hover:bg-slate-800/90 border border-slate-800/80 transition group select-none cursor-pointer ${item.is_dir ? 'hover:border-sky-500/40' : 'hover:border-orange-500/30'}`;

          const info = document.createElement('div');
          info.className = 'min-w-0 flex-1';
          info.appendChild(nameSpan);

          if (item.is_dir) {
            const subInfo = [];
            if (item.sub_dirs !== undefined) subInfo.push(`📁 ${item.sub_dirs}`);
            if (item.sub_files !== undefined) subInfo.push(`📄 ${item.sub_files}`);
            if (item.sub_imgs) subInfo.push(`🖼️ ${item.sub_imgs}`);
            const metaSpan = document.createElement('div');
            metaSpan.textContent = subInfo.length > 0 ? subInfo.join('  ') : (item.rel_path && item.rel_path.includes('/') ? item.rel_path : '📁 0  📄 0');
            metaSpan.className = 'text-[10px] text-slate-500 font-mono truncate';
            info.appendChild(metaSpan);
          } else if (item.size !== undefined && item.size !== null) {
            const sizeSpan = document.createElement('div');
            sizeSpan.textContent = formatBytes(item.size);
            sizeSpan.className = 'text-[10px] text-slate-500 font-mono truncate';
            info.appendChild(sizeSpan);
          }

          card.appendChild(iconSpan);
          card.appendChild(info);
          card.appendChild(actionsDiv);
          if (item.is_dir) {
            card.appendChild(arrow);
          }

          card.onclick = onItemClick;
          card.onkeydown = (e) => {
            if (e.key === 'Enter' || e.key === ' ') {
              e.preventDefault();
              onItemClick();
            }
          };
          list.appendChild(card);
        }
      });
    }

    function renderBinaryModalCard(path, cat, stat, customMsg = null, customBadge = null) {
      const fileName = path.split('/').pop() || path;
      const modal = document.getElementById('file-content-modal');
      const titleEl = document.getElementById('file-modal-title');
      const pathEl = document.getElementById('file-modal-path');
      const iconEl = document.getElementById('file-modal-icon');
      const lineBadge = document.getElementById('file-modal-line-badge');
      const sizeBadge = document.getElementById('file-modal-size-badge');
      const spinner = document.getElementById('file-modal-spinner');
      const errorEl = document.getElementById('file-modal-error');
      const codeWrap = document.getElementById('file-modal-code-wrap');
      const dirWrap = document.getElementById('file-modal-dir-wrap');
      const dbWrap = document.getElementById('file-modal-db-wrap');
      const pdfWrap = document.getElementById('file-modal-pdf-wrap');
      const previewWrap = document.getElementById('file-modal-preview-wrap');
      const mdWrap = document.getElementById('file-modal-markdown-wrap');
      const viewModeGroup = document.getElementById('file-modal-view-mode');
      const openTabBtn = document.getElementById('file-modal-open-tab-btn');
      const cdBtn = document.getElementById('file-modal-cd-btn');
      const editBtn = document.getElementById('file-modal-edit-btn');
      const nanoBtn = document.getElementById('file-modal-nano-btn');
      const saveBtn = document.getElementById('file-modal-save-btn');
      const cancelBtn = document.getElementById('file-modal-cancel-edit-btn');
      const copyBtn = document.getElementById('file-modal-copy-btn');
      const dlBtn = document.getElementById('file-modal-dl-btn');
      const metaLines = document.getElementById('file-modal-meta-lines');
      const metaSize = document.getElementById('file-modal-meta-size');
      const metaEncoding = document.getElementById('file-modal-meta-encoding');

      const binaryWrap = document.getElementById('file-modal-binary-wrap');
      const binTitle = document.getElementById('file-modal-binary-title');
      const binIcon = document.getElementById('file-modal-binary-icon');
      const binBadge = document.getElementById('file-modal-binary-badge');
      const binMsg = document.getElementById('file-modal-binary-msg');

      if (modal) modal.classList.remove('hidden');
      if (spinner) spinner.classList.add('hidden');
      if (errorEl) errorEl.classList.add('hidden');
      if (codeWrap) codeWrap.classList.add('hidden');
      if (dirWrap) dirWrap.classList.add('hidden');
      if (dbWrap) dbWrap.classList.add('hidden');
      if (pdfWrap) pdfWrap.classList.add('hidden');
      if (previewWrap) previewWrap.classList.add('hidden');
      if (mdWrap) mdWrap.classList.add('hidden');
      if (viewModeGroup) { viewModeGroup.classList.add('hidden'); viewModeGroup.classList.remove('flex'); }
      if (openTabBtn) openTabBtn.classList.add('hidden');
      if (cdBtn) cdBtn.classList.add('hidden');
      if (editBtn) editBtn.classList.add('hidden');
      if (nanoBtn) nanoBtn.classList.add('hidden');
      if (saveBtn) saveBtn.classList.add('hidden');
      if (cancelBtn) cancelBtn.classList.add('hidden');
      if (copyBtn) copyBtn.classList.add('hidden');
      if (dlBtn) dlBtn.classList.remove('hidden');

      const isArchive = cat && cat.badge === 'ARCHIVE';
      const icon = isArchive ? '📦' : '⚙️';
      const badgeText = customBadge || (isArchive ? 'ARCHIVE' : 'BINARY EXECUTABLE');
      const msgText = customMsg || (isArchive
        ? 'This archive cannot be displayed as plain text. Inspecting binary contents in browser memory can cause out-of-memory errors. Please download the archive.'
        : 'This file contains compiled binary or executable data and cannot be displayed as plain text. Inspecting binary contents in browser memory can cause out-of-memory errors.');

      if (titleEl) titleEl.textContent = fileName;
      if (pathEl) pathEl.textContent = path;
      if (iconEl) iconEl.textContent = icon;
      if (lineBadge) lineBadge.classList.add('hidden');

      const sizeStr = (stat && stat.size !== undefined && stat.size !== null) ? formatBytes(stat.size) : '--';
      if (sizeBadge) {
        sizeBadge.textContent = sizeStr;
        sizeBadge.classList.remove('hidden');
      }
      if (metaLines) metaLines.textContent = 'Lines: Binary';
      if (metaSize) metaSize.textContent = `Size: ${sizeStr}`;
      if (metaEncoding) metaEncoding.textContent = `Type: ${badgeText}`;

      if (binTitle) binTitle.textContent = fileName;
      if (binIcon) binIcon.textContent = icon;
      if (binBadge) {
        binBadge.textContent = badgeText;
        if (customBadge && customBadge.includes('TOO LARGE')) {
          binBadge.className = 'px-2.5 py-0.5 rounded-full text-[11px] font-mono bg-red-500/20 text-red-300 border border-red-500/30 mb-4';
        } else {
          binBadge.className = 'px-2.5 py-0.5 rounded-full text-[11px] font-mono bg-amber-500/20 text-amber-300 border border-amber-500/30 mb-4';
        }
      }
      if (binMsg) binMsg.textContent = msgText;

      if (binaryWrap) binaryWrap.classList.remove('hidden');

      if (!stat || stat.size === undefined) {
        fetchPathStat(path, currentModalFileTabId).then(st => {
          if (st && st.size !== undefined) {
            const sz = formatBytes(st.size);
            if (sizeBadge) sizeBadge.textContent = sz;
            if (metaSize) metaSize.textContent = `Size: ${sz}`;
          }
        }).catch(() => {});
      }
    }

    let currentModalFileStartLine = 1;
    let currentModalFileEndLine = 0;
    let currentModalFileTotalLines = 0;
    let currentModalFileTargetLine = null;

    async function openFileContentModal(path, tabId, statData, initialMode = null, parentDir = null) {
      if (!path) return;
      const targetLine = arguments.length > 5 ? arguments[5] : null;
      const forceFull = arguments.length > 6 ? !!arguments[6] : false;
      const parsedPath = parseCandidatePath(path);
      path = parsedPath.path;
      const lineToJump = targetLine || parsedPath.line;
      currentModalFileTargetLine = lineToJump;

      const catCheck = getFileCategory(path);
      if (catCheck.isDb) {
        return openDatabaseModal(path, tabId, statData, parentDir);
      }
      if (catCheck.isPdf) {
        return openPdfModal(path, tabId, parentDir);
      }
      hideFileHoverMenu();
      closeImagePreviewModal(false, true);
      if (!isRestoringModalHistory) {
        modalNavStack = [];
      }
      currentModalIsDir = false;
      currentModalDirPath = '';
      modalParentDirPath = (parentDir !== undefined && parentDir !== null) ? parentDir : null;
      currentModalFilePath = path;
      currentModalFileTabId = tabId || activeTabId;
      updateModalBackButtons();

      if (catCheck && catCheck.type === 'blocked') {
        renderBinaryModalCard(path, catCheck, statData);
        return;
      }
      if (statData && (statData.is_binary || (statData.is_text === false && statData.is_file))) {
        renderBinaryModalCard(path, catCheck, statData);
        return;
      }
      if (statData && statData.size > 5 * 1024 * 1024) {
        renderBinaryModalCard(path, catCheck, statData, `File size (${formatBytes(statData.size)}) exceeds the 5 MB browser inspection limit. Use Download or terminal tools.`, `FILE TOO LARGE (${formatBytes(statData.size)})`);
        return;
      }

      const binaryWrap = document.getElementById('file-modal-binary-wrap');
      if (binaryWrap) binaryWrap.classList.add('hidden');

      const modal = document.getElementById('file-content-modal');
      const titleEl = document.getElementById('file-modal-title');
      const pathEl = document.getElementById('file-modal-path');
      const iconEl = document.getElementById('file-modal-icon');
      const lineBadge = document.getElementById('file-modal-line-badge');
      const sizeBadge = document.getElementById('file-modal-size-badge');
      const spinner = document.getElementById('file-modal-spinner');
      const errorEl = document.getElementById('file-modal-error');
      const errorMsg = document.getElementById('file-modal-error-msg');
      const lineNumEl = document.getElementById('file-modal-line-numbers');
      const codeTextEl = document.getElementById('file-modal-code-text');
      const metaLines = document.getElementById('file-modal-meta-lines');
      const metaSize = document.getElementById('file-modal-meta-size');
      const metaEncoding = document.getElementById('file-modal-meta-encoding');
      const viewModeGroup = document.getElementById('file-modal-view-mode');
      const openTabBtn = document.getElementById('file-modal-open-tab-btn');
      const cdBtn = document.getElementById('file-modal-cd-btn');
      const editBtn = document.getElementById('file-modal-edit-btn');
      const copyBtn = document.getElementById('file-modal-copy-btn');
      const dlBtn = document.getElementById('file-modal-dl-btn');
      const codeWrap = document.getElementById('file-modal-code-wrap');
      const dirWrap = document.getElementById('file-modal-dir-wrap');
      const dbWrap = document.getElementById('file-modal-db-wrap');
      const previewFrame = document.getElementById('file-modal-preview-frame');
      const mdBody = document.getElementById('file-modal-markdown-body');

      const fileName = path.split('/').pop() || path;
      const ext = (fileName.split('.').pop() || '').toLowerCase();
      const isHtml = ['html', 'htm', 'xhtml'].includes(ext);
      const isMd = ['md', 'markdown'].includes(ext);
      const hasPreview = isHtml || isMd;
      currentModalFileType = isMd ? 'markdown' : (isHtml ? 'html' : 'text');

      if (titleEl) titleEl.textContent = fileName;
      if (pathEl) pathEl.textContent = path;
      if (iconEl) iconEl.textContent = isHtml ? '🌐' : (isMd ? '📖' : '📄');
      if (lineBadge) lineBadge.classList.remove('hidden');
      if (sizeBadge) sizeBadge.classList.remove('hidden');
      isModalEditing = false;
      const nanoBtn = document.getElementById('file-modal-nano-btn');
      const saveBtn = document.getElementById('file-modal-save-btn');
      const cancelBtn = document.getElementById('file-modal-cancel-edit-btn');
      const codeEditor = document.getElementById('file-modal-code-editor');

      if (cdBtn) cdBtn.classList.add('hidden');
      if (editBtn) editBtn.classList.remove('hidden');
      if (nanoBtn) nanoBtn.classList.remove('hidden');
      if (saveBtn) saveBtn.classList.add('hidden');
      if (cancelBtn) cancelBtn.classList.add('hidden');
      if (copyBtn) copyBtn.classList.remove('hidden');
      if (dlBtn) dlBtn.classList.remove('hidden');
      if (dirWrap) dirWrap.classList.add('hidden');
      if (dbWrap) dbWrap.classList.add('hidden');
      if (codeWrap) codeWrap.classList.remove('hidden');
      if (codeEditor) {
        codeEditor.classList.add('hidden');
        codeEditor.value = '';
      }
      if (codeTextEl) {
        codeTextEl.classList.remove('hidden');
        codeTextEl.style.pointerEvents = 'auto';
      }
      if (modal) modal.classList.remove('hidden');

      if (hasPreview) {
        if (viewModeGroup) {
          viewModeGroup.classList.remove('hidden');
          viewModeGroup.classList.add('flex');
        }
        if (openTabBtn) {
          if (isHtml) openTabBtn.classList.remove('hidden');
          else openTabBtn.classList.add('hidden');
        }
      } else {
        if (viewModeGroup) {
          viewModeGroup.classList.add('hidden');
          viewModeGroup.classList.remove('flex');
        }
        if (openTabBtn) openTabBtn.classList.add('hidden');
      }

      if (spinner) spinner.classList.remove('hidden');
      if (errorEl) errorEl.classList.add('hidden');
      if (lineNumEl) lineNumEl.textContent = '';
      if (codeTextEl) codeTextEl.textContent = '';
      if (previewFrame) previewFrame.srcdoc = '';
      if (mdBody) mdBody.innerHTML = '';

      const targetMode = initialMode || (hasPreview ? 'preview' : 'code');
      setFileModalViewMode(targetMode);

      try {
        const fileParam = encodeURIComponent(path);
        const tabParam = (tabId || activeTabId) ? `tab=${encodeURIComponent(tabId || activeTabId)}` : '';
        const tokenParam = sessionToken ? `token=${encodeURIComponent(sessionToken)}` : '';

        let windowParams = [];
        if (!forceFull && !catCheck.isHtml && !catCheck.isMarkdown) {
          if (lineToJump) {
            windowParams.push(`line=${lineToJump}`, 'window=500');
          } else if ((statData && statData.lines && statData.lines > 3000) || (statData && statData.size > 250 * 1024)) {
            windowParams.push('start_line=1', 'end_line=1500');
          }
        }

        const qs = [fileParam ? `file=${fileParam}` : '', tabParam, tokenParam, 'inline=1', ...windowParams].filter(Boolean).join('&');
        const res = await fetch(`/api/view?${qs}`);
        if (!res.ok) {
          if (res.status === 413) {
            let data = {};
            try { data = await res.json(); } catch(e) {}
            const sz = data.size ? formatBytes(data.size) : '';
            renderBinaryModalCard(path, catCheck, { size: data.size }, data.error || 'File exceeds the 5 MB browser inspection limit. Please use Download or terminal tools.', sz ? `FILE TOO LARGE (${sz})` : 'FILE TOO LARGE');
            return;
          }
          if (res.status === 415) {
            let data = {};
            try { data = await res.json(); } catch(e) {}
            renderBinaryModalCard(path, catCheck, statData, data.error || 'Binary or executable file content cannot be inspected as plain text. Please use Download.', 'BINARY EXECUTABLE');
            return;
          }
          throw new Error(`HTTP ${res.status}: Failed to read file`);
        }

        const clHeader = res.headers.get('Content-Length');
        const clBytes = clHeader ? parseInt(clHeader, 10) : 0;
        if (clBytes > 5 * 1024 * 1024) {
          renderBinaryModalCard(path, catCheck, { size: clBytes }, `File size (${formatBytes(clBytes)}) exceeds the 5 MB browser inspection limit. Use Download or terminal tools.`, `FILE TOO LARGE (${formatBytes(clBytes)})`);
          return;
        }

        const totalLinesHdr = res.headers.get('X-Total-Lines');
        const startLineHdr = res.headers.get('X-Start-Line');
        const endLineHdr = res.headers.get('X-End-Line');
        const isWindowed = Boolean(totalLinesHdr);

        const xFileSzHdr = res.headers.get('X-File-Size');
        if (xFileSzHdr) {
          currentModalFileSize = parseInt(xFileSzHdr, 10);
        } else {
          currentModalFileSize = clBytes || 0;
        }

        const followBtn = document.getElementById('file-modal-follow-btn');
        const isLogOrText = (catCheck && catCheck.type === 'text') || path.toLowerCase().endsWith('.log');
        if (followBtn) {
          if (isLogOrText) {
            followBtn.classList.remove('hidden');
          } else {
            followBtn.classList.add('hidden');
          }
        }

        const text = await res.text();
        if (text.includes('\x00')) {
          renderBinaryModalCard(path, catCheck, { size: text.length }, 'File contains binary null characters and cannot be displayed as plain text. Please use Download.', 'BINARY FILE');
          return;
        }
        currentModalFileContent = text;

        const normalized = text.replace(/\r\n/g, '\n').replace(/\r/g, '\n');
        const rawLines = normalized.split('\n');
        const hasTrailingNewline = normalized.endsWith('\n');
        const contentLines = (hasTrailingNewline && rawLines.length > 1) ? rawLines.slice(0, -1) : rawLines;
        const lineCount = normalized.length === 0 ? 0 : contentLines.length;
        const byteSize = new Blob([text]).size;

        const totalLines = isWindowed ? parseInt(totalLinesHdr, 10) : lineCount;
        const startLine = isWindowed ? parseInt(startLineHdr, 10) : 1;
        const endLine = isWindowed ? parseInt(endLineHdr, 10) : (startLine + Math.max(0, lineCount - 1));

        currentModalFileStartLine = startLine;
        currentModalFileEndLine = endLine;
        currentModalFileTotalLines = totalLines;

        if (lineBadge) lineBadge.textContent = `${totalLines.toLocaleString()} line${totalLines === 1 ? '' : 's'}`;
        if (sizeBadge) sizeBadge.textContent = formatBytes(byteSize);
        if (metaLines) metaLines.textContent = isWindowed ? `Lines: ${startLine.toLocaleString()}–${endLine.toLocaleString()} of ${totalLines.toLocaleString()}` : `Lines: ${totalLines.toLocaleString()}`;
        if (metaSize) metaSize.textContent = `Size: ${formatBytes(byteSize)}`;

        let lineNums = '';
        for (let i = startLine; i <= endLine; i++) {
          lineNums += (i === startLine ? '' : '\n') + i;
        }
        if (lineNumEl) lineNumEl.textContent = lineNums;

        const windowBanner = document.getElementById('file-modal-window-banner');
        const windowInfo = document.getElementById('file-modal-window-info');
        const btnLoadBefore = document.getElementById('file-modal-btn-load-before');
        const btnLoadAfter = document.getElementById('file-modal-btn-load-after');

        if (isWindowed && totalLines > (endLine - startLine + 1)) {
          if (windowBanner) {
            windowBanner.classList.remove('hidden');
            if (windowInfo) windowInfo.textContent = `Viewing lines ${startLine.toLocaleString()}–${endLine.toLocaleString()} of ${totalLines.toLocaleString()}`;
            if (btnLoadBefore) {
              if (startLine > 1) {
                btnLoadBefore.classList.remove('hidden');
                const countBefore = Math.min(1000, startLine - 1);
                btnLoadBefore.textContent = `⬆ Load ${countBefore} Earlier Lines`;
              } else {
                btnLoadBefore.classList.add('hidden');
              }
            }
            if (btnLoadAfter) {
              if (endLine < totalLines) {
                btnLoadAfter.classList.remove('hidden');
                const countAfter = Math.min(1000, totalLines - endLine);
                btnLoadAfter.textContent = `⬇ Load ${countAfter} More Lines`;
              } else {
                btnLoadAfter.classList.add('hidden');
              }
            }
          }
        } else {
          if (windowBanner) windowBanner.classList.add('hidden');
        }

        const targetLineBadge = document.getElementById('file-modal-target-line-badge');
        if (targetLineBadge) {
          if (lineToJump) {
            targetLineBadge.textContent = `Line ${lineToJump}`;
            targetLineBadge.classList.remove('hidden');
          } else {
            targetLineBadge.classList.add('hidden');
          }
        }

        const displayCode = (hasTrailingNewline && rawLines.length > 1) ? normalized.slice(0, -1) : normalized;
        const detectedLang = getLanguageFromPath(path);
        const langLabel = getLanguageLabel(detectedLang, path);
        if (metaEncoding && currentModalFileMode === 'code') {
          metaEncoding.textContent = `Mode: Source Code (${langLabel})`;
        }

        if (codeTextEl) {
          if (byteSize <= 256 * 1024 && lineCount <= 3000 && typeof hljs !== 'undefined' && displayCode) {
            try {
              let highlightedVal = '';
              if (detectedLang && hljs.getLanguage(detectedLang)) {
                highlightedVal = hljs.highlight(displayCode, { language: detectedLang, ignoreIllegals: true }).value;
              } else {
                highlightedVal = hljs.highlightAuto(displayCode).value;
              }
              codeTextEl.innerHTML = `<code class="hljs ${detectedLang ? `language-${detectedLang}` : ''}">${highlightedVal}</code>`;
            } catch (err) {
              console.debug('hljs highlight error', err);
              codeTextEl.textContent = displayCode;
            }
          } else {
            codeTextEl.textContent = displayCode;
          }
        }

        const lineHighlight = document.getElementById('file-modal-target-line-highlight');
        if (lineToJump && lineToJump >= startLine && lineToJump <= endLine) {
          const relativeIdx = lineToJump - startLine;
          const lineHeight = 24;
          if (lineHighlight) {
            lineHighlight.style.top = `${relativeIdx * lineHeight}px`;
            lineHighlight.style.height = `${lineHeight}px`;
            lineHighlight.classList.remove('hidden');
          }
          const vp = document.getElementById('file-modal-viewport');
          if (vp) {
            setTimeout(() => {
              const scrollPos = Math.max(0, (relativeIdx * lineHeight) - 80);
              vp.scrollTo({ top: scrollPos, behavior: 'smooth' });
            }, 60);
          }
        } else if (lineHighlight) {
          lineHighlight.classList.add('hidden');
        }

        if (hasPreview && currentModalFileMode === 'preview') {
          if (isMd && mdBody) {
            mdBody.innerHTML = renderMarkdownContent(text);
            enhanceMarkdownPreview(mdBody, path, currentModalFileTabId);
          } else if (isHtml && previewFrame) {
            previewFrame.removeAttribute('srcdoc');
            previewFrame.srcdoc = rewriteHtmlPreviewContent(text, path, currentModalFileTabId);
          }
        }
        enhanceCodeAndRefsPreview(text, path, currentModalFileTabId);
      } catch (err) {
        if (errorEl) errorEl.classList.remove('hidden');
        if (errorMsg) errorMsg.textContent = err.message || 'Unable to load file content';
      } finally {
        if (spinner) spinner.classList.add('hidden');
      }
    }

    function cleanupFileModalView() {
      const previewFrame = document.getElementById('file-modal-preview-frame');
      const mdBody = document.getElementById('file-modal-markdown-body');
      const dirWrap = document.getElementById('file-modal-dir-wrap');
      const dbWrap = document.getElementById('file-modal-db-wrap');
      const cdBtn = document.getElementById('file-modal-cd-btn');
      const editBtn = document.getElementById('file-modal-edit-btn');
      const copyBtn = document.getElementById('file-modal-copy-btn');
      const dlBtn = document.getElementById('file-modal-dl-btn');

      isModalEditing = false;
      const nanoBtn = document.getElementById('file-modal-nano-btn');
      const saveBtn = document.getElementById('file-modal-save-btn');
      const cancelBtn = document.getElementById('file-modal-cancel-edit-btn');
      const codeEditor = document.getElementById('file-modal-code-editor');
      const codeTextEl = document.getElementById('file-modal-code-text');

      if (currentPdfAbortController) {
        try { currentPdfAbortController.abort(); } catch (e) {}
        currentPdfAbortController = null;
      }
      if (currentPdfBlobUrl) {
        URL.revokeObjectURL(currentPdfBlobUrl);
        currentPdfBlobUrl = null;
      }

      const pdfWrap = document.getElementById('file-modal-pdf-wrap');
      const pdfFrame = document.getElementById('file-modal-pdf-frame');
      if (dirWrap) dirWrap.classList.add('hidden');
      if (dbWrap) dbWrap.classList.add('hidden');
      if (pdfWrap) pdfWrap.classList.add('hidden');
      const binaryWrap = document.getElementById('file-modal-binary-wrap');
      if (binaryWrap) binaryWrap.classList.add('hidden');
      if (pdfFrame) { pdfFrame.onload = null; pdfFrame.onerror = null; pdfFrame.src = ''; pdfFrame.classList.remove('opacity-100'); }
      const pdfLoading = document.getElementById('file-modal-pdf-loading');
      const pdfProgress = document.getElementById('file-modal-pdf-progress');
      const pdfActions = document.getElementById('file-modal-pdf-actions');
      const pdfBarTrack = document.getElementById('file-modal-pdf-bar-track');
      if (pdfLoading) pdfLoading.classList.remove('hidden');
      if (pdfProgress) pdfProgress.style.width = '0%';
      if (pdfActions) pdfActions.classList.add('hidden');
      if (pdfBarTrack) pdfBarTrack.classList.remove('hidden');
      if (cdBtn) cdBtn.classList.add('hidden');
      if (editBtn) editBtn.classList.remove('hidden');
      if (nanoBtn) nanoBtn.classList.remove('hidden');
      if (saveBtn) saveBtn.classList.add('hidden');
      if (cancelBtn) cancelBtn.classList.add('hidden');
      if (copyBtn) copyBtn.classList.remove('hidden');
      if (dlBtn) dlBtn.classList.remove('hidden');
      if (codeEditor) {
        codeEditor.classList.add('hidden');
        codeEditor.value = '';
      }
      if (codeTextEl) {
        codeTextEl.classList.remove('hidden');
        codeTextEl.style.pointerEvents = 'auto';
      }

      if (previewFrame) {
        previewFrame.removeAttribute('srcdoc');
        previewFrame.srcdoc = '';
      }
      if (mdBody) mdBody.innerHTML = '';

      const tablesListEl = document.getElementById('file-modal-db-tables-list');
      const queryInput = document.getElementById('file-modal-db-query-input');
      const thead = document.getElementById('file-modal-db-thead');
      const tbody = document.getElementById('file-modal-db-tbody');
      if (tablesListEl) tablesListEl.innerHTML = '';
      if (queryInput) queryInput.value = '';
      if (thead) thead.innerHTML = '';
      if (tbody) tbody.innerHTML = '';
      currentDbColumns = [];
      currentDbRows = [];
      isDbTableWrap = false;

      currentModalFileContent = '';
      currentModalFilePath = '';
      currentModalDirPath = '';
      currentModalIsDir = false;
      currentModalFileType = 'text';
      currentModalFileStartLine = 1;
      currentModalFileEndLine = 0;
      currentModalFileTotalLines = 0;
      currentModalFileTargetLine = null;
      ++previewEnhanceSeq;
      pendingCodeRefsRender = null;
      const refsStrip = document.getElementById('file-modal-refs-strip');
      const refsBody = document.getElementById('file-modal-refs-body');
      if (refsStrip) refsStrip.classList.add('hidden');
      if (refsBody) refsBody.innerHTML = '';
      const showImagesBtn = document.getElementById('file-modal-show-images-btn');
      if (showImagesBtn) showImagesBtn.classList.add('hidden');
      const hideHeadersBtn = document.getElementById('file-modal-hide-headers-btn');
      if (hideHeadersBtn) hideHeadersBtn.classList.add('hidden');
      stopLogFollow();
      closeFileFindBar();
      closeEditorSuggest();
      closeDirNewMenu();
      closeDirBookmarksMenu();
      closeFileModalPrompt();
      const followBtn = document.getElementById('file-modal-follow-btn');
      if (followBtn) followBtn.classList.add('hidden');
      const windowBanner = document.getElementById('file-modal-window-banner');
      if (windowBanner) windowBanner.classList.add('hidden');
      const targetLineBadge = document.getElementById('file-modal-target-line-badge');
      if (targetLineBadge) targetLineBadge.classList.add('hidden');
      const lineHighlight = document.getElementById('file-modal-target-line-highlight');
      if (lineHighlight) lineHighlight.classList.add('hidden');
      setFileModalViewMode('code');
    }

    async function loadMoreFileLines() {
      if (!currentModalFilePath || currentModalFileEndLine >= currentModalFileTotalLines) return;
      const nextStart = currentModalFileEndLine + 1;
      const nextEnd = Math.min(currentModalFileTotalLines, currentModalFileEndLine + 1000);
      try {
        const fileParam = encodeURIComponent(currentModalFilePath);
        const tabParam = currentModalFileTabId ? `tab=${encodeURIComponent(currentModalFileTabId)}` : '';
        const tokenParam = sessionToken ? `token=${encodeURIComponent(sessionToken)}` : '';
        const qs = [fileParam ? `file=${fileParam}` : '', tabParam, tokenParam, 'inline=1', `start_line=${nextStart}`, `end_line=${nextEnd}`].filter(Boolean).join('&');
        const res = await fetch(`/api/view?${qs}`);
        if (!res.ok) return;
        const text = await res.text();
        const normalized = text.replace(/\r\n/g, '\n').replace(/\r/g, '\n');

        currentModalFileContent = (currentModalFileContent || '') + (currentModalFileContent && !currentModalFileContent.endsWith('\n') ? '\n' : '') + normalized;
        currentModalFileEndLine = nextEnd;

        const lineNumEl = document.getElementById('file-modal-line-numbers');
        if (lineNumEl) {
          let extraNums = '';
          for (let i = nextStart; i <= nextEnd; i++) {
            extraNums += '\n' + i;
          }
          lineNumEl.textContent += extraNums;
        }

        const codeTextEl = document.getElementById('file-modal-code-text');
        if (codeTextEl) {
          codeTextEl.textContent += (codeTextEl.textContent && !codeTextEl.textContent.endsWith('\n') ? '\n' : '') + normalized;
        }

        const windowInfo = document.getElementById('file-modal-window-info');
        if (windowInfo) windowInfo.textContent = `Viewing lines ${currentModalFileStartLine.toLocaleString()}–${currentModalFileEndLine.toLocaleString()} of ${currentModalFileTotalLines.toLocaleString()}`;
        const metaLines = document.getElementById('file-modal-meta-lines');
        if (metaLines) metaLines.textContent = `Lines: ${currentModalFileStartLine}–${currentModalFileEndLine} of ${currentModalFileTotalLines}`;

        const btnLoadAfter = document.getElementById('file-modal-btn-load-after');
        if (btnLoadAfter) {
          if (currentModalFileEndLine < currentModalFileTotalLines) {
            const countAfter = Math.min(1000, currentModalFileTotalLines - currentModalFileEndLine);
            btnLoadAfter.textContent = `⬇ Load ${countAfter} More Lines`;
          } else {
            btnLoadAfter.classList.add('hidden');
          }
        }
      } catch (err) {
        console.debug('loadMoreFileLines error', err);
      }
    }

    async function loadEarlierFileLines() {
      if (!currentModalFilePath || currentModalFileStartLine <= 1) return;
      const prevEnd = currentModalFileStartLine - 1;
      const prevStart = Math.max(1, currentModalFileStartLine - 1000);
      try {
        const fileParam = encodeURIComponent(currentModalFilePath);
        const tabParam = currentModalFileTabId ? `tab=${encodeURIComponent(currentModalFileTabId)}` : '';
        const tokenParam = sessionToken ? `token=${encodeURIComponent(sessionToken)}` : '';
        const qs = [fileParam ? `file=${fileParam}` : '', tabParam, tokenParam, 'inline=1', `start_line=${prevStart}`, `end_line=${prevEnd}`].filter(Boolean).join('&');
        const res = await fetch(`/api/view?${qs}`);
        if (!res.ok) return;
        const text = await res.text();
        const normalized = text.replace(/\r\n/g, '\n').replace(/\r/g, '\n');

        currentModalFileContent = normalized + (normalized && !normalized.endsWith('\n') ? '\n' : '') + (currentModalFileContent || '');
        currentModalFileStartLine = prevStart;

        const lineNumEl = document.getElementById('file-modal-line-numbers');
        if (lineNumEl) {
          let lineNums = '';
          for (let i = currentModalFileStartLine; i <= currentModalFileEndLine; i++) {
            lineNums += (i === currentModalFileStartLine ? '' : '\n') + i;
          }
          lineNumEl.textContent = lineNums;
        }

        const codeTextEl = document.getElementById('file-modal-code-text');
        if (codeTextEl) {
          codeTextEl.textContent = normalized + (normalized && !normalized.endsWith('\n') ? '\n' : '') + codeTextEl.textContent;
        }

        const windowInfo = document.getElementById('file-modal-window-info');
        if (windowInfo) windowInfo.textContent = `Viewing lines ${currentModalFileStartLine.toLocaleString()}–${currentModalFileEndLine.toLocaleString()} of ${currentModalFileTotalLines.toLocaleString()}`;
        const metaLines = document.getElementById('file-modal-meta-lines');
        if (metaLines) metaLines.textContent = `Lines: ${currentModalFileStartLine}–${currentModalFileEndLine} of ${currentModalFileTotalLines}`;

        const btnLoadBefore = document.getElementById('file-modal-btn-load-before');
        if (btnLoadBefore) {
          if (currentModalFileStartLine > 1) {
            const countBefore = Math.min(1000, currentModalFileStartLine - 1);
            btnLoadBefore.textContent = `⬆ Load ${countBefore} Earlier Lines`;
          } else {
            btnLoadBefore.classList.add('hidden');
          }
        }
      } catch (err) {
        console.debug('loadEarlierFileLines error', err);
      }
    }

    async function loadFullFileContent() {
      if (!currentModalFilePath) return;
      showToast('Loading full file...');
      const prevHist = isRestoringModalHistory;
      isRestoringModalHistory = true;
      try {
        await openFileContentModal(currentModalFilePath, currentModalFileTabId, null, currentModalFileMode, modalParentDirPath, null, true);
      } finally {
        isRestoringModalHistory = prevHist;
      }
    }

    function closeFileContentModal(forceCloseAll = false) {
      if (!forceCloseAll && modalNavStack.length > 0) {
        navigateModalBack();
        return;
      }
      if (!forceCloseAll && modalParentDirPath && !currentModalIsDir) {
        const returnDir = modalParentDirPath;
        const returnTab = currentModalFileTabId;
        modalParentDirPath = null;
        cleanupFileModalView();
        openFolderInModal(returnDir, returnTab);
        return;
      }
      if (!isRestoringModalHistory) {
        modalNavStack = [];
      }
      modalParentDirPath = null;
      cleanupFileModalView();
      updateModalBackButtons();
      const modal = document.getElementById('file-content-modal');
      if (modal) {
        exitModalPiP('file-content-modal');
        modal.classList.add('hidden');
      }
      closeFloatingTerminal();
    }

    const modalPipInitialized = new Set();

    function ensureModalPipResizeHandles(modal) {
      if (!modal || modal.querySelector('.modal-pip-resize-handle')) return;
      ['e', 's', 'se'].forEach(dir => {
        const h = document.createElement('div');
        h.className = 'modal-pip-resize-handle';
        h.setAttribute('data-resize', dir);
        modal.appendChild(h);
      });
    }

    function setupModalPiPInteractions(modalId) {
      if (modalPipInitialized.has(modalId)) return;
      const modal = document.getElementById(modalId);
      if (!modal) return;
      ensureModalPipResizeHandles(modal);
      modalPipInitialized.add(modalId);

      const header = modal.firstElementChild;
      if (header) {
        header.addEventListener('mousedown', (e) => {
          if (!modal.classList.contains('modal-pip-mode')) return;
          if (e.button !== 0 || e.target.closest('button, input, select, a')) return;
          e.preventDefault();
          const rect = modal.getBoundingClientRect();
          const startX = e.clientX;
          const startY = e.clientY;
          const origLeft = rect.left;
          const origTop = rect.top;
          const onMove = (ev) => {
            const vw = window.innerWidth || 1024;
            const vh = window.innerHeight || 768;
            const left = Math.max(8, Math.min(origLeft + (ev.clientX - startX), vw - rect.width - 8));
            const top = Math.max(8, Math.min(origTop + (ev.clientY - startY), vh - 48));
            modal.style.right = 'auto';
            modal.style.bottom = 'auto';
            modal.style.left = `${Math.round(left)}px`;
            modal.style.top = `${Math.round(top)}px`;
          };
          const onUp = () => {
            window.removeEventListener('mousemove', onMove);
            window.removeEventListener('mouseup', onUp);
          };
          window.addEventListener('mousemove', onMove);
          window.addEventListener('mouseup', onUp);
        });
      }

      modal.querySelectorAll('.modal-pip-resize-handle').forEach(handle => {
        handle.addEventListener('mousedown', (e) => {
          if (!modal.classList.contains('modal-pip-mode')) return;
          e.preventDefault();
          e.stopPropagation();
          const dir = handle.getAttribute('data-resize') || 'se';
          const rect = modal.getBoundingClientRect();
          const startX = e.clientX;
          const startY = e.clientY;
          const origW = rect.width;
          const origH = rect.height;
          modal.style.right = 'auto';
          modal.style.bottom = 'auto';
          modal.style.left = `${Math.round(rect.left)}px`;
          modal.style.top = `${Math.round(rect.top)}px`;
          const onMove = (ev) => {
            const vw = window.innerWidth || 1024;
            const vh = window.innerHeight || 768;
            if (dir.includes('e')) {
              const w = Math.max(320, Math.min(origW + (ev.clientX - startX), vw - rect.left - 8));
              modal.style.width = `${Math.round(w)}px`;
            }
            if (dir.includes('s')) {
              const h = Math.max(220, Math.min(origH + (ev.clientY - startY), vh - rect.top - 8));
              modal.style.height = `${Math.round(h)}px`;
            }
          };
          const onUp = () => {
            window.removeEventListener('mousemove', onMove);
            window.removeEventListener('mouseup', onUp);
          };
          window.addEventListener('mousemove', onMove);
          window.addEventListener('mouseup', onUp);
        });
      });
    }

    function updateModalPiPButtonUI(modalId, isPip) {
      const btnId = modalId === 'image-preview-modal' ? 'image-modal-pip-btn' : 'file-modal-pip-btn';
      const btn = document.getElementById(btnId);
      if (!btn) return;
      if (isPip) {
        btn.className = 'px-2.5 py-1.5 bg-orange-500/20 hover:bg-orange-500/30 border border-orange-500/40 rounded-xl text-xs text-orange-300 transition flex items-center gap-1 font-mono';
        btn.title = 'Restore Fullscreen Modal';
      } else {
        btn.className = 'px-2.5 py-1.5 bg-slate-900 hover:bg-slate-800 border border-slate-700 rounded-xl text-xs text-slate-300 hover:text-white transition flex items-center gap-1 font-mono';
        btn.title = 'Floating Picture-in-Picture';
      }
    }

    function exitModalPiP(modalId) {
      const modal = document.getElementById(modalId);
      if (!modal) return;
      modal.classList.remove('modal-pip-mode');
      modal.classList.add('inset-0');
      modal.style.left = '';
      modal.style.top = '';
      modal.style.right = '';
      modal.style.bottom = '';
      modal.style.width = '';
      modal.style.height = '';
      updateModalPiPButtonUI(modalId, false);
    }

    function toggleModalPiP(modalId) {
      const modal = document.getElementById(modalId);
      if (!modal) return;
      setupModalPiPInteractions(modalId);
      const enable = !modal.classList.contains('modal-pip-mode');
      if (enable) {
        modal.classList.remove('inset-0');
        modal.classList.add('modal-pip-mode');
        updateModalPiPButtonUI(modalId, true);
      } else {
        exitModalPiP(modalId);
      }
    }

    function handleMediaModalPiPClick() {
      const videoEl = document.getElementById('image-modal-video');
      const isVideoActive = videoEl && !videoEl.classList.contains('hidden');
      if (isVideoActive && document.pictureInPictureEnabled) {
        toggleModalPictureInPicture();
      } else {
        toggleModalPiP('image-preview-modal');
      }
    }

    // ==================== FLOATING INTERACTIVE TERMINAL (EDITOR) ====================
    const FLOAT_TERM_TAB_ID = 'float-editor-term';
    const FLOAT_TERM_RECT_KEY = 'fire_ssh_floating_term_rect';
    let floatingTerm = null;
    let floatingTermFit = null;
    let floatingTermSocket = null;
    let floatingTermPingTimer = null;
    let floatingTermReconnectTimer = null;
    let floatingTermLastCols = null;
    let floatingTermLastRows = null;
    let floatingTermInitialized = false;
    let floatingTermMinimized = false;
    let floatingTermResizeRaf = null;

    function updateFloatingTermStatus(state, label) {
      const dot = document.getElementById('floating-term-dot');
      const statusEl = document.getElementById('floating-term-status');
      if (dot) {
        if (state === 'connected') dot.className = 'w-2 h-2 rounded-full bg-emerald-400 animate-pulse shrink-0';
        else if (state === 'connecting') dot.className = 'w-2 h-2 rounded-full bg-amber-400 animate-ping shrink-0';
        else if (state === 'exited') dot.className = 'w-2 h-2 rounded-full bg-red-400 shrink-0';
        else dot.className = 'w-2 h-2 rounded-full bg-slate-500 shrink-0';
      }
      if (statusEl && label !== undefined) {
        statusEl.textContent = label;
      }
    }

    function updateFloatingTermButtonUI(isOpen) {
      const btn = document.getElementById('file-modal-term-btn');
      if (!btn) return;
      if (isOpen) {
        btn.className = 'px-2.5 py-1.5 bg-sky-500/20 hover:bg-sky-500/30 border border-sky-500/40 rounded-xl text-xs text-sky-300 transition flex items-center gap-1 font-mono';
      } else {
        btn.className = 'px-2.5 py-1.5 bg-slate-900 hover:bg-slate-800 border border-slate-700 rounded-xl text-xs text-slate-300 hover:text-white transition flex items-center gap-1 font-mono';
      }
    }

    function clampFloatingTermRect(rect) {
      const vw = Math.max(320, window.innerWidth || 1024);
      const vh = Math.max(240, window.innerHeight || 768);
      const minW = Math.min(300, vw - 16);
      const minH = Math.min(180, vh - 16);
      const width = Math.max(minW, Math.min(rect.width || 520, vw - 16));
      const height = Math.max(minH, Math.min(rect.height || 300, vh - 16));
      let left = typeof rect.left === 'number' ? rect.left : (vw - width - 20);
      let top = typeof rect.top === 'number' ? rect.top : (vh - height - 48);
      left = Math.max(8, Math.min(left, vw - width - 8));
      top = Math.max(8, Math.min(top, vh - Math.min(height, 44) - 8));
      return { left, top, width, height };
    }

    function applyFloatingTermRect(rect, persist = false) {
      const panel = document.getElementById('floating-terminal-panel');
      if (!panel) return;
      const clamped = clampFloatingTermRect(rect);
      panel.style.right = 'auto';
      panel.style.bottom = 'auto';
      panel.style.left = `${Math.round(clamped.left)}px`;
      panel.style.top = `${Math.round(clamped.top)}px`;
      panel.style.width = `${Math.round(clamped.width)}px`;
      if (!floatingTermMinimized) {
        panel.style.height = `${Math.round(clamped.height)}px`;
      }
      panel.dataset.expandedHeight = String(Math.round(clamped.height));
      if (persist) {
        try { localStorage.setItem(FLOAT_TERM_RECT_KEY, JSON.stringify(clamped)); } catch (e) {}
      }
    }

    function restoreFloatingTermRect() {
      let saved = null;
      try {
        const raw = localStorage.getItem(FLOAT_TERM_RECT_KEY);
        if (raw) saved = JSON.parse(raw);
      } catch (e) {}
      const vw = window.innerWidth || 1024;
      const vh = window.innerHeight || 768;
      const defaults = {
        width: Math.min(540, Math.max(320, Math.round(vw * 0.45))),
        height: Math.min(320, Math.max(200, Math.round(vh * 0.38))),
        left: vw - Math.min(540, Math.max(320, Math.round(vw * 0.45))) - 20,
        top: vh - Math.min(320, Math.max(200, Math.round(vh * 0.38))) - 48
      };
      applyFloatingTermRect(saved && typeof saved === 'object' ? { ...defaults, ...saved } : defaults, false);
    }

    function scheduleFloatingTermFit() {
      if (floatingTermResizeRaf) cancelAnimationFrame(floatingTermResizeRaf);
      floatingTermResizeRaf = requestAnimationFrame(() => {
        floatingTermResizeRaf = null;
        if (!floatingTerm || !floatingTermFit || floatingTermMinimized) return;
        const panel = document.getElementById('floating-terminal-panel');
        if (!panel || panel.classList.contains('hidden')) return;
        try {
          floatingTermFit.fit();
          sendFloatingTermResize();
        } catch (e) {}
      });
    }

    function sendFloatingTermResize() {
      if (window.IS_READONLY) return;
      if (!floatingTerm || !floatingTermSocket || floatingTermSocket.readyState !== WebSocket.OPEN) return;
      if (floatingTermLastCols === floatingTerm.cols && floatingTermLastRows === floatingTerm.rows) return;
      floatingTermLastCols = floatingTerm.cols;
      floatingTermLastRows = floatingTerm.rows;
      floatingTermSocket.send(JSON.stringify({
        type: 'resize',
        cols: floatingTerm.cols,
        rows: floatingTerm.rows
      }));
    }

    function setupFloatingTermInteractions() {
      const panel = document.getElementById('floating-terminal-panel');
      const header = document.getElementById('floating-term-header');
      if (!panel || !header || header.dataset.bound === '1') return;
      header.dataset.bound = '1';

      // Drag to move
      header.addEventListener('pointerdown', (e) => {
        if (e.button !== 0) return;
        if (e.target && e.target.closest && e.target.closest('button')) return;
        e.preventDefault();
        const rect = panel.getBoundingClientRect();
        const startX = e.clientX;
        const startY = e.clientY;
        const startLeft = rect.left;
        const startTop = rect.top;
        const expandedH = parseFloat(panel.dataset.expandedHeight || rect.height || '300');
        header.classList.add('is-dragging');
        if (header.setPointerCapture) {
          try { header.setPointerCapture(e.pointerId); } catch (err) {}
        }

        const onMove = (ev) => {
          const dx = ev.clientX - startX;
          const dy = ev.clientY - startY;
          applyFloatingTermRect({
            left: startLeft + dx,
            top: startTop + dy,
            width: rect.width,
            height: expandedH
          }, false);
        };
        const onUp = () => {
          header.classList.remove('is-dragging');
          window.removeEventListener('pointermove', onMove);
          window.removeEventListener('pointerup', onUp);
          window.removeEventListener('pointercancel', onUp);
          const curRect = panel.getBoundingClientRect();
          applyFloatingTermRect({
            left: curRect.left,
            top: curRect.top,
            width: curRect.width,
            height: parseFloat(panel.dataset.expandedHeight || curRect.height || '300')
          }, true);
        };
        window.addEventListener('pointermove', onMove);
        window.addEventListener('pointerup', onUp);
        window.addEventListener('pointercancel', onUp);
      });

      // Resize handles (east, south, south-east)
      panel.querySelectorAll('.floating-term-resize-handle').forEach((handle) => {
        handle.addEventListener('pointerdown', (e) => {
          if (e.button !== 0 || floatingTermMinimized) return;
          e.preventDefault();
          e.stopPropagation();
          const mode = handle.dataset.resize || 'se';
          const rect = panel.getBoundingClientRect();
          const startX = e.clientX;
          const startY = e.clientY;
          const startW = rect.width;
          const startH = rect.height;
          if (handle.setPointerCapture) {
            try { handle.setPointerCapture(e.pointerId); } catch (err) {}
          }

          const onMove = (ev) => {
            const dx = ev.clientX - startX;
            const dy = ev.clientY - startY;
            const nextW = (mode === 'e' || mode === 'se') ? (startW + dx) : startW;
            const nextH = (mode === 's' || mode === 'se') ? (startH + dy) : startH;
            applyFloatingTermRect({
              left: rect.left,
              top: rect.top,
              width: nextW,
              height: nextH
            }, false);
            scheduleFloatingTermFit();
          };
          const onUp = () => {
            window.removeEventListener('pointermove', onMove);
            window.removeEventListener('pointerup', onUp);
            window.removeEventListener('pointercancel', onUp);
            const curRect = panel.getBoundingClientRect();
            applyFloatingTermRect({
              left: curRect.left,
              top: curRect.top,
              width: curRect.width,
              height: curRect.height
            }, true);
            scheduleFloatingTermFit();
          };
          window.addEventListener('pointermove', onMove);
          window.addEventListener('pointerup', onUp);
          window.addEventListener('pointercancel', onUp);
        });
      });

      window.addEventListener('resize', () => {
        const curPanel = document.getElementById('floating-terminal-panel');
        if (!curPanel || curPanel.classList.contains('hidden')) return;
        const r = curPanel.getBoundingClientRect();
        applyFloatingTermRect({
          left: r.left,
          top: r.top,
          width: r.width,
          height: parseFloat(curPanel.dataset.expandedHeight || r.height || '300')
        }, false);
        scheduleFloatingTermFit();
      });
    }

    function ensureFloatingTerminalInit() {
      const mountEl = document.getElementById('floating-term-mount');
      if (!mountEl) return false;
      setupFloatingTermInteractions();
      if (floatingTermInitialized && floatingTerm) return true;

      const t = new Terminal({
        cursorBlink: true,
        cursorStyle: 'bar',
        fontSize: Math.max(11, (typeof currentFontSize === 'number' ? currentFontSize : 14) - 1),
        fontFamily: 'ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, "Liberation Mono", "Courier New", monospace',
        scrollback: 5000,
        smoothScrollDuration: 0,
        theme: {
          background: '#020617',
          foreground: '#f8fafc',
          cursor: '#f97316',
          selectionBackground: '#334155',
          black: '#020617',
          red: '#ef4444',
          green: '#22c55e',
          yellow: '#eab308',
          blue: '#3b82f6',
          magenta: '#d946ef',
          cyan: '#06b6d4',
          white: '#f8fafc',
          brightBlack: '#64748b',
          brightRed: '#f87171',
          brightGreen: '#4ade80',
          brightYellow: '#fde047',
          brightBlue: '#60a5fa',
          brightMagenta: '#e879f9',
          brightCyan: '#22d3ee',
          brightWhite: '#ffffff'
        }
      });

      const fa = new FitAddon.FitAddon();
      t.loadAddon(fa);
      if (typeof WebLinksAddon !== 'undefined') {
        t.loadAddon(new WebLinksAddon.WebLinksAddon());
      }
      t.open(mountEl);

      if (t.parser && t.parser.registerCsiHandler) {
        t.parser.registerCsiHandler({ prefix: '>', final: 'c' }, () => true);
        t.parser.registerCsiHandler({ prefix: '=', final: 'c' }, () => true);
      }

      t.attachCustomKeyEventHandler((e) => {
        if (e.key === 'F12' || e.keyCode === 123) {
          return false;
        }
        if (e.type !== 'keydown') return true;
        const isCtrlOrMeta = e.ctrlKey || e.metaKey;
        if ((isCtrlOrMeta && (e.key === 'c' || e.key === 'C')) || (isCtrlOrMeta && e.key === 'Insert')) {
          if (t.hasSelection()) {
            const sel = t.getSelection();
            if (sel && navigator.clipboard && navigator.clipboard.writeText) {
              navigator.clipboard.writeText(sel).then(() => showToast('Copied to clipboard')).catch(() => {});
            }
            return false;
          }
          if (e.metaKey && !e.ctrlKey) return false;
          if (e.shiftKey) return false;
          if (floatingTermSocket && floatingTermSocket.readyState === WebSocket.OPEN) {
            floatingTermSocket.send(JSON.stringify({ type: 'signal', signal: 'SIGINT' }));
          }
          return false;
        }
        if (e.ctrlKey && (e.key === 'z' || e.key === 'Z')) {
          if (floatingTermSocket && floatingTermSocket.readyState === WebSocket.OPEN) {
            floatingTermSocket.send(JSON.stringify({ type: 'signal', signal: 'SIGTSTP' }));
          }
          return false;
        }
        if (e.ctrlKey && (e.key === 'd' || e.key === 'D')) {
          if (floatingTermSocket && floatingTermSocket.readyState === WebSocket.OPEN) {
            floatingTermSocket.send(JSON.stringify({ type: 'input', data: '\x04' }));
          }
          return false;
        }
        if (e.ctrlKey && (e.key === 'l' || e.key === 'L')) {
          if (floatingTermSocket && floatingTermSocket.readyState === WebSocket.OPEN) {
            floatingTermSocket.send(JSON.stringify({ type: 'input', data: '\x0c' }));
          }
          return false;
        }
        if (e.ctrlKey && (e.key === 'w' || e.key === 'W')) {
          if (floatingTermSocket && floatingTermSocket.readyState === WebSocket.OPEN) {
            floatingTermSocket.send(JSON.stringify({ type: 'input', data: '\x17' }));
          }
          return false;
        }
        return true;
      });

      t.onData((data) => {
        if (typeof isTerminalQueryResponse === 'function' && isTerminalQueryResponse(data)) return;
        if (floatingTermSocket && floatingTermSocket.readyState === WebSocket.OPEN) {
          if (floatingTermLastCols !== t.cols || floatingTermLastRows !== t.rows) {
            sendFloatingTermResize();
          }
          floatingTermSocket.send(new TextEncoder().encode(data));
        }
      });

      floatingTerm = t;
      floatingTermFit = fa;
      floatingTermInitialized = true;
      return true;
    }

    function connectFloatingTerminalWebSocket() {
      if (window.IS_READONLY) return;
      if (floatingTermReconnectTimer) { clearTimeout(floatingTermReconnectTimer); floatingTermReconnectTimer = null; }
      if (floatingTermPingTimer) { clearInterval(floatingTermPingTimer); floatingTermPingTimer = null; }
      if (floatingTermSocket && (floatingTermSocket.readyState === WebSocket.OPEN || floatingTermSocket.readyState === WebSocket.CONNECTING)) {
        return;
      }

      updateFloatingTermStatus('connecting', 'connecting...');
      const proto = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
      const wsUrl = `${proto}//${window.location.host}/ws?token=${encodeURIComponent(sessionToken)}&tab=${encodeURIComponent(FLOAT_TERM_TAB_ID)}`;
      const sock = new WebSocket(wsUrl);
      sock.binaryType = 'arraybuffer';
      floatingTermSocket = sock;

      sock.onopen = () => {
        floatingTermLastCols = null;
        floatingTermLastRows = null;
        updateFloatingTermStatus('connected', 'bash');
        scheduleFloatingTermFit();
        if (floatingTerm) floatingTerm.focus();
        floatingTermPingTimer = setInterval(() => {
          if (floatingTermSocket && floatingTermSocket.readyState === WebSocket.OPEN) {
            floatingTermSocket.send(JSON.stringify({ type: 'ping' }));
          }
        }, 15000);
      };

      sock.onmessage = (event) => {
        if (!floatingTerm) return;
        if (typeof event.data === 'string') {
          try {
            const msg = JSON.parse(event.data);
            if (msg.type === 'output') {
              floatingTerm.write(msg.data);
            } else if (msg.type === 'process_name' && msg.name) {
              updateFloatingTermStatus('connected', msg.name);
            } else if (msg.type === 'session_closed') {
              updateFloatingTermStatus('exited', 'closed');
            }
          } catch (err) {
            floatingTerm.write(event.data);
          }
        } else {
          floatingTerm.write(new Uint8Array(event.data));
        }
      };

      sock.onclose = (event) => {
        if (floatingTermPingTimer) { clearInterval(floatingTermPingTimer); floatingTermPingTimer = null; }
        if (floatingTermSocket === sock) floatingTermSocket = null;
        if (event && event.reason === 'Process exited') {
          updateFloatingTermStatus('exited', 'exited (↻ to restart)');
          return;
        }
        updateFloatingTermStatus('idle', 'disconnected');
      };
    }

    function openFloatingTerminal() {
      if (window.IS_READONLY) {
        showToast('Terminal unavailable in read-only mode');
        return;
      }
      const panel = document.getElementById('floating-terminal-panel');
      if (!panel) return;
      floatingTermMinimized = false;
      panel.classList.remove('hidden', 'is-minimized');
      const minBtn = document.getElementById('floating-term-min-btn');
      if (minBtn) minBtn.textContent = '−';

      restoreFloatingTermRect();
      ensureFloatingTerminalInit();
      connectFloatingTerminalWebSocket();
      updateFloatingTermButtonUI(true);
      scheduleFloatingTermFit();
      setTimeout(() => {
        if (floatingTerm) floatingTerm.focus();
      }, 40);
    }

    function closeFloatingTerminal() {
      const panel = document.getElementById('floating-terminal-panel');
      if (panel) panel.classList.add('hidden');
      updateFloatingTermButtonUI(false);
    }

    function toggleFloatingTerminal() {
      const panel = document.getElementById('floating-terminal-panel');
      if (!panel) return;
      if (panel.classList.contains('hidden')) {
        openFloatingTerminal();
      } else if (floatingTermMinimized) {
        toggleFloatingTerminalMinimize();
      } else {
        closeFloatingTerminal();
      }
    }

    function toggleFloatingTerminalMinimize() {
      const panel = document.getElementById('floating-terminal-panel');
      const minBtn = document.getElementById('floating-term-min-btn');
      if (!panel) return;
      floatingTermMinimized = !floatingTermMinimized;
      if (floatingTermMinimized) {
        panel.classList.add('is-minimized');
        if (minBtn) minBtn.textContent = '▢';
      } else {
        panel.classList.remove('is-minimized');
        const expandedH = parseFloat(panel.dataset.expandedHeight || '300');
        panel.style.height = `${Math.round(expandedH)}px`;
        if (minBtn) minBtn.textContent = '−';
        scheduleFloatingTermFit();
        if (floatingTerm) floatingTerm.focus();
      }
    }

    function cdFloatingTerminalToFileDir() {
      if (window.IS_READONLY) return;
      let targetDir = '/root';
      if (currentModalFilePath) {
        if (currentModalIsDir) {
          targetDir = currentModalFilePath;
        } else {
          const idx = currentModalFilePath.lastIndexOf('/');
          targetDir = idx > 0 ? currentModalFilePath.slice(0, idx) : '/';
        }
      }
      if (!floatingTermSocket || floatingTermSocket.readyState !== WebSocket.OPEN) {
        connectFloatingTerminalWebSocket();
        showToast('Connecting terminal...');
        return;
      }
      const escaped = targetDir.replace(/'/g, "'\\''");
      floatingTermSocket.send(JSON.stringify({ type: 'input', data: `cd '${escaped}'\r` }));
      if (floatingTerm) floatingTerm.focus();
    }

    async function restartFloatingTerminal() {
      if (window.IS_READONLY) return;
      try {
        if (floatingTermSocket) {
          try { floatingTermSocket.close(); } catch (e) {}
          floatingTermSocket = null;
        }
        await fetch(`/api/tab_close?tab=${encodeURIComponent(FLOAT_TERM_TAB_ID)}&token=${encodeURIComponent(sessionToken || '')}`, { method: 'POST' });
      } catch (e) {}
      if (floatingTerm) {
        floatingTerm.clear();
      }
      connectFloatingTerminalWebSocket();
    }

    function jumpToModalLine(lineNum) {
      if (!lineNum) return;
      const startLine = currentModalFileStartLine || 1;
      const relativeIdx = lineNum - startLine;
      const lineHeight = 24;
      const lineHighlight = document.getElementById('file-modal-target-line-highlight');
      if (lineHighlight) {
        lineHighlight.style.top = `${relativeIdx * lineHeight}px`;
        lineHighlight.style.height = `${lineHeight}px`;
        lineHighlight.classList.remove('hidden');
      }
      const vp = document.getElementById('file-modal-viewport');
      if (vp) {
        const scrollPos = Math.max(0, (relativeIdx * lineHeight) - 80);
        vp.scrollTo({ top: scrollPos, behavior: 'smooth' });
      }
    }

    let fileFindQuery = '';
    let fileFindMatches = [];
    let fileFindIndex = -1;

    function openFileFindBar() {
      const bar = document.getElementById('file-modal-find-bar');
      const input = document.getElementById('file-modal-find-input');
      if (!bar || !input) return;
      bar.classList.remove('hidden');
      input.focus();
      input.select();
      if (input.value) {
        onFileFindInput();
      }
    }

    function closeFileFindBar() {
      const bar = document.getElementById('file-modal-find-bar');
      if (bar) bar.classList.add('hidden');
      fileFindMatches = [];
      fileFindIndex = -1;
      const countEl = document.getElementById('file-modal-find-count');
      if (countEl) countEl.textContent = '0/0';
      const highlight = document.getElementById('file-modal-target-line-highlight');
      if (highlight) highlight.classList.add('hidden');
    }

    function onFileFindInput() {
      const input = document.getElementById('file-modal-find-input');
      const countEl = document.getElementById('file-modal-find-count');
      if (!input) return;
      fileFindQuery = input.value;
      fileFindMatches = [];
      fileFindIndex = -1;

      if (!fileFindQuery) {
        if (countEl) countEl.textContent = '0/0';
        const highlight = document.getElementById('file-modal-target-line-highlight');
        if (highlight) highlight.classList.add('hidden');
        return;
      }

      const qLower = fileFindQuery.toLowerCase();

      if (isModalEditing) {
        const editor = document.getElementById('file-modal-code-editor');
        if (!editor) return;
        const text = editor.value.toLowerCase();
        let idx = 0;
        while ((idx = text.indexOf(qLower, idx)) !== -1) {
          fileFindMatches.push({ start: idx, end: idx + fileFindQuery.length });
          idx += fileFindQuery.length;
        }
      } else {
        const raw = currentModalFileContent || '';
        const lines = raw.split('\n');
        const startLine = currentModalFileStartLine || 1;
        lines.forEach((lineText, lIdx) => {
          if (lineText.toLowerCase().includes(qLower)) {
            fileFindMatches.push({ line: startLine + lIdx, text: lineText });
          }
        });
      }

      if (fileFindMatches.length > 0) {
        navigateFileFind(1);
      } else {
        if (countEl) countEl.textContent = '0/0';
        const highlight = document.getElementById('file-modal-target-line-highlight');
        if (highlight) highlight.classList.add('hidden');
      }
    }

    function onFileFindKeydown(e) {
      if (e.key === 'Enter') {
        e.preventDefault();
        navigateFileFind(e.shiftKey ? -1 : 1);
      } else if (e.key === 'Escape') {
        e.preventDefault();
        closeFileFindBar();
      }
    }

    function navigateFileFind(delta) {
      if (fileFindMatches.length === 0) return;
      if (fileFindIndex === -1) {
        fileFindIndex = delta > 0 ? 0 : fileFindMatches.length - 1;
      } else {
        fileFindIndex = (fileFindIndex + delta + fileFindMatches.length) % fileFindMatches.length;
      }

      const countEl = document.getElementById('file-modal-find-count');
      if (countEl) {
        countEl.textContent = `${fileFindIndex + 1}/${fileFindMatches.length}`;
      }

      const cur = fileFindMatches[fileFindIndex];
      if (!cur) return;

      if (isModalEditing) {
        const editor = document.getElementById('file-modal-code-editor');
        if (editor) {
          editor.focus();
          editor.setSelectionRange(cur.start, cur.end);
          const textBefore = editor.value.substring(0, cur.start);
          const lineNum = textBefore.split('\n').length;
          editor.scrollTop = Math.max(0, (lineNum - 5) * 24);
        }
      } else if (cur.line) {
        jumpToModalLine(cur.line);
      }
    }

    let fileModalFollowing = false;
    let fileModalFollowInterval = null;
    let fileModalFollowOffset = 0;
    let currentModalFileSize = 0;

    function toggleLogFollow() {
      if (fileModalFollowing) {
        stopLogFollow();
      } else {
        startLogFollow();
      }
    }

    function startLogFollow() {
      fileModalFollowing = true;
      const followBtn = document.getElementById('file-modal-follow-btn');
      const followLabel = document.getElementById('file-modal-follow-label');
      if (followBtn) {
        followBtn.className = 'px-2.5 py-1.5 bg-emerald-500/20 border border-emerald-500/40 text-emerald-300 rounded-xl text-xs transition flex items-center gap-1 font-medium animate-pulse';
      }
      if (followLabel) followLabel.textContent = 'Following (live)';

      fileModalFollowOffset = currentModalFileSize || (currentModalFileContent ? (new Blob([currentModalFileContent])).size : 0);

      if (fileModalFollowInterval) clearInterval(fileModalFollowInterval);
      fileModalFollowInterval = setInterval(pollLogFollow, 1500);

      const viewport = document.getElementById('file-modal-viewport');
      if (viewport) viewport.scrollTop = viewport.scrollHeight;
    }

    function stopLogFollow() {
      fileModalFollowing = false;
      if (fileModalFollowInterval) {
        clearInterval(fileModalFollowInterval);
        fileModalFollowInterval = null;
      }
      const followBtn = document.getElementById('file-modal-follow-btn');
      const followLabel = document.getElementById('file-modal-follow-label');
      if (followBtn) {
        followBtn.className = 'px-2.5 py-1.5 bg-slate-900 hover:bg-slate-800 border border-slate-700 rounded-xl text-xs text-slate-300 hover:text-white transition flex items-center gap-1 font-medium';
      }
      if (followLabel) followLabel.textContent = 'Follow';
    }

    async function pollLogFollow() {
      if (!fileModalFollowing || !currentModalFilePath || isModalEditing) {
        stopLogFollow();
        return;
      }
      try {
        const fileParam = encodeURIComponent(currentModalFilePath);
        const offsetParam = `offset=${fileModalFollowOffset}`;
        const tabParam = (currentModalFileTabId || activeTabId) ? `tab=${encodeURIComponent(currentModalFileTabId || activeTabId)}` : '';
        const tokenParam = sessionToken ? `token=${encodeURIComponent(sessionToken)}` : '';
        const qs = [`file=${fileParam}`, offsetParam, tabParam, tokenParam].filter(Boolean).join('&');
        const res = await fetch(`/api/view?${qs}`);
        if (!res.ok) return;

        const newOffsetHeader = res.headers.get('X-File-Offset');
        const isTruncated = res.headers.get('X-Truncated') === '1';
        if (newOffsetHeader) {
          fileModalFollowOffset = parseInt(newOffsetHeader, 10);
        }
        const chunk = await res.text();
        if (!chunk) return;

        if (isTruncated) {
          currentModalFileContent = chunk;
        } else {
          currentModalFileContent = (currentModalFileContent || '') + chunk;
        }

        const lines = currentModalFileContent.split('\n');
        currentModalFileTotalLines = lines.length;
        currentModalFileEndLine = lines.length;

        const codeText = document.getElementById('file-modal-code-text');
        if (codeText) {
          codeText.textContent = currentModalFileContent;
        }
        const lineNumEl = document.getElementById('file-modal-line-numbers');
        if (lineNumEl) {
          let lineNums = '';
          for (let i = 1; i <= currentModalFileTotalLines; i++) {
            lineNums += (i === 1 ? '' : '\n') + i;
          }
          lineNumEl.textContent = lineNums;
        }
        const metaLines = document.getElementById('file-modal-meta-lines');
        if (metaLines) metaLines.textContent = `Lines: ${currentModalFileTotalLines}`;

        const viewport = document.getElementById('file-modal-viewport');
        if (viewport) {
          viewport.scrollTop = viewport.scrollHeight;
        }
      } catch (err) {}
    }

    let currentDbColumns = [];
    let currentDbRows = [];
    let isDbTableWrap = false;
    let currentPdfAbortController = null;
    let currentPdfBlobUrl = null;

    async function openPdfModal(path, tabId, parentDir = null) {
      if (!path) return;
      path = cleanCandidatePath(path);
      hideFileHoverMenu();
      closeImagePreviewModal(false, true);
      if (!isRestoringModalHistory) {
        modalNavStack = [];
      }
      currentModalIsDir = false;
      currentModalDirPath = '';
      modalParentDirPath = (parentDir !== undefined && parentDir !== null) ? parentDir : null;
      currentModalFilePath = path;
      currentModalFileTabId = tabId || activeTabId;
      updateModalBackButtons();
      currentModalFileType = 'pdf';
      isModalEditing = false;

      if (currentPdfAbortController) {
        try { currentPdfAbortController.abort(); } catch (e) {}
        currentPdfAbortController = null;
      }
      if (currentPdfBlobUrl) {
        URL.revokeObjectURL(currentPdfBlobUrl);
        currentPdfBlobUrl = null;
      }

      const modal = document.getElementById('file-content-modal');
      const titleEl = document.getElementById('file-modal-title');
      const pathEl = document.getElementById('file-modal-path');
      const iconEl = document.getElementById('file-modal-icon');
      const lineBadge = document.getElementById('file-modal-line-badge');
      const sizeBadge = document.getElementById('file-modal-size-badge');
      const codeWrap = document.getElementById('file-modal-code-wrap');
      const previewWrap = document.getElementById('file-modal-preview-wrap');
      const mdWrap = document.getElementById('file-modal-markdown-wrap');
      const dirWrap = document.getElementById('file-modal-dir-wrap');
      const dbWrap = document.getElementById('file-modal-db-wrap');
      const pdfWrap = document.getElementById('file-modal-pdf-wrap');
      const pdfFrame = document.getElementById('file-modal-pdf-frame');
      const viewModeGroup = document.getElementById('file-modal-view-mode');
      const showImagesBtn = document.getElementById('file-modal-show-images-btn');
      const refsStrip = document.getElementById('file-modal-refs-strip');
      const openTabBtn = document.getElementById('file-modal-open-tab-btn');
      const cdBtn = document.getElementById('file-modal-cd-btn');
      const editBtn = document.getElementById('file-modal-edit-btn');
      const nanoBtn = document.getElementById('file-modal-nano-btn');
      const saveBtn = document.getElementById('file-modal-save-btn');
      const cancelBtn = document.getElementById('file-modal-cancel-edit-btn');
      const copyBtn = document.getElementById('file-modal-copy-btn');
      const dlBtn = document.getElementById('file-modal-dl-btn');
      const metaEncoding = document.getElementById('file-modal-meta-encoding');
      const metaLines = document.getElementById('file-modal-meta-lines');
      const metaSize = document.getElementById('file-modal-meta-size');

      const fileName = path.split('/').pop() || path;
      if (titleEl) titleEl.textContent = fileName;
      if (pathEl) pathEl.textContent = path;
      if (iconEl) iconEl.textContent = '📕';
      if (lineBadge) lineBadge.classList.add('hidden');
      if (sizeBadge) sizeBadge.classList.add('hidden');

      if (viewModeGroup) { viewModeGroup.classList.add('hidden'); viewModeGroup.classList.remove('flex'); }
      if (showImagesBtn) { showImagesBtn.classList.add('hidden'); showImagesBtn.classList.remove('flex'); }
      if (refsStrip) refsStrip.classList.add('hidden');
      if (openTabBtn) openTabBtn.classList.remove('hidden');
      if (cdBtn) cdBtn.classList.add('hidden');
      if (editBtn) editBtn.classList.add('hidden');
      if (nanoBtn) nanoBtn.classList.add('hidden');
      if (saveBtn) saveBtn.classList.add('hidden');
      if (cancelBtn) cancelBtn.classList.add('hidden');
      if (copyBtn) copyBtn.classList.add('hidden');
      if (dlBtn) dlBtn.classList.remove('hidden');

      if (codeWrap) codeWrap.classList.add('hidden');
      if (previewWrap) previewWrap.classList.add('hidden');
      if (mdWrap) mdWrap.classList.add('hidden');
      if (dirWrap) dirWrap.classList.add('hidden');
      if (dbWrap) dbWrap.classList.add('hidden');
      if (pdfWrap) pdfWrap.classList.remove('hidden');
      if (modal) modal.classList.remove('hidden');

      if (metaLines) metaLines.textContent = 'PDF Document';
      if (metaSize) metaSize.textContent = '';
      if (metaEncoding) metaEncoding.textContent = 'Mode: PDF Viewer';

      const pdfLoading = document.getElementById('file-modal-pdf-loading');
      const pdfProgress = document.getElementById('file-modal-pdf-progress');
      const pdfLoadingName = document.getElementById('file-modal-pdf-loading-name');
      const pdfLoadingHint = document.getElementById('file-modal-pdf-loading-hint');
      const pdfActions = document.getElementById('file-modal-pdf-actions');
      const pdfBarTrack = document.getElementById('file-modal-pdf-bar-track');

      if (pdfLoading) pdfLoading.classList.remove('hidden');
      if (pdfProgress) pdfProgress.style.width = '0%';
      if (pdfActions) pdfActions.classList.add('hidden');
      if (pdfBarTrack) pdfBarTrack.classList.remove('hidden');
      if (pdfLoadingName) pdfLoadingName.textContent = ` ${fileName}`;
      if (pdfLoadingHint) pdfLoadingHint.textContent = 'Connecting to server…';

      if (pdfFrame) {
        pdfFrame.onload = null;
        pdfFrame.onerror = null;
        pdfFrame.src = '';
        pdfFrame.classList.remove('opacity-100');
      }

      currentPdfAbortController = new AbortController();
      const signal = currentPdfAbortController.signal;

      const fileParam = `file=${encodeURIComponent(path)}`;
      const tabParam = (tabId || activeTabId) ? `tab=${encodeURIComponent(tabId || activeTabId)}` : '';
      const tokenParam = sessionToken ? `token=${encodeURIComponent(sessionToken)}` : '';
      const qs = [fileParam, tabParam, tokenParam].filter(Boolean).join('&');
      const url = `/api/view?${qs}`;

      try {
        const response = await fetch(url, { signal });
        if (!response.ok) {
          throw new Error(`HTTP ${response.status}: ${response.statusText || 'Unable to fetch file'}`);
        }

        const contentLengthHeader = response.headers.get('content-length');
        const totalBytes = contentLengthHeader ? parseInt(contentLengthHeader, 10) : 0;
        if (totalBytes && metaSize) {
          metaSize.textContent = formatBytes(totalBytes);
        }
        if (totalBytes && sizeBadge) {
          sizeBadge.textContent = formatBytes(totalBytes);
          sizeBadge.classList.remove('hidden');
        }

        const reader = response.body ? response.body.getReader() : null;
        let receivedBytes = 0;
        let chunks = [];

        if (reader) {
          while (true) {
            const { done, value } = await reader.read();
            if (done) break;
            if (value) {
              chunks.push(value);
              receivedBytes += value.length;
              if (totalBytes > 0) {
                const pct = Math.min(100, Math.round((receivedBytes / totalBytes) * 100));
                if (pdfProgress) pdfProgress.style.width = `${pct}%`;
                if (pdfLoadingHint) {
                  pdfLoadingHint.textContent = `${formatBytes(receivedBytes)} / ${formatBytes(totalBytes)} (${pct}%)`;
                }
              } else {
                if (pdfLoadingHint) {
                  pdfLoadingHint.textContent = `${formatBytes(receivedBytes)} downloaded`;
                }
              }
            }
          }
        } else {
          const blobData = await response.blob();
          chunks = [blobData];
          receivedBytes = blobData.size;
        }

        if (pdfProgress) pdfProgress.style.width = '100%';
        if (pdfLoadingHint) pdfLoadingHint.textContent = 'Rendering PDF…';

        const pdfBlob = new Blob(chunks, { type: 'application/pdf' });
        currentPdfBlobUrl = URL.createObjectURL(pdfBlob);

        if (pdfFrame) {
          let hasRendered = false;
          const showPdf = () => {
            if (hasRendered) return;
            hasRendered = true;
            if (pdfLoading) pdfLoading.classList.add('hidden');
            if (pdfFrame) pdfFrame.classList.add('opacity-100');
          };

          pdfFrame.onload = showPdf;
          pdfFrame.onerror = () => {
            if (pdfLoadingHint) pdfLoadingHint.textContent = 'Browser blocked embedded preview. Open in tab or download below.';
            if (pdfBarTrack) pdfBarTrack.classList.add('hidden');
            if (pdfActions) pdfActions.classList.remove('hidden');
          };

          pdfFrame.src = currentPdfBlobUrl;

          // Seamless reveal fallback for Chromium's PDF plugin where onload might not bubble
          setTimeout(showPdf, 250);
        }
      } catch (err) {
        if (err.name === 'AbortError') return;
        console.error('[Fire SSH] Error loading PDF:', err);
        if (pdfLoadingHint) pdfLoadingHint.textContent = `Failed to load PDF: ${err.message || err}`;
        if (pdfBarTrack) pdfBarTrack.classList.add('hidden');
        if (pdfActions) {
          pdfActions.classList.remove('hidden');
          const retryBtn = document.getElementById('file-modal-pdf-retry-btn');
          if (retryBtn) retryBtn.onclick = () => openPdfModal(path, tabId, parentDir);
        }
      }
    }

    async function openDatabaseModal(path, tabId, statData, parentDir = null) {
      if (!path) return;
      path = cleanCandidatePath(path);
      hideFileHoverMenu();
      closeImagePreviewModal(false, true);
      if (!isRestoringModalHistory) {
        modalNavStack = [];
      }

      currentModalIsDir = false;
      currentModalDirPath = '';
      modalParentDirPath = (parentDir !== undefined && parentDir !== null) ? parentDir : null;
      currentModalFilePath = path;
      currentModalFileTabId = tabId || activeTabId;
      currentModalFileType = 'database';
      isModalEditing = false;
      isDbTableWrap = false;
      updateModalBackButtons();
      const showImagesBtn = document.getElementById('file-modal-show-images-btn');
      if (showImagesBtn) showImagesBtn.classList.add('hidden');
      const hideHeadersBtn = document.getElementById('file-modal-hide-headers-btn');
      if (hideHeadersBtn) hideHeadersBtn.classList.add('hidden');
      const refsStrip = document.getElementById('file-modal-refs-strip');
      if (refsStrip) refsStrip.classList.add('hidden');

      const modal = document.getElementById('file-content-modal');
      const titleEl = document.getElementById('file-modal-title');
      const pathEl = document.getElementById('file-modal-path');
      const iconEl = document.getElementById('file-modal-icon');
      const lineBadge = document.getElementById('file-modal-line-badge');
      const sizeBadge = document.getElementById('file-modal-size-badge');
      const spinner = document.getElementById('file-modal-spinner');
      const errorEl = document.getElementById('file-modal-error');
      const errorMsg = document.getElementById('file-modal-error-msg');
      const codeWrap = document.getElementById('file-modal-code-wrap');
      const previewWrap = document.getElementById('file-modal-preview-wrap');
      const mdWrap = document.getElementById('file-modal-markdown-wrap');
      const dirWrap = document.getElementById('file-modal-dir-wrap');
      const dbWrap = document.getElementById('file-modal-db-wrap');
      const viewModeGroup = document.getElementById('file-modal-view-mode');
      const openTabBtn = document.getElementById('file-modal-open-tab-btn');
      const cdBtn = document.getElementById('file-modal-cd-btn');
      const editBtn = document.getElementById('file-modal-edit-btn');
      const nanoBtn = document.getElementById('file-modal-nano-btn');
      const saveBtn = document.getElementById('file-modal-save-btn');
      const cancelBtn = document.getElementById('file-modal-cancel-edit-btn');
      const copyBtn = document.getElementById('file-modal-copy-btn');
      const dlBtn = document.getElementById('file-modal-dl-btn');
      const metaLines = document.getElementById('file-modal-meta-lines');
      const metaSize = document.getElementById('file-modal-meta-size');
      const metaEncoding = document.getElementById('file-modal-meta-encoding');

      const fileName = path.split('/').pop() || path;
      if (titleEl) titleEl.textContent = fileName;
      if (pathEl) pathEl.textContent = path;
      if (iconEl) iconEl.textContent = '🗄️';

      // Hide non-DB controls
      if (viewModeGroup) { viewModeGroup.classList.add('hidden'); viewModeGroup.classList.remove('flex'); }
      if (openTabBtn) openTabBtn.classList.add('hidden');
      if (cdBtn) cdBtn.classList.add('hidden');
      if (editBtn) editBtn.classList.add('hidden');
      if (nanoBtn) nanoBtn.classList.add('hidden');
      if (saveBtn) saveBtn.classList.add('hidden');
      if (cancelBtn) cancelBtn.classList.add('hidden');
      if (copyBtn) copyBtn.classList.add('hidden');
      if (dlBtn) dlBtn.classList.remove('hidden');

      if (codeWrap) codeWrap.classList.add('hidden');
      if (previewWrap) previewWrap.classList.add('hidden');
      if (mdWrap) mdWrap.classList.add('hidden');
      if (dirWrap) dirWrap.classList.add('hidden');
      if (dbWrap) dbWrap.classList.remove('hidden');
      if (modal) modal.classList.remove('hidden');

      if (spinner) spinner.classList.remove('hidden');
      if (errorEl) errorEl.classList.add('hidden');

      if (metaEncoding) metaEncoding.textContent = 'Mode: SQLite Database';

      // Reset DB UI elements
      const tablesListEl = document.getElementById('file-modal-db-tables-list');
      const queryInput = document.getElementById('file-modal-db-query-input');
      const thead = document.getElementById('file-modal-db-thead');
      const tbody = document.getElementById('file-modal-db-tbody');
      const emptyEl = document.getElementById('file-modal-db-empty');
      const statusText = document.getElementById('file-modal-db-status-text');
      const statusStats = document.getElementById('file-modal-db-status-stats');
      const wrapBtn = document.getElementById('file-modal-db-wrap-btn');
      const wrapLabel = document.getElementById('file-modal-db-wrap-label');

      if (tablesListEl) tablesListEl.innerHTML = '';
      if (queryInput) queryInput.value = '';
      if (thead) thead.innerHTML = '';
      if (tbody) tbody.innerHTML = '';
      if (emptyEl) emptyEl.classList.add('hidden');
      if (statusText) statusText.textContent = 'Loading database schema...';
      if (statusStats) statusStats.textContent = '';
      if (wrapBtn) {
        wrapBtn.classList.remove('bg-sky-500/20', 'text-sky-300', 'border-sky-500/40');
        wrapBtn.classList.add('bg-slate-800', 'text-slate-300');
      }
      if (wrapLabel) wrapLabel.textContent = 'Wrap';
      currentDbColumns = [];
      currentDbRows = [];

      try {
        const fileParam = `file=${encodeURIComponent(path)}`;
        const tabParam = (tabId || activeTabId) ? `tab=${encodeURIComponent(tabId || activeTabId)}` : '';
        const tokenParam = sessionToken ? `token=${encodeURIComponent(sessionToken)}` : '';
        const qs = [fileParam, tabParam, tokenParam].filter(Boolean).join('&');
        const res = await fetch(`/api/db/tables?${qs}`);
        if (!res.ok) {
          const errData = await res.json().catch(() => ({}));
          throw new Error(errData.error || `HTTP ${res.status}: Failed to inspect database`);
        }
        const data = await res.json();
        if (!data.success) {
          throw new Error(data.error || 'Failed to inspect database');
        }

        const tables = data.tables || [];
        if (lineBadge) lineBadge.textContent = `${tables.length} table${tables.length === 1 ? '' : 's'}`;
        if (metaLines) metaLines.textContent = `Tables: ${tables.length}`;

        renderDbTablesList(tables);

        if (tables.length > 0) {
          selectDbTable(tables[0].name);
        } else {
          if (statusText) statusText.textContent = 'No user tables found in database';
          if (emptyEl) {
            emptyEl.classList.remove('hidden');
            const emptyMsg = document.getElementById('file-modal-db-empty-msg');
            if (emptyMsg) emptyMsg.textContent = 'This database has no tables.';
          }
        }
      } catch (err) {
        if (errorEl) errorEl.classList.remove('hidden');
        if (errorMsg) errorMsg.textContent = err.message || 'Unable to load database';
        if (statusText) statusText.textContent = `Error: ${err.message}`;
      } finally {
        if (spinner) spinner.classList.add('hidden');
      }
    }

    function renderDbTablesList(tables) {
      const container = document.getElementById('file-modal-db-tables-list');
      if (!container) return;
      container.innerHTML = '';

      if (!tables || tables.length === 0) {
        container.innerHTML = '<span class="text-slate-500 italic text-[11px]">No tables</span>';
        return;
      }

      tables.forEach((tbl) => {
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'db-table-pill px-2.5 py-1 rounded-lg bg-slate-800 hover:bg-slate-700 hover:text-white text-slate-300 font-mono text-xs transition flex items-center gap-1.5 whitespace-nowrap shrink-0 border border-slate-700/60';
        btn.dataset.table = tbl.name;
        btn.innerHTML = `<span>📋</span> <span class="font-medium">${escapeHtml(tbl.name)}</span> <span class="text-[10px] text-slate-400 bg-slate-900/80 px-1.5 py-0.2 rounded-full border border-slate-700/40">${tbl.count}</span>`;
        btn.onclick = () => selectDbTable(tbl.name);
        container.appendChild(btn);
      });
    }

    function selectDbTable(tableName) {
      const pills = document.querySelectorAll('.db-table-pill');
      pills.forEach(p => {
        if (p.dataset.table === tableName) {
          p.classList.add('bg-sky-500/20', 'text-sky-300', 'border-sky-500/40');
          p.classList.remove('bg-slate-800', 'text-slate-300', 'border-slate-700/60');
        } else {
          p.classList.remove('bg-sky-500/20', 'text-sky-300', 'border-sky-500/40');
          p.classList.add('bg-slate-800', 'text-slate-300', 'border-slate-700/60');
        }
      });

      const queryInput = document.getElementById('file-modal-db-query-input');
      if (queryInput) {
        queryInput.value = `SELECT * FROM "${tableName}" LIMIT 50;`;
      }
      runCurrentDbQuery();
    }

    async function runCurrentDbQuery() {
      const queryInput = document.getElementById('file-modal-db-query-input');
      const runBtn = document.getElementById('file-modal-db-run-btn');
      const statusText = document.getElementById('file-modal-db-status-text');
      const statusStats = document.getElementById('file-modal-db-status-stats');
      const thead = document.getElementById('file-modal-db-thead');
      const tbody = document.getElementById('file-modal-db-tbody');
      const emptyEl = document.getElementById('file-modal-db-empty');
      const emptyMsg = document.getElementById('file-modal-db-empty-msg');

      if (!queryInput || !currentModalFilePath) return;
      const sql = queryInput.value.trim();
      if (!sql) return;

      const origBtnHtml = runBtn ? runBtn.innerHTML : '';
      if (runBtn) {
        runBtn.disabled = true;
        runBtn.innerHTML = '<span class="animate-spin">⟳</span> <span>Running...</span>';
      }
      if (statusText) statusText.textContent = 'Executing query...';
      if (statusStats) statusStats.textContent = '';
      if (emptyEl) emptyEl.classList.add('hidden');

      try {
        const payload = {
          file: currentModalFilePath,
          query: sql,
          tab: currentModalFileTabId || activeTabId
        };
        const tokenParam = sessionToken ? `?token=${encodeURIComponent(sessionToken)}` : '';
        const res = await fetch(`/api/db/query${tokenParam}`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload)
        });

        const data = await res.json();
        if (!res.ok || !data.success) {
          throw new Error(data.error || `HTTP ${res.status}: Query failed`);
        }

        currentDbColumns = data.columns || [];
        currentDbRows = data.rows || [];
        renderDbResults(currentDbColumns, currentDbRows);

        if (statusText) {
          statusText.innerHTML = `<span class="text-emerald-400">✓ Query OK:</span> <span class="text-slate-300 font-mono">${escapeHtml(sql.length > 60 ? sql.slice(0, 57) + '...' : sql)}</span>`;
        }
        if (statusStats) {
          statusStats.textContent = `${data.count} row${data.count === 1 ? '' : 's'} (${data.execution_time_ms} ms)`;
        }
      } catch (err) {
        if (thead) thead.innerHTML = '';
        if (tbody) tbody.innerHTML = '';
        currentDbColumns = [];
        currentDbRows = [];
        if (emptyEl) {
          emptyEl.classList.remove('hidden');
          if (emptyMsg) emptyMsg.textContent = err.message || 'Query execution failed';
        }
        if (statusText) {
          statusText.innerHTML = `<span class="text-red-400 font-semibold">✕ Error:</span> <span class="text-red-300">${escapeHtml(err.message)}</span>`;
        }
      } finally {
        if (runBtn) {
          runBtn.disabled = false;
          runBtn.innerHTML = origBtnHtml;
        }
      }
    }

    function toggleDbTableWrap() {
      isDbTableWrap = !isDbTableWrap;
      const wrapBtn = document.getElementById('file-modal-db-wrap-btn');
      const wrapLabel = document.getElementById('file-modal-db-wrap-label');
      if (wrapBtn) {
        if (isDbTableWrap) {
          wrapBtn.classList.add('bg-sky-500/20', 'text-sky-300', 'border-sky-500/40');
          wrapBtn.classList.remove('bg-slate-800', 'text-slate-300');
        } else {
          wrapBtn.classList.remove('bg-sky-500/20', 'text-sky-300', 'border-sky-500/40');
          wrapBtn.classList.add('bg-slate-800', 'text-slate-300');
        }
      }
      if (wrapLabel) {
        wrapLabel.textContent = isDbTableWrap ? 'Unwrap' : 'Wrap';
      }
      renderDbResults(currentDbColumns, currentDbRows);
    }

    function setDbQueryLimit(limit) {
      const queryInput = document.getElementById('file-modal-db-query-input');
      if (!queryInput) return;
      let sql = queryInput.value.trim();
      if (!sql) return;

      if (/LIMIT\s+\d+/i.test(sql)) {
        sql = sql.replace(/LIMIT\s+\d+/i, `LIMIT ${limit}`);
      } else {
        sql = sql.replace(/;?\s*$/, ` LIMIT ${limit};`);
      }
      queryInput.value = sql;
      runCurrentDbQuery();
    }

    function exportDbResultsCsv() {
      if (!currentDbColumns || currentDbColumns.length === 0 || !currentDbRows || currentDbRows.length === 0) {
        showToast('No query results to export');
        return;
      }

      const escapeCsvCell = (val) => {
        if (val === null || val === undefined) return '';
        const str = String(val);
        if (str.includes(',') || str.includes('"') || str.includes('\n') || str.includes('\r')) {
          return '"' + str.replace(/"/g, '""') + '"';
        }
        return str;
      };

      const headerLine = currentDbColumns.map(escapeCsvCell).join(',');
      const rowLines = currentDbRows.map(row => {
        return currentDbColumns.map(col => escapeCsvCell(row[col])).join(',');
      });

      const csvContent = [headerLine, ...rowLines].join('\r\n');
      const blob = new Blob([csvContent], { type: 'text/csv;charset=utf-8;' });
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      const baseName = (currentModalFilePath.split('/').pop() || 'query_results').replace(/\.[^.]+$/, '');
      a.href = url;
      a.download = `${baseName}_export.csv`;
      document.body.appendChild(a);
      a.click();
      document.body.removeChild(a);
      URL.revokeObjectURL(url);
      showToast(`Exported ${currentDbRows.length} rows to CSV`);
    }

    function exportDbResultsJson() {
      if (!currentDbRows || currentDbRows.length === 0) {
        showToast('No query results to export');
        return;
      }
      const jsonStr = JSON.stringify(currentDbRows, null, 2);
      const blob = new Blob([jsonStr], { type: 'application/json;charset=utf-8;' });
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      const baseName = (currentModalFilePath.split('/').pop() || 'query_results').replace(/\.[^.]+$/, '');
      a.href = url;
      a.download = `${baseName}_export.json`;
      document.body.appendChild(a);
      a.click();
      document.body.removeChild(a);
      URL.revokeObjectURL(url);
      showToast(`Exported ${currentDbRows.length} rows to JSON`);
    }

    function renderDbResults(columns, rows) {
      currentDbColumns = columns || [];
      currentDbRows = rows || [];
      const thead = document.getElementById('file-modal-db-thead');
      const tbody = document.getElementById('file-modal-db-tbody');
      const emptyEl = document.getElementById('file-modal-db-empty');
      const emptyMsg = document.getElementById('file-modal-db-empty-msg');
      if (!thead || !tbody) return;

      thead.innerHTML = '';
      tbody.innerHTML = '';

      if (!columns || columns.length === 0) {
        if (emptyEl) {
          emptyEl.classList.remove('hidden');
          if (emptyMsg) emptyMsg.textContent = 'Query executed successfully. (0 columns)';
        }
        return;
      }

      // Render Header
      const headerRow = document.createElement('tr');
      headerRow.className = 'border-b border-slate-700/80 bg-slate-900/90';

      const thIdx = document.createElement('th');
      thIdx.className = 'px-3 py-2 text-slate-500 font-semibold text-[11px] select-none text-right w-12 border-r border-slate-800/80';
      thIdx.textContent = '#';
      headerRow.appendChild(thIdx);

      columns.forEach(col => {
        const th = document.createElement('th');
        th.className = 'px-3 py-2 text-slate-300 font-semibold text-xs tracking-wider whitespace-nowrap border-r border-slate-800/80 last:border-r-0';
        th.textContent = col;
        headerRow.appendChild(th);
      });
      thead.appendChild(headerRow);

      if (!rows || rows.length === 0) {
        if (emptyEl) {
          emptyEl.classList.remove('hidden');
          if (emptyMsg) emptyMsg.textContent = 'Query returned 0 rows.';
        }
        return;
      }

      if (emptyEl) emptyEl.classList.add('hidden');

      // Render Rows
      rows.forEach((row, idx) => {
        const tr = document.createElement('tr');
        tr.className = 'hover:bg-slate-800/40 transition border-b border-slate-800/60 font-mono text-xs';

        const tdIdx = document.createElement('td');
        tdIdx.className = 'px-3 py-1.5 text-slate-500 select-none text-right border-r border-slate-800/80 bg-slate-950/30';
        tdIdx.textContent = idx + 1;
        tr.appendChild(tdIdx);

        columns.forEach(col => {
          const td = document.createElement('td');
          const baseClass = isDbTableWrap
            ? 'px-3 py-1.5 whitespace-pre-wrap break-words max-w-xl min-w-[120px] border-r border-slate-800/80 last:border-r-0 text-slate-200 select-text cursor-pointer hover:bg-slate-800/60 transition'
            : 'px-3 py-1.5 whitespace-nowrap overflow-hidden text-ellipsis max-w-md min-w-[100px] border-r border-slate-800/80 last:border-r-0 text-slate-200 select-text cursor-pointer hover:bg-slate-800/60 transition';
          td.className = baseClass;
          const val = row[col];
          const rawStr = (val !== null && val !== undefined) ? String(val) : 'NULL';
          td.title = `${col}: ${rawStr}\n(Click to copy)`;
          td.onclick = () => {
            const sel = window.getSelection();
            if (sel && sel.toString().length > 0) return;
            navigator.clipboard.writeText(rawStr).then(() => {
              showToast(`Copied ${col} value`);
            }).catch(() => {});
          };

          if (val === null || val === undefined) {
            td.innerHTML = '<span class="text-slate-500 italic select-none">NULL</span>';
          } else if (typeof val === 'boolean') {
            td.innerHTML = `<span class="text-amber-400 font-semibold">${val}</span>`;
          } else if (typeof val === 'number') {
            td.innerHTML = `<span class="text-emerald-400 font-mono">${val}</span>`;
          } else {
            td.textContent = String(val);
          }
          tr.appendChild(td);
        });
        tbody.appendChild(tr);
      });
    }

    function copyModalFilePath() {
      const p = currentModalDirPath || currentModalFilePath;
      if (!p) return;
      navigator.clipboard.writeText(p).then(() => {
        showToast('Path copied to clipboard!');
      }).catch(() => {
        showToast(currentModalFilePath);
      });
    }

    function copyModalFileContent() {
      if (currentModalFileContent === undefined || currentModalFileContent === null) return;
      navigator.clipboard.writeText(currentModalFileContent).then(() => {
        const copyLabel = document.getElementById('file-modal-copy-label');
        if (copyLabel) {
          const orig = copyLabel.textContent;
          copyLabel.textContent = 'Copied!';
          setTimeout(() => { copyLabel.textContent = orig; }, 1500);
        }
        showToast('File content copied to clipboard!');
      }).catch(() => {
        showToast('Failed to copy content');
      });
    }

    function editModalFileInNewTab() {
      if (!currentModalFilePath) return;
      const p = currentModalFilePath;
      const fileName = p.split('/').pop() || p;
      closeFileContentModal(true);
      openTabWithCommand(`edit ${fileName}`, `nano ${quoteShellArg(p)}`);
    }

    function downloadModalFile() {
      if (!currentModalFilePath) return;
      const dlUrl = buildImageUrl(currentModalFilePath, currentModalFileTabId, true);
      const a = document.createElement('a');
      a.href = dlUrl;
      document.body.appendChild(a);
      a.click();
      document.body.removeChild(a);
      showToast(`Downloading ${currentModalFilePath.split('/').pop()}...`);
    }

    function resetMediaModalState() {
      const img = document.getElementById('image-modal-img');
      const videoEl = document.getElementById('image-modal-video');
      const audioEl = document.getElementById('image-modal-audio');
      const audioBox = document.getElementById('image-modal-audio-box');
      const errBox = document.getElementById('image-modal-error');
      const spinner = document.getElementById('image-modal-spinner');

      if (errBox) errBox.classList.add('hidden');
      if (spinner) spinner.classList.add('hidden');
      const errMsg = document.getElementById('image-modal-error-msg');
      if (errMsg) errMsg.textContent = '';

      if (img) {
        img.onload = null;
        img.onerror = null;
        img.removeAttribute('src');
        img.classList.add('hidden');
      }

      if (videoEl) {
        if (document.pictureInPictureElement === videoEl) {
          try { document.exitPictureInPicture(); } catch(e) {}
        }
        videoEl.onloadedmetadata = null;
        videoEl.onerror = null;
        videoEl.onenterpictureinpicture = null;
        videoEl.onleavepictureinpicture = null;
        videoEl.pause();
        videoEl.removeAttribute('src');
        try { videoEl.load(); } catch(e) {}
        videoEl.classList.add('hidden');
      }

      if (audioEl) {
        audioEl.onloadedmetadata = null;
        audioEl.onerror = null;
        audioEl.pause();
        audioEl.removeAttribute('src');
        try { audioEl.load(); } catch(e) {}
      }
      if (audioBox) audioBox.classList.add('hidden');
    }

    let currentPreviewFolder = '';
    let currentPreviewFolderMediaList = [];
    let currentPreviewMediaIndex = -1;
    const imagePreloadCache = new Map();
    const IMAGE_PRELOAD_MAX = 32;

    function evictImagePreloadCacheIfNeeded() {
      while (imagePreloadCache.size > IMAGE_PRELOAD_MAX) {
        const oldestKey = imagePreloadCache.keys().next().value;
        imagePreloadCache.delete(oldestKey);
      }
    }

    function preloadSingleGalleryImage(fullPath, tabId) {
      if (!fullPath) return null;
      const url = buildImageUrl(fullPath, tabId);
      const existing = imagePreloadCache.get(url);
      if (existing && (existing.status === 'ready' || existing.status === 'loading')) {
        return existing;
      }

      const entry = { url, img: null, status: 'loading' };
      const preImg = typeof Image === 'function' ? new Image() : {};
      entry.img = preImg;
      preImg.onload = () => { entry.status = 'ready'; };
      preImg.onerror = () => {
        entry.status = 'error';
        imagePreloadCache.delete(url);
      };
      preImg.src = url;
      imagePreloadCache.set(url, entry);
      evictImagePreloadCacheIfNeeded();
      return entry;
    }

    function preloadGalleryImages(mediaList, centerIdx, tabId, radius = 5) {
      if (!Array.isArray(mediaList) || mediaList.length <= 1 || centerIdx < 0) return;
      const len = mediaList.length;
      const seen = new Set([centerIdx]);
      for (let step = 1; step <= radius; step++) {
        for (const delta of [step, -step]) {
          const idx = ((centerIdx + delta) % len + len) % len;
          if (seen.has(idx)) continue;
          seen.add(idx);
          const item = mediaList[idx];
          if (item && item.isImage && item.fullPath) {
            preloadSingleGalleryImage(item.fullPath, tabId);
          }
        }
      }
    }

    function updatePreviewFolderGalleryUI(curIdx) {
      const counterEl = document.getElementById('image-modal-counter');
      const folderBadge = document.getElementById('image-modal-folder-badge');
      const prevBtn = document.getElementById('image-modal-prev-btn');
      const nextBtn = document.getElementById('image-modal-next-btn');
      const folderBase = (currentPreviewFolder.split('/').pop() || currentPreviewFolder || 'folder');

      if (counterEl && currentPreviewFolderMediaList.length > 0) {
        const displayIdx = (curIdx >= 0 ? curIdx : 0) + 1;
        counterEl.textContent = `${displayIdx} / ${currentPreviewFolderMediaList.length}`;
        counterEl.title = `Media ${displayIdx} of ${currentPreviewFolderMediaList.length} in ${folderBase}`;
        counterEl.classList.remove('hidden');
      }
      if (folderBadge && currentPreviewFolder) {
        folderBadge.classList.remove('hidden');
      }
      if (currentPreviewFolderMediaList.length > 1) {
        if (prevBtn) prevBtn.classList.remove('hidden');
        if (nextBtn) nextBtn.classList.remove('hidden');
      } else {
        if (prevBtn) prevBtn.classList.add('hidden');
        if (nextBtn) nextBtn.classList.add('hidden');
      }
    }

    function openCurrentPreviewFolder() {
      if (!currentPreviewFolder) return;
      const folderToOpen = currentPreviewFolder;
      const tabToOpen = currentPreviewTabId;
      closeImagePreviewModal(false, true);
      openFolderInModal(folderToOpen, tabToOpen);
    }

    function navigateImagePreview(delta) {
      if (!currentPreviewFolderMediaList || currentPreviewFolderMediaList.length <= 1) return;
      let newIdx = currentPreviewMediaIndex + delta;
      if (newIdx < 0) newIdx = currentPreviewFolderMediaList.length - 1;
      if (newIdx >= currentPreviewFolderMediaList.length) newIdx = 0;

      const nextItem = currentPreviewFolderMediaList[newIdx];
      if (!nextItem) return;

      currentPreviewMediaIndex = newIdx;
      updatePreviewFolderGalleryUI(newIdx);
      openImagePreviewModal(nextItem.fullPath, currentPreviewTabId, currentPreviewFolder, true);
      preloadGalleryImages(currentPreviewFolderMediaList, newIdx, currentPreviewTabId, 5);
    }

    async function fetchPreviewFolderMedia(folderDir, tabId, currentPath) {
      const counterEl = document.getElementById('image-modal-counter');
      const folderBadge = document.getElementById('image-modal-folder-badge');
      const prevBtn = document.getElementById('image-modal-prev-btn');
      const nextBtn = document.getElementById('image-modal-next-btn');
      const metaFolder = document.getElementById('image-modal-meta-folder');

      currentPreviewFolder = folderDir || '';

      try {
        const { ok, data } = await fetchSuggestData({
          dir: folderDir || undefined,
          tab: tabId || activeTabId || undefined
        });
        if (!ok || !data || !data.success || !Array.isArray(data.items)) return;

        const folderResolved = data.dir || folderDir;
        currentPreviewFolder = folderResolved;
        const folderBase = (folderResolved.split('/').pop() || folderResolved || 'folder');

        const totalFiles = data.items.filter(i => !i.is_dir).length;
        const mediaList = [];
        for (const item of data.items) {
          if (item.is_dir) continue;
          const cat = getFileCategory(item.name);
          if (cat.isImage || cat.isVideo || cat.isAudio) {
            const itemFullPath = folderResolved.replace(/\/+$/, '') + '/' + item.name;
            mediaList.push({
              name: item.name,
              fullPath: itemFullPath,
              isImage: cat.isImage,
              isVideo: cat.isVideo,
              isAudio: cat.isAudio
            });
          }
        }

        currentPreviewFolderMediaList = mediaList;
        const currentName = currentPath.split('/').pop() || currentPath;
        const curIdx = mediaList.findIndex(m => m.fullPath === currentPath || m.name === currentName);
        currentPreviewMediaIndex = curIdx >= 0 ? curIdx : 0;

        if (folderBadge) {
          folderBadge.textContent = `📁 ${folderBase} (${totalFiles} file${totalFiles === 1 ? '' : 's'})`;
          folderBadge.title = `Folder: ${folderResolved} (${totalFiles} files total, ${mediaList.length} media)`;
          folderBadge.classList.remove('hidden');
        }

        if (counterEl && mediaList.length > 0) {
          const displayIdx = (curIdx >= 0 ? curIdx : 0) + 1;
          counterEl.textContent = `${displayIdx} / ${mediaList.length}`;
          counterEl.title = `Media ${displayIdx} of ${mediaList.length} in ${folderBase} (${totalFiles} total files)`;
          counterEl.classList.remove('hidden');
        }

        if (metaFolder) {
          metaFolder.textContent = `Folder: ${folderBase} (${totalFiles} files, ${mediaList.length} media)`;
        }

        if (mediaList.length > 1) {
          if (prevBtn) prevBtn.classList.remove('hidden');
          if (nextBtn) nextBtn.classList.remove('hidden');
        } else {
          if (prevBtn) prevBtn.classList.add('hidden');
          if (nextBtn) nextBtn.classList.add('hidden');
        }
        preloadGalleryImages(mediaList, currentPreviewMediaIndex, tabId, 5);
      } catch (err) {
        console.debug('fetchPreviewFolderMedia error', err);
      }
    }

    function openImagePreviewModal(path, tabId, parentDir = null) {
      const skipFolderFetch = Boolean(arguments[3]);
      if (!path) return;
      if (!skipFolderFetch) {
        path = cleanCandidatePath(path);
      }
      hideFileHoverMenu();
      dismissImageOutputChip();
      if (!isRestoringModalHistory) {
        modalNavStack = [];
      }

      const reqId = ++activePreviewSeq;

      currentPreviewPath = path;
      currentPreviewTabId = tabId || activeTabId;
      mediaModalParentDirPath = (parentDir !== undefined && parentDir !== null) ? parentDir : null;
      updateModalBackButtons();

      const folderDir = parentDir || (path.includes('/') ? path.substring(0, path.lastIndexOf('/')) || '/' : '');
      if (!skipFolderFetch) {
        fetchPreviewFolderMedia(folderDir, currentPreviewTabId, path);
      } else {
        preloadGalleryImages(currentPreviewFolderMediaList, currentPreviewMediaIndex, currentPreviewTabId, 5);
      }

      const modal = document.getElementById('image-preview-modal');
      const img = document.getElementById('image-modal-img');
      const videoEl = document.getElementById('image-modal-video');
      const audioBox = document.getElementById('image-modal-audio-box');
      const audioEl = document.getElementById('image-modal-audio');
      const audioTitle = document.getElementById('image-modal-audio-title');
      const audioMeta = document.getElementById('image-modal-audio-meta');
      const spinner = document.getElementById('image-modal-spinner');
      const errBox = document.getElementById('image-modal-error');
      const titleEl = document.getElementById('image-modal-title');
      const pathEl = document.getElementById('image-modal-path');
      const metaDims = document.getElementById('image-modal-meta-dims');
      const metaSize = document.getElementById('image-modal-meta-size');
      const metaType = document.getElementById('image-modal-meta-type');
      const iconEl = document.getElementById('image-modal-icon');
      const zoomGroup = document.getElementById('image-modal-zoom-group');
      const pipBtn = document.getElementById('image-modal-pip-btn');
      const shortcutsHint = document.getElementById('image-modal-shortcuts-hint');

      // Fully reset prior media elements and detach previous listeners
      resetMediaModalState();

      const fileName = path.split('/').pop() || path;
      const ext = (fileName.split('.').pop() || 'media').toLowerCase();
      const isVideo = VIDEO_EXTENSIONS.has(ext);
      const isAudio = AUDIO_EXTENSIONS.has(ext);

      if (iconEl) iconEl.textContent = isAudio ? '🎵' : (isVideo ? '🎬' : '🖼️');
      if (titleEl) titleEl.textContent = fileName;
      if (pathEl) pathEl.textContent = path;
      if (metaType) metaType.textContent = `Type: ${ext.toUpperCase()}`;
      if (metaDims) metaDims.textContent = 'Dimensions: loading...';
      if (metaSize) metaSize.textContent = 'Size: ...';

      if (zoomGroup) {
        if (isVideo || isAudio) zoomGroup.classList.add('hidden');
        else zoomGroup.classList.remove('hidden');
      }

      if (pipBtn) {
        pipBtn.classList.remove('hidden');
      }

      if (shortcutsHint) {
        if (isVideo || isAudio) {
          shortcutsHint.innerHTML = 'Space to play/pause, ←/→ to seek 5s, <kbd class="px-1 py-0.5 bg-slate-800 rounded text-slate-400">Esc</kbd> to exit';
        } else {
          shortcutsHint.innerHTML = 'Use mouse wheel to zoom, drag to pan, <kbd class="px-1 py-0.5 bg-slate-800 rounded text-slate-400">Esc</kbd> to exit';
        }
      }

      imageZoom = 1.0;
      imagePanX = 0;
      imagePanY = 0;
      updateImageTransform();

      if (errBox) errBox.classList.add('hidden');
      if (spinner) spinner.classList.remove('hidden');
      if (modal) modal.classList.remove('hidden');

      const previewUrl = buildImageUrl(path, currentPreviewTabId);
      const cachedPreview = (!isAudio && !isVideo) ? imagePreloadCache.get(previewUrl) : null;

      if (!(cachedPreview && cachedPreview.size)) {
        fetch(previewUrl, { method: 'HEAD' }).then(r => {
          if (reqId !== activePreviewSeq) return;
          if (r.ok) {
            const len = r.headers.get('content-length');
            if (len && metaSize) {
              metaSize.textContent = `Size: ${formatBytes(parseInt(len, 10))}`;
            }
          }
        }).catch(() => {});
      }

      if (isAudio) {
        if (audioBox && audioEl) {
          audioBox.classList.remove('hidden');
          if (audioTitle) audioTitle.textContent = fileName;
          if (audioMeta) audioMeta.textContent = `Audio Track (${ext.toUpperCase()})`;
          audioEl.onloadedmetadata = () => {
            if (reqId !== activePreviewSeq) return;
            if (spinner) spinner.classList.add('hidden');
            if (metaDims) metaDims.textContent = `Duration: ${formatDuration(audioEl.duration)}`;
          };
          audioEl.onerror = () => {
            if (reqId !== activePreviewSeq) return;
            if (spinner) spinner.classList.add('hidden');
            if (errBox) {
              const errMsg = document.getElementById('image-modal-error-msg');
              if (errMsg) errMsg.textContent = `Could not load audio: "${path}" (format unsupported or access denied)`;
              errBox.classList.remove('hidden');
            }
          };
          audioEl.src = previewUrl;
          try { audioEl.play().catch(() => {}); } catch(e) {}
        }
      } else if (isVideo) {
        if (videoEl) {
          videoEl.classList.remove('hidden');
          videoEl.onloadedmetadata = () => {
            if (reqId !== activePreviewSeq) return;
            if (spinner) spinner.classList.add('hidden');
            let dims = `${videoEl.videoWidth} × ${videoEl.videoHeight}px`;
            if (videoEl.duration) {
              dims += ` • ${formatDuration(videoEl.duration)}`;
            }
            if (metaDims) metaDims.textContent = `Dimensions: ${dims}`;
          };
          videoEl.onerror = () => {
            if (reqId !== activePreviewSeq) return;
            if (spinner) spinner.classList.add('hidden');
            if (errBox) {
              const errMsg = document.getElementById('image-modal-error-msg');
              if (errMsg) errMsg.textContent = `Could not load video: "${path}" (format unsupported or access denied)`;
              errBox.classList.remove('hidden');
            }
          };
          videoEl.onenterpictureinpicture = () => {
            const pipBtn = document.getElementById('image-modal-pip-btn');
            if (pipBtn) {
              pipBtn.innerHTML = '<span>↩</span> <span class="hidden sm:inline">In PiP</span>';
              pipBtn.title = 'Exit Picture in Picture';
            }
            closeImagePreviewModal(false);
            showToast('Video playing in Picture-in-Picture');
          };
          videoEl.onleavepictureinpicture = () => {
            const pipBtn = document.getElementById('image-modal-pip-btn');
            if (pipBtn) {
              pipBtn.innerHTML = '<span>⧉</span> <span class="hidden sm:inline">PiP</span>';
              pipBtn.title = 'Picture in Picture';
            }
            const modal = document.getElementById('image-preview-modal');
            if (!modal || modal.classList.contains('hidden')) {
              resetMediaModalState();
            }
          };

          if (document.pictureInPictureElement === videoEl) {
            if (pipBtn) {
              pipBtn.innerHTML = '<span>↩</span> <span class="hidden sm:inline">In PiP</span>';
              pipBtn.title = 'Exit Picture in Picture';
            }
          } else {
            if (pipBtn) {
              pipBtn.innerHTML = '<span>⧉</span> <span class="hidden sm:inline">PiP</span>';
              pipBtn.title = 'Picture in Picture';
            }
          }

          videoEl.src = previewUrl;
          try { videoEl.play().catch(() => {}); } catch(e) {}
        }
      } else {
        if (img) {
          img.classList.remove('hidden');
          let retriedOnError = false;
          img.onload = () => {
            if (reqId !== activePreviewSeq) return;
            if (spinner) spinner.classList.add('hidden');
            if (metaDims) {
              metaDims.textContent = `Dimensions: ${img.naturalWidth} × ${img.naturalHeight}px`;
            }
            const vp = document.getElementById('image-modal-viewport');
            if (vp && (img.naturalWidth > vp.clientWidth * 0.9 || img.naturalHeight > vp.clientHeight * 0.9)) {
              fitImagePreviewToScreen();
            }
          };

          img.onerror = () => {
            if (reqId !== activePreviewSeq) return;
            if (!retriedOnError) {
              retriedOnError = true;
              imagePreloadCache.delete(previewUrl);
              setTimeout(() => {
                if (reqId !== activePreviewSeq) return;
                img.src = previewUrl + `&_r=${Date.now()}`;
              }, 150);
              return;
            }
            if (spinner) spinner.classList.add('hidden');
            if (errBox) {
              const errMsg = document.getElementById('image-modal-error-msg');
              if (errMsg) errMsg.textContent = `Could not load image: "${path}" (file not found or access denied)`;
              errBox.classList.remove('hidden');
            }
          };

          img.src = previewUrl;
        }
      }
    }

    async function toggleModalPictureInPicture() {
      const video = document.getElementById('image-modal-video');
      if (!video) return;
      try {
        if (document.pictureInPictureElement) {
          await document.exitPictureInPicture();
        } else if (document.pictureInPictureEnabled) {
          await video.requestPictureInPicture();
        }
      } catch (err) {
        console.debug('Picture-in-Picture error', err);
        showToast('Picture-in-Picture not supported or blocked');
      }
    }

    function closeImagePreviewModal(exitPip = false) {
      const forceCloseAll = Boolean(arguments[1]);
      ++activePreviewSeq;
      const modal = document.getElementById('image-preview-modal');
      const videoEl = document.getElementById('image-modal-video');

      if (modal) {
        exitModalPiP('image-preview-modal');
        modal.classList.add('hidden');
      }

      if (videoEl && exitPip && document.pictureInPictureElement === videoEl) {
        try { document.exitPictureInPicture(); } catch(e) {}
      }

      if (!videoEl || document.pictureInPictureElement !== videoEl) {
        resetMediaModalState();
      } else {
        const img = document.getElementById('image-modal-img');
        const audioEl = document.getElementById('image-modal-audio');
        const audioBox = document.getElementById('image-modal-audio-box');
        if (img) { img.onload = null; img.onerror = null; img.removeAttribute('src'); }
        if (audioEl) { audioEl.onloadedmetadata = null; audioEl.onerror = null; audioEl.pause(); audioEl.removeAttribute('src'); }
        if (audioBox) audioBox.classList.add('hidden');
      }

      currentPreviewFolder = '';
      currentPreviewFolderMediaList = [];
      currentPreviewMediaIndex = -1;
      const counterEl = document.getElementById('image-modal-counter');
      if (counterEl) counterEl.classList.add('hidden');
      const folderBadge = document.getElementById('image-modal-folder-badge');
      if (folderBadge) folderBadge.classList.add('hidden');
      const prevBtn = document.getElementById('image-modal-prev-btn');
      if (prevBtn) prevBtn.classList.add('hidden');
      const nextBtn = document.getElementById('image-modal-next-btn');
      if (nextBtn) nextBtn.classList.add('hidden');
      const metaFolder = document.getElementById('image-modal-meta-folder');
      if (metaFolder) metaFolder.textContent = '';

      const returnDir = (!forceCloseAll) ? mediaModalParentDirPath : null;
      const returnTab = currentPreviewTabId;
      mediaModalParentDirPath = null;
      currentPreviewPath = '';

      if (!forceCloseAll && !returnDir && modalNavStack.length > 0) {
        navigateModalBack();
        return;
      }

      if (!isRestoringModalHistory) {
        modalNavStack = [];
      }
      updateModalBackButtons();

      if (returnDir) {
        openFolderInModal(returnDir, returnTab);
      }
    }

    window.addEventListener('message', (e) => {
      const previewFrame = document.getElementById('file-modal-preview-frame');
      if (!previewFrame || e.source !== previewFrame.contentWindow) return;
      if (e.data && e.data.type === 'fire-preview-open-ref' && e.data.path) {
        const lineNum = e.data.line ? parseInt(e.data.line, 10) : null;
        openReferencedTargetFromModal(e.data.path, currentModalFileTabId, lineNum);
      }
    });

    function updateImageTransform() {
      const img = document.getElementById('image-modal-img');
      const zoomEl = document.getElementById('image-modal-zoom');
      if (img) {
        img.style.transform = `translate(${imagePanX}px, ${imagePanY}px) scale(${imageZoom})`;
      }
      if (zoomEl) {
        zoomEl.textContent = `${Math.round(imageZoom * 100)}%`;
      }
    }

    function zoomImagePreview(delta) {
      imageZoom = Math.min(8.0, Math.max(0.1, imageZoom + delta));
      updateImageTransform();
    }

    function resetImagePreviewZoom() {
      imageZoom = 1.0;
      imagePanX = 0;
      imagePanY = 0;
      updateImageTransform();
    }

    function fitImagePreviewToScreen() {
      const vp = document.getElementById('image-modal-viewport');
      const img = document.getElementById('image-modal-img');
      if (!vp || !img || !img.naturalWidth || !img.naturalHeight) return;
      const pad = 48;
      const scaleX = (vp.clientWidth - pad) / img.naturalWidth;
      const scaleY = (vp.clientHeight - pad) / img.naturalHeight;
      imageZoom = Math.min(1.0, Math.min(scaleX, scaleY));
      imagePanX = 0;
      imagePanY = 0;
      updateImageTransform();
    }

    function copyModalImagePath() {
      if (!currentPreviewPath) return;
      navigator.clipboard.writeText(currentPreviewPath).then(() => {
        showToast('Path copied to clipboard!');
      }).catch(() => {
        showToast(currentPreviewPath);
      });
    }

    function downloadModalImage() {
      if (!currentPreviewPath) return;
      const dlUrl = buildImageUrl(currentPreviewPath, currentPreviewTabId, true);
      const a = document.createElement('a');
      a.href = dlUrl;
      document.body.appendChild(a);
      a.click();
      document.body.removeChild(a);
      showToast('Download started');
    }

    function openModalImageInNewTab() {
      if (!currentPreviewPath) return;
      const previewUrl = buildImageUrl(currentPreviewPath, currentPreviewTabId, false);
      window.open(previewUrl, '_blank');
    }

    function showImageOutputChip(path, tabId) {
      const chip = document.getElementById('image-output-chip');
      const img = document.getElementById('image-chip-img');
      const nameEl = document.getElementById('image-chip-name');
      const dimsEl = document.getElementById('image-chip-dims');
      const viewBtn = document.getElementById('image-chip-view-btn');
      const thumbBox = document.getElementById('image-chip-thumb-container');
      if (!chip || !img) return;

      clearTimeout(imageChipTimer);

      const fileName = path.split('/').pop() || path;
      const ext = (fileName.split('.').pop() || '').toLowerCase();
      const isVideo = VIDEO_EXTENSIONS.has(ext);
      const isAudio = AUDIO_EXTENSIONS.has(ext);

      if (nameEl) nameEl.textContent = fileName;

      const titleLabel = chip.querySelector('.tracking-wider');
      if (titleLabel) {
        titleLabel.innerHTML = isAudio ? '<span>🎵</span> Audio Detected' : (isVideo ? '<span>🎬</span> Video Detected' : '<span>🖼️</span> Image Generated');
      }

      if (dimsEl) dimsEl.textContent = isAudio ? 'Audio output detected' : (isVideo ? 'Video output detected' : 'Image output detected');

      const previewUrl = buildImageUrl(path, tabId);
      if (isVideo || isAudio) {
        img.classList.add('hidden');
        let iconSpan = thumbBox.querySelector('.chip-video-icon');
        if (!iconSpan) {
          iconSpan = document.createElement('span');
          iconSpan.className = 'chip-video-icon text-2xl';
          thumbBox.appendChild(iconSpan);
        }
        iconSpan.textContent = isAudio ? '🎵' : '🎬';
        iconSpan.classList.remove('hidden');
      } else {
        const iconSpan = thumbBox.querySelector('.chip-video-icon');
        if (iconSpan) iconSpan.classList.add('hidden');
        img.classList.remove('hidden');
        img.onload = () => {
          if (dimsEl) dimsEl.textContent = `${img.naturalWidth} × ${img.naturalHeight}px`;
        };
        img.onerror = () => {
          chip.classList.add('hidden');
        };
        img.src = previewUrl;
      }

      const openAction = () => openImagePreviewModal(path, tabId);
      if (viewBtn) viewBtn.onclick = openAction;
      if (thumbBox) thumbBox.onclick = openAction;

      chip.classList.remove('hidden');
      imageChipTimer = setTimeout(() => {
        dismissImageOutputChip();
      }, 8000);
    }

    function dismissImageOutputChip() {
      clearTimeout(imageChipTimer);
      const chip = document.getElementById('image-output-chip');
      if (chip) chip.classList.add('hidden');
    }

    function detectImageOutputInChunk(tab, data) {
      if (!data) return;
      let text = '';
      if (typeof data === 'string') {
        text = data;
      } else if (data instanceof ArrayBuffer || ArrayBuffer.isView(data)) {
        try {
          text = new TextDecoder().decode(data);
        } catch(e) { return; }
      }
      if (!text || text.length < 5) return;
      const clean = text.replace(/\x1b\[[0-9;]*[a-zA-Z]/g, '');
      const regex = /(?:^|[\s"'`(\[<])((?:file:\/\/(?:localhost)?\/|[~.A-Za-z0-9_-]*\/)?(?:[A-Za-z0-9_.~%+-]+\/)*[A-Za-z0-9_.~%+-]+\.(?:png|jpe?g|gif|webp|svg|bmp|ico|mp4|webm|mp3|wav|ogg|flac|m4a|aac))(?=[\s"'`()\[\]<>{},;:!?.#]|$)/gi;
      let match;
      while ((match = regex.exec(clean)) !== null) {
        let imgPath = match[1];
        if (imgPath.toLowerCase().startsWith('file://')) {
          imgPath = cleanCandidatePath(imgPath);
        }
        if (recentDetectedImages.has(imgPath)) continue;
        recentDetectedImages.add(imgPath);
        if (recentDetectedImages.size > 100) {
          const first = recentDetectedImages.values().next().value;
          recentDetectedImages.delete(first);
        }
        showImageOutputChip(imgPath, tab ? tab.id : activeTabId);
        break;
      }
    }

    function setupImageViewerInteractions() {
      const vp = document.getElementById('image-modal-viewport');
      if (!vp) return;

      vp.addEventListener('mousedown', (e) => {
        if (e.target.closest('button') || e.target.closest('video') || e.target.closest('audio') || e.target.closest('#image-modal-audio-box')) return;
        const videoEl = document.getElementById('image-modal-video');
        const audioBox = document.getElementById('image-modal-audio-box');
        if ((videoEl && !videoEl.classList.contains('hidden')) || (audioBox && !audioBox.classList.contains('hidden'))) return;
        isPanningImage = true;
        panStartX = e.clientX - imagePanX;
        panStartY = e.clientY - imagePanY;
        vp.classList.add('cursor-grabbing');
        vp.classList.remove('cursor-grab');
      });

      window.addEventListener('mousemove', (e) => {
        if (!isPanningImage) return;
        imagePanX = e.clientX - panStartX;
        imagePanY = e.clientY - panStartY;
        updateImageTransform();
      });

      window.addEventListener('mouseup', () => {
        if (isPanningImage) {
          isPanningImage = false;
          if (vp) {
            vp.classList.remove('cursor-grabbing');
            vp.classList.add('cursor-grab');
          }
        }
      });

      vp.addEventListener('wheel', (e) => {
        const videoEl = document.getElementById('image-modal-video');
        const audioBox = document.getElementById('image-modal-audio-box');
        if ((videoEl && !videoEl.classList.contains('hidden')) || (audioBox && !audioBox.classList.contains('hidden'))) return;
        e.preventDefault();
        const factor = e.deltaY < 0 ? 1.15 : 0.85;
        imageZoom = Math.min(8.0, Math.max(0.1, imageZoom * factor));
        updateImageTransform();
      }, { passive: false });

      window.addEventListener('keydown', (e) => {
        const modal = document.getElementById('image-preview-modal');
        if (modal && !modal.classList.contains('hidden')) {
          const videoEl = document.getElementById('image-modal-video');
          const audioEl = document.getElementById('image-modal-audio');
          const audioBox = document.getElementById('image-modal-audio-box');
          const isVideoActive = videoEl && !videoEl.classList.contains('hidden');
          const isAudioActive = audioBox && !audioBox.classList.contains('hidden') && audioEl;
          const activeMedia = isVideoActive ? videoEl : (isAudioActive ? audioEl : null);

          if (e.key === 'Escape') {
            e.preventDefault();
            closeImagePreviewModal();
            return;
          }

          if (activeMedia) {
            if (e.shiftKey && (e.key === 'ArrowLeft' || e.key === 'ArrowUp')) {
              e.preventDefault();
              navigateImagePreview(-1);
              return;
            } else if (e.shiftKey && (e.key === 'ArrowRight' || e.key === 'ArrowDown')) {
              e.preventDefault();
              navigateImagePreview(1);
              return;
            } else if (e.key === ' ' || e.code === 'Space') {
              e.preventDefault();
              if (activeMedia.paused) activeMedia.play();
              else activeMedia.pause();
              return;
            } else if (e.key === 'ArrowLeft') {
              e.preventDefault();
              activeMedia.currentTime = Math.max(0, activeMedia.currentTime - 5);
              return;
            } else if (e.key === 'ArrowRight') {
              e.preventDefault();
              activeMedia.currentTime = Math.min(activeMedia.duration || 0, activeMedia.currentTime + 5);
              return;
            } else if (e.key === 'm' || e.key === 'M') {
              e.preventDefault();
              activeMedia.muted = !activeMedia.muted;
              return;
            }
          } else {
            if (e.key === 'ArrowLeft' || e.key === 'ArrowUp') {
              e.preventDefault();
              navigateImagePreview(-1);
              return;
            } else if (e.key === 'ArrowRight' || e.key === 'ArrowDown') {
              e.preventDefault();
              navigateImagePreview(1);
              return;
            } else if (e.key === '+' || e.key === '=') {
              e.preventDefault();
              zoomImagePreview(0.25);
              return;
            } else if (e.key === '-' || e.key === '_') {
              e.preventDefault();
              zoomImagePreview(-0.25);
              return;
            } else if (e.key === '0') {
              e.preventDefault();
              resetImagePreviewZoom();
              return;
            }
          }
        }

        const fileModal = document.getElementById('file-content-modal');
        if (fileModal && !fileModal.classList.contains('hidden')) {
          if (e.altKey && (e.key === '`' || e.code === 'Backquote')) {
            e.preventDefault();
            toggleFloatingTerminal();
            return;
          }
          const activeEl = document.activeElement;
          const inFloatingTerm = !!(activeEl && activeEl.closest && activeEl.closest('#floating-terminal-panel'));
          if (inFloatingTerm) {
            return;
          }
          if ((e.ctrlKey || e.metaKey) && (e.key === 's' || e.key === 'S')) {
            e.preventDefault();
            if (isModalEditing) {
              saveModalFile();
            }
            return;
          }
          if ((e.ctrlKey || e.metaKey) && !e.shiftKey && (e.key === 'f' || e.key === 'F')) {
            e.preventDefault();
            if (!currentModalIsDir) {
              openFileFindBar();
            } else {
              const sInput = document.getElementById('file-modal-dir-search');
              if (sInput) { sInput.focus(); sInput.select(); }
            }
            return;
          }
          if (e.key === 'Escape') {
            e.preventDefault();
            const promptDlg = document.getElementById('file-modal-prompt-dialog');
            if (promptDlg && !promptDlg.classList.contains('hidden')) {
              closeFileModalPrompt();
              return;
            }
            const findBar = document.getElementById('file-modal-find-bar');
            if (findBar && !findBar.classList.contains('hidden')) {
              closeFileFindBar();
              return;
            }
            closeDirNewMenu();
            closeDirBookmarksMenu();
            if (isModalEditing && isEditorSuggestOpen()) {
              closeEditorSuggest();
            } else if (isModalEditing) {
              cancelFileModalEditor();
            } else if (currentModalIsDir && dirSearchQuery) {
              clearDirSearch();
            } else {
              closeFileContentModal();
            }
            return;
          }
          if (currentModalIsDir && (e.key === '/' || e.code === 'Slash')) {
            const activeTag = document.activeElement ? document.activeElement.tagName.toLowerCase() : '';
            if (activeTag !== 'input' && activeTag !== 'textarea') {
              e.preventDefault();
              const sInput = document.getElementById('file-modal-dir-search');
              if (sInput) {
                sInput.focus();
                sInput.select();
              }
              return;
            }
          }
        }
      });
    }

    function renderServerOutput(raw) {
      const cur = getActiveTab();
      if (cur) {
        renderTabOutput(cur, raw);
      } else if (term) {
        term.write(raw);
      }
    }

    let toastTimer = null;
    function showToast(msg) {
      const toast = document.getElementById('term-toast');
      const msgEl = document.getElementById('term-toast-msg');
      if (!toast || !msgEl) return;
      msgEl.textContent = msg;
      toast.classList.remove('opacity-0', 'translate-y-2');
      toast.classList.add('opacity-100', 'translate-y-0');
      if (toastTimer) clearTimeout(toastTimer);
      toastTimer = setTimeout(() => {
        toast.classList.remove('opacity-100', 'translate-y-0');
        toast.classList.add('opacity-0', 'translate-y-2');
      }, 1800);
    }

    function showContextMenu(x, y) {
      const menu = document.getElementById('term-context-menu');
      if (!menu) return;
      menu.style.left = `${Math.min(x, window.innerWidth - 180)}px`;
      menu.style.top = `${Math.min(y, window.innerHeight - 150)}px`;
      menu.classList.remove('hidden');
    }

    function hideContextMenu() {
      const menu = document.getElementById('term-context-menu');
      if (menu) menu.classList.add('hidden');
    }

    function selectAllTerm() {
      if (term) {
        term.selectAll();
        showToast('All terminal text selected');
      }
    }

    function copySelectionToClipboard(showFeedback = false) {
      if (!term || !term.hasSelection()) {
        if (showFeedback) showToast('No text selected');
        return;
      }
      const text = term.getSelection();
      if (!text) return;
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(text).then(() => {
          if (showFeedback) showToast('Copied to clipboard');
        }).catch(() => {
          fallbackCopyText(text);
          if (showFeedback) showToast('Copied to clipboard');
        });
      } else {
        fallbackCopyText(text);
        if (showFeedback) showToast('Copied to clipboard');
      }
    }

    function fallbackCopyText(text) {
      const el = document.createElement('textarea');
      el.value = text;
      el.setAttribute('readonly', '');
      el.style.position = 'fixed';
      el.style.top = '-9999px';
      el.style.left = '-9999px';
      document.body.appendChild(el);
      el.focus();
      el.select();
      try {
        document.execCommand('copy');
      } catch (e) {}
      document.body.removeChild(el);
      if (term) term.focus();
    }

    function clearTerm() {
      if (term) {
        term.clear();
        term.focus();
        showToast('Terminal cleared');
      }
    }

    let currentTermSearchQuery = '';

    function openTerminalSearch() {
      const bar = document.getElementById('term-search-bar');
      const input = document.getElementById('term-search-input');
      if (!bar || !input) return;
      bar.classList.remove('hidden');
      input.focus();
      input.select();
      if (input.value) {
        onTermSearchInput();
      }
    }

    function closeTerminalSearch() {
      const bar = document.getElementById('term-search-bar');
      if (bar) bar.classList.add('hidden');
      const curTab = getActiveTab();
      const t = curTab ? curTab.term : term;
      if (t) {
        if (t._searchAddon && typeof t._searchAddon.clearDecorations === 'function') {
          t._searchAddon.clearDecorations();
        }
        t.focus();
      }
    }

    function toggleTerminalSearch() {
      const bar = document.getElementById('term-search-bar');
      if (bar && !bar.classList.contains('hidden')) {
        closeTerminalSearch();
      } else {
        openTerminalSearch();
      }
    }

    function onTermSearchInput() {
      const input = document.getElementById('term-search-input');
      if (!input) return;
      currentTermSearchQuery = input.value;
      termSearchNext(true);
    }

    function onTermSearchKeydown(e) {
      if (e.key === 'Enter') {
        e.preventDefault();
        termSearchNext(!e.shiftKey);
      } else if (e.key === 'Escape') {
        e.preventDefault();
        closeTerminalSearch();
      }
    }

    function termSearchNext(forward = true) {
      if (!currentTermSearchQuery) return;
      const curTab = getActiveTab();
      const t = curTab ? curTab.term : term;
      if (!t || !t._searchAddon) return;
      const sa = t._searchAddon;
      const opts = { regex: false, wholeWord: false, caseSensitive: false, incremental: false, decorations: { matchOverviewRuler: '#f97316', activeMatchColorOverviewRuler: '#f97316' } };
      if (forward) {
        sa.findNext(currentTermSearchQuery, opts);
      } else {
        sa.findPrevious(currentTermSearchQuery, opts);
      }
    }

    async function pasteFromClipboard(promptFallback = true, showFeedback = false) {
      try {
        if (navigator.clipboard && navigator.clipboard.readText) {
          const text = await navigator.clipboard.readText();
          if (text) {
            insertPastedText(text);
            if (showFeedback) showToast('Pasted');
          }
          if (term) term.focus();
          return;
        }
      } catch (err) {
        console.warn('Clipboard readText failed or permission denied:', err);
      }

      if (promptFallback) {
        try {
          const manualText = prompt('Paste text here (press Ctrl+V and click OK):');
          if (manualText) {
            insertPastedText(manualText);
            if (showFeedback) showToast('Pasted');
          }
        } catch (e) {}
      }
      if (term) term.focus();
    }

    function insertPastedText(text) {
      if (!text) return;
      const active = document.activeElement;
      if (active && active.closest && active.closest('#floating-terminal-panel')) {
        if (floatingTermSocket && floatingTermSocket.readyState === WebSocket.OPEN) {
          floatingTermSocket.send(JSON.stringify({ type: 'input', data: text }));
        } else if (floatingTerm && typeof floatingTerm.paste === 'function') {
          floatingTerm.paste(text);
        }
        return;
      }
      const cur = getActiveTab();
      if (cur) {
        if (cur.socket && cur.socket.readyState === WebSocket.OPEN) {
          cur.socket.send(JSON.stringify({ type: 'input', data: text }));
        } else if (cur.term && typeof cur.term.paste === 'function') {
          cur.term.paste(text);
        }
      } else if (socket && socket.readyState === WebSocket.OPEN) {
        socket.send(JSON.stringify({ type: 'input', data: text }));
      }
    }

    const IS_DETACHED_WINDOW = (() => {
      try { return !!(new URLSearchParams(window.location.search).get('detachTab')); } catch (e) { return false; }
    })();

    function saveTabsState() {
      if (window.IS_READONLY || IS_DETACHED_WINDOW) return;
      try {
        const tabList = Object.keys(tabs).map(id => ({
          id: id,
          title: tabs[id].title || 'bash'
        }));
        localStorage.setItem('fire_ssh_open_tabs', JSON.stringify(tabList));
        if (activeTabId) {
          localStorage.setItem('fire_ssh_active_tab', activeTabId);
        }
      } catch (e) {}
    }

    async function initTerminal(knownServerTabs) {
      if (Object.keys(tabs).length > 0) {
        initGlobalShortcuts();
        return;
      }

      let tabsToRestore = [];
      let savedActiveTab = null;

      // 1. Server-reported tabs (passed from checkAuth/handleLogin or fetched via /api/tabs)
      let serverTabs = [];
      if (Array.isArray(knownServerTabs) && knownServerTabs.length > 0) {
        serverTabs = knownServerTabs.map(t => ({ id: t.id, title: t.title || 'bash' }));
      } else if (!window.IS_READONLY) {
        try {
          const res = await fetch('/api/tabs');
          if (res.ok) {
            const data = await res.json();
            if (data && Array.isArray(data.tabs) && data.tabs.length > 0) {
              serverTabs = data.tabs.map(t => ({ id: t.id, title: t.title || 'bash' }));
            }
          }
        } catch (e) {}
      }

      // 2. Read client localStorage state
      let storedList = [];
      if (!window.IS_READONLY) {
        try {
          savedActiveTab = localStorage.getItem('fire_ssh_active_tab');
          const stored = localStorage.getItem('fire_ssh_open_tabs');
          if (stored) {
            const parsed = JSON.parse(stored);
            if (Array.isArray(parsed) && parsed.length > 0) {
              storedList = parsed;
            }
          }
        } catch (e) {}
      }

      // 3. Resolve tabs to restore:
      let detachTabParam = null;
      try {
        detachTabParam = new URLSearchParams(window.location.search).get('detachTab');
      } catch (e) {}

      if (detachTabParam) {
        const matched = serverTabs.find(t => t.id === detachTabParam);
        tabsToRestore = [{
          id: detachTabParam,
          title: (matched && matched.title) ? matched.title : 'bash'
        }];
      } else if (serverTabs.length > 0) {
        // Active server session: Server is the single source of truth for alive sessions.
        // We preserve user-reordered tab sequence and custom renamed titles from storedList,
        // but strictly drop any closed or dead tabs not currently reported by the server.
        const serverTabMap = new Map();
        serverTabs.forEach(t => serverTabMap.set(t.id, t));

        if (storedList.length > 0) {
          storedList.forEach(t => {
            if (t && t.id && serverTabMap.has(t.id)) {
              const sTab = serverTabMap.get(t.id);
              tabsToRestore.push({
                id: t.id,
                title: t.title || sTab.title || 'bash'
              });
              serverTabMap.delete(t.id);
            }
          });
        }
        // Append any live server tabs that were not in storedList
        serverTabMap.forEach(sTab => {
          tabsToRestore.push(sTab);
        });
      } else if (!window.IS_READONLY && storedList.length > 0) {
        // Fallback for daemon restart / cold start: restore previously saved tab layout
        tabsToRestore = storedList;
      }

      // 4. Fallback: single tab if nothing to restore
      if (tabsToRestore.length === 0) {
        createNewTab('bash');
      } else {
        // Determine target active tab
        let targetActiveId = savedActiveTab;
        if (!targetActiveId || !tabsToRestore.some(t => t.id === targetActiveId)) {
          targetActiveId = tabsToRestore[0].id;
        }

        tabsToRestore.forEach(tabInfo => {
          if (!tabs[tabInfo.id]) {
            const isTarget = tabInfo.id === targetActiveId;
            createNewTab(tabInfo.title || 'bash', tabInfo.id, isTarget);
          }
        });

        if (targetActiveId && tabs[targetActiveId]) {
          switchTab(targetActiveId);
        }
      }

      initGlobalShortcuts();
      saveTabsState();
      if (!window.tabSyncTimer && !window.IS_READONLY) {
        window.tabSyncTimer = setInterval(() => {
          if (typeof document !== 'undefined' && document.visibilityState === 'hidden') return;
          syncServerTabs();
        }, 60000);
      }
    }

    let isSyncingTabs = false;
    async function syncServerTabs() {
      if (window.IS_READONLY || isSyncingTabs) return;
      isSyncingTabs = true;
      try {
        const res = await fetch('/api/tabs');
        if (!res.ok) return;
        const data = await res.json();
        if (!data || !Array.isArray(data.tabs)) return;

        const serverTabs = data.tabs;
        const serverTabIds = new Set(serverTabs.map(t => t.id));
        const localTabIds = Object.keys(tabs);

        // 1. Add any tabs that exist on the server but not locally
        serverTabs.forEach(sTab => {
          if (!tabs[sTab.id]) {
            createNewTab(sTab.title || 'bash', sTab.id, false);
          } else if (sTab.title) {
            applyServerTabTitle(tabs[sTab.id], sTab.title);
          }
        });

        // 2. Remove any local tabs that no longer exist on the server
        const now = Date.now();
        localTabIds.forEach(localId => {
          if (!serverTabIds.has(localId)) {
            const localTab = tabs[localId];
            if (localTab && localTab.createdAt && (now - localTab.createdAt < 4000)) {
              return;
            }
            closeTab(localId, true);
          }
        });

        if (Object.keys(tabs).length === 0) {
          createNewTab('bash', 'tab-1', true);
        } else {
          renderTabsList();
          saveTabsState();
        }
      } catch (e) {
      } finally {
        isSyncingTabs = false;
      }
    }

    function createNewTab(initialTitle, explicitTabId, shouldSwitch = true) {
      let tabId;
      if (explicitTabId) {
        tabId = explicitTabId;
        const match = tabId.match(/^tab-(\d+)$/);
        if (match) {
          const num = parseInt(match[1], 10);
          if (num > tabSequence) tabSequence = num;
        }
      } else {
        tabSequence++;
        tabId = 'tab-' + tabSequence;
      }

      if (tabs[tabId]) {
        if (shouldSwitch) switchTab(tabId);
        return tabs[tabId];
      }
      const tabIndex = Object.keys(tabs).length + 1;
      const title = initialTitle || (window.SESSION_TITLE && tabIndex === 1 ? window.SESSION_TITLE : 'bash');

      const container = document.getElementById('terminal-container');
      if (!container) return;

      const mountEl = document.createElement('div');
      mountEl.id = `term-mount-${tabId}`;
      mountEl.className = 'w-full h-full' + (shouldSwitch ? '' : ' hidden');
      container.appendChild(mountEl);

      const isReadOnly = !!window.IS_READONLY;
      const t = new Terminal({
        cursorBlink: !isReadOnly,
        disableStdin: isReadOnly,
        cursorStyle: isReadOnly ? 'underline' : 'bar',
        fontSize: currentFontSize,
        fontFamily: 'ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, "Liberation Mono", "Courier New", monospace',
        scrollback: 10000,
        fastScrollModifier: 'alt',
        smoothScrollDuration: 0,
        theme: {
          background: '#020617',
          foreground: '#f8fafc',
          cursor: '#f97316',
          selectionBackground: '#334155',
          black: '#020617',
          red: '#ef4444',
          green: '#22c55e',
          yellow: '#eab308',
          blue: '#3b82f6',
          magenta: '#d946ef',
          cyan: '#06b6d4',
          white: '#f8fafc',
          brightBlack: '#64748b',
          brightRed: '#f87171',
          brightGreen: '#4ade80',
          brightYellow: '#fde047',
          brightBlue: '#60a5fa',
          brightMagenta: '#e879f9',
          brightCyan: '#22d3ee',
          brightWhite: '#ffffff'
        }
      });

      const fa = new FitAddon.FitAddon();
      t.loadAddon(fa);
      if (typeof WebLinksAddon !== 'undefined') {
        t.loadAddon(new WebLinksAddon.WebLinksAddon());
      }
      if (typeof SearchAddon !== 'undefined' && SearchAddon.SearchAddon) {
        try {
          const sa = new SearchAddon.SearchAddon();
          t.loadAddon(sa);
          t._searchAddon = sa;
        } catch(e) {}
      }
      t.open(mountEl);
      if (typeof registerFileLinkProvider === 'function') {
        registerFileLinkProvider(t, tabId);
      }

      // Hardware accelerated GPU rendering (with automatic canvas fallback)
      if (typeof WebglAddon !== 'undefined' && WebglAddon.WebglAddon) {
        try {
          const webgl = new WebglAddon.WebglAddon();
          webgl.onContextLoss(() => {
            try { webgl.dispose(); } catch(e) {}
          });
          t.loadAddon(webgl);
        } catch(e) {
          // Fallback seamlessly to standard canvas renderer if WebGL unavailable
        }
      }

      mountEl.addEventListener('mousedown', () => {
        if (splitMode !== 'none' && activeTabId !== tabId) {
          activeTabId = tabId;
          applySplitLayout();
          renderTabsList();
        }
        if (!window.IS_READONLY && t.textarea) {
          t.focus();
        }
      });

      mountEl.addEventListener('pointerdown', () => {
        if (!window.IS_READONLY && t && fa) {
          fa.fit();
          sendResize(tabObj);
        }
      });

      mountEl.addEventListener('touchend', () => {
        if (!window.IS_READONLY && t.textarea) {
          if (document.activeElement !== t.textarea) {
            t.focus();
          }
        }
      });

      const tabObj = {
        id: tabId,
        index: tabIndex,
        title: title,
        term: t,
        fitAddon: fa,
        socket: null,
        mountEl: mountEl,
        reconnectTimer: null,
        pingTimer: null,
        hasAlert: false,
        connected: false,
        cwd: '/root',
        createdAt: Date.now(),
        lastSentCols: null,
        lastSentRows: null
      };

      tabs[tabId] = tabObj;

      setupTabEvents(tabObj);
      connectTabWebSocket(tabObj);
      if (shouldSwitch) {
        switchTab(tabId);
      } else {
        renderTabsList();
      }
      saveTabsState();
      return tabObj;
    }

    function toggleSplitMenu() {
      const menu = document.getElementById('split-menu');
      if (menu) menu.classList.toggle('hidden');
    }

    function closeSplitMenu() {
      const menu = document.getElementById('split-menu');
      if (menu) menu.classList.add('hidden');
    }

    function setSplitMode(mode) {
      let tabKeys = Object.keys(tabs);
      if (mode === 'grid') {
        // Ensure at least 4 tabs exist for Quad Grid mode
        while (Object.keys(tabs).length < 4) {
          const nextIndex = Object.keys(tabs).length + 1;
          createNewTab(`pane-${nextIndex}`, null, false);
        }
        tabKeys = Object.keys(tabs);
      } else if (mode === 'triple-left' || mode === 'triple-col') {
        // Ensure at least 3 tabs exist for 3-pane split modes
        while (Object.keys(tabs).length < 3) {
          const nextIndex = Object.keys(tabs).length + 1;
          createNewTab(`pane-${nextIndex}`, null, false);
        }
        tabKeys = Object.keys(tabs);
      } else if (mode !== 'none' && tabKeys.length < 2) {
        // Automatically create a second tab if user enters dual split mode with only 1 tab
        createNewTab('split-2', null, false);
        tabKeys = Object.keys(tabs);
      }

      splitMode = mode;
      const splitIcon = document.getElementById('split-icon');
      const splitBtn = document.getElementById('split-btn');
      
      if (splitMode === 'grid') {
        if (splitIcon) splitIcon.textContent = '⊞';
        if (splitBtn) splitBtn.className = 'px-2 py-1 text-xs bg-orange-600/30 text-orange-300 border border-orange-500/50 rounded-lg transition font-mono flex items-center gap-1';
        const others = tabKeys.filter(id => id !== activeTabId);
        gridTabIds = [activeTabId, others[0], others[1], others[2]].filter(Boolean);
        tripleTabIds = [];
        dualTabIds = [];
        secondaryTabId = null;
      } else if (splitMode === 'triple-left') {
        if (splitIcon) splitIcon.textContent = '⚿';
        if (splitBtn) splitBtn.className = 'px-2 py-1 text-xs bg-orange-600/30 text-orange-300 border border-orange-500/50 rounded-lg transition font-mono flex items-center gap-1';
        const others = tabKeys.filter(id => id !== activeTabId);
        tripleTabIds = [activeTabId, others[0], others[1]].filter(Boolean);
        gridTabIds = [];
        dualTabIds = [];
        secondaryTabId = null;
      } else if (splitMode === 'triple-col') {
        if (splitIcon) splitIcon.textContent = '|||';
        if (splitBtn) splitBtn.className = 'px-2 py-1 text-xs bg-orange-600/30 text-orange-300 border border-orange-500/50 rounded-lg transition font-mono flex items-center gap-1';
        const others = tabKeys.filter(id => id !== activeTabId);
        tripleTabIds = [activeTabId, others[0], others[1]].filter(Boolean);
        gridTabIds = [];
        dualTabIds = [];
        secondaryTabId = null;
      } else if (splitMode === 'vertical' || splitMode === 'horizontal') {
        if (splitIcon) splitIcon.textContent = splitMode === 'vertical' ? '◫' : '⬒';
        if (splitBtn) splitBtn.className = 'px-2 py-1 text-xs bg-orange-600/30 text-orange-300 border border-orange-500/50 rounded-lg transition font-mono flex items-center gap-1';
        if (!dualTabIds || dualTabIds.length < 2 || !tabs[dualTabIds[0]] || !tabs[dualTabIds[1]]) {
          const remaining = tabKeys.filter(id => id !== activeTabId);
          dualTabIds = [activeTabId, remaining[0] || null].filter(Boolean);
        }
        secondaryTabId = dualTabIds[1] || null;
        gridTabIds = [];
        tripleTabIds = [];
      } else {
        if (splitIcon) splitIcon.textContent = '◫';
        if (splitBtn) splitBtn.className = 'px-2 py-1 text-xs bg-slate-800 hover:bg-slate-700 text-slate-300 rounded-lg transition font-mono flex items-center gap-1';
        dualTabIds = [];
        secondaryTabId = null;
        gridTabIds = [];
        tripleTabIds = [];
      }

      applySplitLayout();
      renderTabsList();
    }

    function cycleSplitFocus() {
      if (splitMode === 'grid' && gridTabIds.length > 0) {
        const curIdx = gridTabIds.indexOf(activeTabId);
        const nextIdx = (curIdx + 1) % gridTabIds.length;
        activeTabId = gridTabIds[nextIdx];
        applySplitLayout();
        renderTabsList();
        const cur = getActiveTab();
        if (cur && cur.term) cur.term.focus();
        return;
      }
      if ((splitMode === 'triple-left' || splitMode === 'triple-col') && tripleTabIds.length > 0) {
        const curIdx = tripleTabIds.indexOf(activeTabId);
        const nextIdx = (curIdx + 1) % tripleTabIds.length;
        activeTabId = tripleTabIds[nextIdx];
        applySplitLayout();
        renderTabsList();
        const cur = getActiveTab();
        if (cur && cur.term) cur.term.focus();
        return;
      }
      if ((splitMode === 'vertical' || splitMode === 'horizontal') && dualTabIds.length >= 2) {
        const curIdx = dualTabIds.indexOf(activeTabId);
        const nextIdx = curIdx === 0 ? 1 : 0;
        activeTabId = dualTabIds[nextIdx];
        applySplitLayout();
        renderTabsList();
        const cur = getActiveTab();
        if (cur && cur.term) cur.term.focus();
        return;
      }
    }

    function removeSplitDividers() {
      [
        'split-divider',
        'grid-divider-v', 'grid-divider-h', 'grid-divider-cross',
        'triple-divider-v', 'triple-divider-h',
        'triple-col-divider-1', 'triple-col-divider-2'
      ].forEach(id => {
        const el = document.getElementById(id);
        if (el) el.remove();
      });
    }

    function applySplitLayout() {
      const container = document.getElementById('terminal-container');
      if (!container) return;

      if (splitMode === 'grid') {
        if (!gridTabIds || gridTabIds.length < 4 || gridTabIds.some(id => !tabs[id])) {
          const tabKeys = Object.keys(tabs);
          const others = tabKeys.filter(id => id !== activeTabId);
          gridTabIds = [activeTabId, others[0], others[1], others[2]].filter(Boolean);
        }

        removeSplitDividers();
        container.style.display = 'block';
        container.style.position = 'relative';
        container.style.overflow = 'hidden';

        const pctX = (splitRatioX * 100).toFixed(2);
        const pctY = (splitRatioY * 100).toFixed(2);
        const invPctX = ((1 - splitRatioX) * 100).toFixed(2);
        const invPctY = ((1 - splitRatioY) * 100).toFixed(2);

        Object.keys(tabs).forEach(id => {
          const t = tabs[id];
          if (!t || !t.mountEl) return;
          const isGridPane = gridTabIds.includes(id);
          if (!isGridPane) {
            t.mountEl.classList.add('hidden');
            t.mountEl.style.border = '';
            t.mountEl.style.position = '';
            return;
          }

          t.mountEl.classList.remove('hidden');
          t.mountEl.style.position = 'absolute';
          t.mountEl.style.boxSizing = 'border-box';
          t.mountEl.style.overflow = 'hidden';

          const isActive = (id === activeTabId);
          t.mountEl.style.border = isActive
            ? '2px solid rgba(249, 115, 22, 0.7)'
            : '2px solid rgba(51, 65, 85, 0.4)';

          if (id === gridTabIds[0]) {
            // Top Left
            t.mountEl.style.top = '0px';
            t.mountEl.style.left = '0px';
            t.mountEl.style.width = `calc(${pctX}% - 3px)`;
            t.mountEl.style.height = `calc(${pctY}% - 3px)`;
            t.mountEl.style.right = '';
            t.mountEl.style.bottom = '';
          } else if (id === gridTabIds[1]) {
            // Top Right
            t.mountEl.style.top = '0px';
            t.mountEl.style.left = `calc(${pctX}% + 3px)`;
            t.mountEl.style.width = `calc(${invPctX}% - 3px)`;
            t.mountEl.style.height = `calc(${pctY}% - 3px)`;
            t.mountEl.style.right = '';
            t.mountEl.style.bottom = '';
          } else if (id === gridTabIds[2]) {
            // Bottom Left
            t.mountEl.style.top = `calc(${pctY}% + 3px)`;
            t.mountEl.style.left = '0px';
            t.mountEl.style.width = `calc(${pctX}% - 3px)`;
            t.mountEl.style.height = `calc(${invPctY}% - 3px)`;
            t.mountEl.style.right = '';
            t.mountEl.style.bottom = '';
          } else if (id === gridTabIds[3]) {
            // Bottom Right
            t.mountEl.style.top = `calc(${pctY}% + 3px)`;
            t.mountEl.style.left = `calc(${pctX}% + 3px)`;
            t.mountEl.style.width = `calc(${invPctX}% - 3px)`;
            t.mountEl.style.height = `calc(${invPctY}% - 3px)`;
            t.mountEl.style.right = '';
            t.mountEl.style.bottom = '';
          }
        });

        // Create Grid Dividers: Vertical bar, Horizontal bar, and Center Crosshair Knot
        const divV = document.createElement('div');
        divV.id = 'grid-divider-v';
        divV.className = 'absolute top-0 bottom-0 w-1.5 bg-slate-800 hover:bg-orange-500 cursor-col-resize z-30 transition-colors select-none';
        divV.style.left = `calc(${pctX}% - 3px)`;
        container.appendChild(divV);

        const divH = document.createElement('div');
        divH.id = 'grid-divider-h';
        divH.className = 'absolute left-0 right-0 h-1.5 bg-slate-800 hover:bg-orange-500 cursor-row-resize z-30 transition-colors select-none';
        divH.style.top = `calc(${pctY}% - 3px)`;
        container.appendChild(divH);

        const divCross = document.createElement('div');
        divCross.id = 'grid-divider-cross';
        divCross.className = 'absolute w-4 h-4 -ml-2 -mt-2 bg-slate-700 hover:bg-orange-500 border-2 border-slate-900 rounded-full cursor-move z-40 transition-colors select-none flex items-center justify-center shadow-lg';
        divCross.title = 'Drag to resize all 4 panes in 2D';
        divCross.style.left = `${pctX}%`;
        divCross.style.top = `${pctY}%`;
        divCross.innerHTML = '<div class="w-1 h-1 bg-white rounded-full"></div>';
        container.appendChild(divCross);

        initGridDividerDragging(divV, divH, divCross);

        setTimeout(() => {
          gridTabIds.forEach(id => {
            const t = tabs[id];
            if (t && t.fitAddon) { t.fitAddon.fit(); sendResize(t); }
          });
          const cur = getActiveTab();
          if (cur && cur.term) cur.term.focus();
        }, 50);
        return;
      }

      // Triple Split: 1 Left (Full height) / 2 Right (Top & Bottom)
      if (splitMode === 'triple-left') {
        if (!tripleTabIds || tripleTabIds.length < 3 || tripleTabIds.some(id => !tabs[id])) {
          const tabKeys = Object.keys(tabs);
          const others = tabKeys.filter(id => id !== activeTabId);
          tripleTabIds = [activeTabId, others[0], others[1]].filter(Boolean);
        }

        removeSplitDividers();
        container.style.display = 'block';
        container.style.position = 'relative';
        container.style.overflow = 'hidden';

        const pctX = (splitRatioX * 100).toFixed(2);
        const pctY = (splitRatioY * 100).toFixed(2);
        const invPctX = ((1 - splitRatioX) * 100).toFixed(2);
        const invPctY = ((1 - splitRatioY) * 100).toFixed(2);

        Object.keys(tabs).forEach(id => {
          const t = tabs[id];
          if (!t || !t.mountEl) return;
          const isTriplePane = tripleTabIds.includes(id);
          if (!isTriplePane) {
            t.mountEl.classList.add('hidden');
            t.mountEl.style.border = '';
            t.mountEl.style.position = '';
            return;
          }

          t.mountEl.classList.remove('hidden');
          t.mountEl.style.position = 'absolute';
          t.mountEl.style.boxSizing = 'border-box';
          t.mountEl.style.overflow = 'hidden';

          const isActive = (id === activeTabId);
          t.mountEl.style.border = isActive
            ? '2px solid rgba(249, 115, 22, 0.7)'
            : '2px solid rgba(51, 65, 85, 0.4)';

          if (id === tripleTabIds[0]) {
            // Pane 1: Left column (full height)
            t.mountEl.style.top = '0px';
            t.mountEl.style.left = '0px';
            t.mountEl.style.width = `calc(${pctX}% - 3px)`;
            t.mountEl.style.height = '100%';
            t.mountEl.style.right = '';
            t.mountEl.style.bottom = '';
          } else if (id === tripleTabIds[1]) {
            // Pane 2: Right Top
            t.mountEl.style.top = '0px';
            t.mountEl.style.left = `calc(${pctX}% + 3px)`;
            t.mountEl.style.width = `calc(${invPctX}% - 3px)`;
            t.mountEl.style.height = `calc(${pctY}% - 3px)`;
            t.mountEl.style.right = '';
            t.mountEl.style.bottom = '';
          } else if (id === tripleTabIds[2]) {
            // Pane 3: Right Bottom
            t.mountEl.style.top = `calc(${pctY}% + 3px)`;
            t.mountEl.style.left = `calc(${pctX}% + 3px)`;
            t.mountEl.style.width = `calc(${invPctX}% - 3px)`;
            t.mountEl.style.height = `calc(${invPctY}% - 3px)`;
            t.mountEl.style.right = '';
            t.mountEl.style.bottom = '';
          }
        });

        // Vertical divider between left pane and right panes
        const divV = document.createElement('div');
        divV.id = 'triple-divider-v';
        divV.className = 'absolute top-0 bottom-0 w-1.5 bg-slate-800 hover:bg-orange-500 cursor-col-resize z-30 transition-colors select-none';
        divV.style.left = `calc(${pctX}% - 3px)`;
        container.appendChild(divV);

        // Horizontal divider between top-right and bottom-right panes
        const divH = document.createElement('div');
        divH.id = 'triple-divider-h';
        divH.className = 'absolute right-0 h-1.5 bg-slate-800 hover:bg-orange-500 cursor-row-resize z-30 transition-colors select-none';
        divH.style.left = `calc(${pctX}% + 3px)`;
        divH.style.top = `calc(${pctY}% - 3px)`;
        container.appendChild(divH);

        initTripleLeftDragging(divV, divH);

        setTimeout(() => {
          tripleTabIds.forEach(id => {
            const t = tabs[id];
            if (t && t.fitAddon) { t.fitAddon.fit(); sendResize(t); }
          });
          const cur = getActiveTab();
          if (cur && cur.term) cur.term.focus();
        }, 50);
        return;
      }

      // Triple Split: 3 Equal/Resizable Columns (|||)
      if (splitMode === 'triple-col') {
        if (!tripleTabIds || tripleTabIds.length < 3 || tripleTabIds.some(id => !tabs[id])) {
          const tabKeys = Object.keys(tabs);
          const others = tabKeys.filter(id => id !== activeTabId);
          tripleTabIds = [activeTabId, others[0], others[1]].filter(Boolean);
        }

        removeSplitDividers();
        container.style.display = 'block';
        container.style.position = 'relative';
        container.style.overflow = 'hidden';

        const c1Pct = (splitRatio3Col1 * 100).toFixed(2);
        const c2Pct = (splitRatio3Col2 * 100).toFixed(2);
        const w1 = `calc(${c1Pct}% - 3px)`;
        const w2 = `calc(${c2Pct - c1Pct}% - 6px)`;
        const w3 = `calc(${(100 - c2Pct).toFixed(2)}% - 3px)`;

        Object.keys(tabs).forEach(id => {
          const t = tabs[id];
          if (!t || !t.mountEl) return;
          const isTriplePane = tripleTabIds.includes(id);
          if (!isTriplePane) {
            t.mountEl.classList.add('hidden');
            t.mountEl.style.border = '';
            t.mountEl.style.position = '';
            return;
          }

          t.mountEl.classList.remove('hidden');
          t.mountEl.style.position = 'absolute';
          t.mountEl.style.boxSizing = 'border-box';
          t.mountEl.style.overflow = 'hidden';
          t.mountEl.style.top = '0px';
          t.mountEl.style.height = '100%';

          const isActive = (id === activeTabId);
          t.mountEl.style.border = isActive
            ? '2px solid rgba(249, 115, 22, 0.7)'
            : '2px solid rgba(51, 65, 85, 0.4)';

          if (id === tripleTabIds[0]) {
            t.mountEl.style.left = '0px';
            t.mountEl.style.width = w1;
          } else if (id === tripleTabIds[1]) {
            t.mountEl.style.left = `calc(${c1Pct}% + 3px)`;
            t.mountEl.style.width = w2;
          } else if (id === tripleTabIds[2]) {
            t.mountEl.style.left = `calc(${c2Pct}% + 3px)`;
            t.mountEl.style.width = w3;
          }
        });

        // 2 Vertical dividers between the 3 columns
        const div1 = document.createElement('div');
        div1.id = 'triple-col-divider-1';
        div1.className = 'absolute top-0 bottom-0 w-1.5 bg-slate-800 hover:bg-orange-500 cursor-col-resize z-30 transition-colors select-none';
        div1.style.left = `calc(${c1Pct}% - 3px)`;
        container.appendChild(div1);

        const div2 = document.createElement('div');
        div2.id = 'triple-col-divider-2';
        div2.className = 'absolute top-0 bottom-0 w-1.5 bg-slate-800 hover:bg-orange-500 cursor-col-resize z-30 transition-colors select-none';
        div2.style.left = `calc(${c2Pct}% - 3px)`;
        container.appendChild(div2);

        initTripleColDragging(div1, div2);

        setTimeout(() => {
          tripleTabIds.forEach(id => {
            const t = tabs[id];
            if (t && t.fitAddon) { t.fitAddon.fit(); sendResize(t); }
          });
          const cur = getActiveTab();
          if (cur && cur.term) cur.term.focus();
        }, 50);
        return;
      }

      // Single mode or dual split mode
      removeSplitDividers();

      if (splitMode === 'vertical' || splitMode === 'horizontal') {
        const tabKeys = Object.keys(tabs);
        if (tabKeys.length >= 2) {
          dualTabIds = (dualTabIds || []).filter(id => tabs[id]);
          if (dualTabIds.length < 2) {
            if (!dualTabIds.includes(activeTabId) && tabs[activeTabId]) {
              dualTabIds.unshift(activeTabId);
            }
            const others = tabKeys.filter(id => !dualTabIds.includes(id));
            dualTabIds = [...dualTabIds, ...others].slice(0, 2);
          }
          secondaryTabId = dualTabIds[1] || null;
        }
      }

      if (splitMode === 'none' || dualTabIds.length < 2 || !tabs[dualTabIds[0]] || !tabs[dualTabIds[1]]) {
        container.style.display = 'block';
        container.style.position = '';
        container.style.overflow = '';
        container.style.flexDirection = '';

        Object.keys(tabs).forEach(id => {
          const t = tabs[id];
          if (t && t.mountEl) {
            t.mountEl.style.width = '100%';
            t.mountEl.style.height = '100%';
            t.mountEl.style.position = '';
            t.mountEl.style.flex = '';
            t.mountEl.style.border = '';
            t.mountEl.style.top = '';
            t.mountEl.style.left = '';
            t.mountEl.style.right = '';
            t.mountEl.style.bottom = '';
            if (id === activeTabId) {
              t.mountEl.classList.remove('hidden');
              setTimeout(() => {
                if (t.fitAddon) t.fitAddon.fit();
                sendResize(t);
                if (t.term) t.term.focus();
              }, 40);
            } else {
              t.mountEl.classList.add('hidden');
            }
          }
        });
        return;
      }

      // Dual Split Mode Active
      const primaryTab = tabs[dualTabIds[0]];
      const secondaryTab = tabs[dualTabIds[1]];
      if (!primaryTab || !secondaryTab) return;

      container.style.display = 'flex';
      container.style.position = '';
      container.style.overflow = '';
      container.style.flexDirection = splitMode === 'vertical' ? 'row' : 'column';

      let divider = document.getElementById('split-divider');
      if (!divider) {
        divider = document.createElement('div');
        divider.id = 'split-divider';
        container.appendChild(divider);
        initSplitDividerDragging(divider);
      }

      if (splitMode === 'vertical') {
        divider.className = 'w-1.5 h-full bg-slate-800 hover:bg-orange-500 cursor-col-resize shrink-0 transition-colors select-none z-20 flex items-center justify-center';
        divider.innerHTML = '<div class="w-0.5 h-8 bg-slate-600 rounded"></div>';
        divider.style.cursor = 'col-resize';
      } else {
        divider.className = 'w-full h-1.5 bg-slate-800 hover:bg-orange-500 cursor-row-resize shrink-0 transition-colors select-none z-20 flex items-center justify-center';
        divider.innerHTML = '<div class="h-0.5 w-8 bg-slate-600 rounded"></div>';
        divider.style.cursor = 'row-resize';
      }

      // Position primary and secondary panes
      Object.keys(tabs).forEach(id => {
        const t = tabs[id];
        if (!t || !t.mountEl) return;
        t.mountEl.style.position = '';
        t.mountEl.style.top = '';
        t.mountEl.style.left = '';
        t.mountEl.style.right = '';
        t.mountEl.style.bottom = '';

        if (id === dualTabIds[0]) {
          t.mountEl.classList.remove('hidden');
          const isFocused = id === activeTabId;
          t.mountEl.style.border = isFocused ? '2px solid rgba(249, 115, 22, 0.4)' : '2px solid rgba(51, 65, 85, 0.4)';
          if (splitMode === 'vertical') {
            t.mountEl.style.width = `calc(${splitRatio * 100}% - 3px)`;
            t.mountEl.style.height = '100%';
          } else {
            t.mountEl.style.width = '100%';
            t.mountEl.style.height = `calc(${splitRatio * 100}% - 3px)`;
          }
          container.insertBefore(t.mountEl, divider);
        } else if (id === dualTabIds[1]) {
          t.mountEl.classList.remove('hidden');
          const isFocused = id === activeTabId;
          t.mountEl.style.border = isFocused ? '2px solid rgba(249, 115, 22, 0.4)' : '2px solid rgba(51, 65, 85, 0.4)';
          if (splitMode === 'vertical') {
            t.mountEl.style.width = `calc(${(1 - splitRatio) * 100}% - 3px)`;
            t.mountEl.style.height = '100%';
          } else {
            t.mountEl.style.width = '100%';
            t.mountEl.style.height = `calc(${(1 - splitRatio) * 100}% - 3px)`;
          }
          if (divider.nextSibling !== t.mountEl) {
            container.appendChild(t.mountEl);
          }
        } else {
          t.mountEl.classList.add('hidden');
          t.mountEl.style.border = '';
        }
      });

      setTimeout(() => {
        if (primaryTab.fitAddon) { primaryTab.fitAddon.fit(); sendResize(primaryTab); }
        if (secondaryTab.fitAddon) { secondaryTab.fitAddon.fit(); sendResize(secondaryTab); }
        const cur = getActiveTab();
        if (cur && cur.term) cur.term.focus();
      }, 50);
    }

    function initSplitDividerDragging(divider) {
      divider.addEventListener('mousedown', (e) => {
        e.preventDefault();
        isDraggingDivider = true;
        dragMode = 'dual';
        document.body.style.cursor = splitMode === 'vertical' ? 'col-resize' : 'row-resize';
        document.body.style.userSelect = 'none';

        const onMouseMove = (moveEvent) => {
          if (!isDraggingDivider) return;
          const container = document.getElementById('terminal-container');
          if (!container) return;
          const rect = container.getBoundingClientRect();

          let ratio = 0.5;
          if (splitMode === 'vertical') {
            ratio = (moveEvent.clientX - rect.left) / rect.width;
          } else {
            ratio = (moveEvent.clientY - rect.top) / rect.height;
          }
          splitRatio = Math.max(0.15, Math.min(0.85, ratio));
          applySplitLayout();
        };

        const onMouseUp = () => {
          isDraggingDivider = false;
          dragMode = null;
          document.body.style.cursor = '';
          document.body.style.userSelect = '';
          window.removeEventListener('mousemove', onMouseMove);
          window.removeEventListener('mouseup', onMouseUp);
          const p = getActiveTab();
          const s = getSecondaryTab();
          if (p && p.fitAddon) { p.fitAddon.fit(); sendResize(p); }
          if (s && s.fitAddon) { s.fitAddon.fit(); sendResize(s); }
        };

        window.addEventListener('mousemove', onMouseMove);
        window.addEventListener('mouseup', onMouseUp);
      });
    }

    function initGridDividerDragging(divV, divH, divCross) {
      const startDrag = (e, mode) => {
        e.preventDefault();
        isDraggingDivider = true;
        dragMode = mode;
        if (mode === 'grid-v') document.body.style.cursor = 'col-resize';
        else if (mode === 'grid-h') document.body.style.cursor = 'row-resize';
        else document.body.style.cursor = 'move';
        document.body.style.userSelect = 'none';

        const onMouseMove = (moveEvent) => {
          if (!isDraggingDivider) return;
          const container = document.getElementById('terminal-container');
          if (!container) return;
          const rect = container.getBoundingClientRect();

          if (dragMode === 'grid-v' || dragMode === 'grid-cross') {
            const rx = (moveEvent.clientX - rect.left) / rect.width;
            splitRatioX = Math.max(0.15, Math.min(0.85, rx));
          }
          if (dragMode === 'grid-h' || dragMode === 'grid-cross') {
            const ry = (moveEvent.clientY - rect.top) / rect.height;
            splitRatioY = Math.max(0.15, Math.min(0.85, ry));
          }
          applySplitLayout();
        };

        const onMouseUp = () => {
          isDraggingDivider = false;
          dragMode = null;
          document.body.style.cursor = '';
          document.body.style.userSelect = '';
          window.removeEventListener('mousemove', onMouseMove);
          window.removeEventListener('mouseup', onMouseUp);
          gridTabIds.forEach(id => {
            const t = tabs[id];
            if (t && t.fitAddon) { t.fitAddon.fit(); sendResize(t); }
          });
        };

        window.addEventListener('mousemove', onMouseMove);
        window.addEventListener('mouseup', onMouseUp);
      };

      divV.addEventListener('mousedown', (e) => startDrag(e, 'grid-v'));
      divH.addEventListener('mousedown', (e) => startDrag(e, 'grid-h'));
      divCross.addEventListener('mousedown', (e) => startDrag(e, 'grid-cross'));
    }

    function initTripleLeftDragging(divV, divH) {
      const startDrag = (e, mode) => {
        e.preventDefault();
        isDraggingDivider = true;
        dragMode = mode;
        document.body.style.cursor = mode === 'triple-v' ? 'col-resize' : 'row-resize';
        document.body.style.userSelect = 'none';

        const onMouseMove = (moveEvent) => {
          if (!isDraggingDivider) return;
          const container = document.getElementById('terminal-container');
          if (!container) return;
          const rect = container.getBoundingClientRect();

          if (dragMode === 'triple-v') {
            const rx = (moveEvent.clientX - rect.left) / rect.width;
            splitRatioX = Math.max(0.15, Math.min(0.85, rx));
          } else if (dragMode === 'triple-h') {
            const ry = (moveEvent.clientY - rect.top) / rect.height;
            splitRatioY = Math.max(0.15, Math.min(0.85, ry));
          }
          applySplitLayout();
        };

        const onMouseUp = () => {
          isDraggingDivider = false;
          dragMode = null;
          document.body.style.cursor = '';
          document.body.style.userSelect = '';
          window.removeEventListener('mousemove', onMouseMove);
          window.removeEventListener('mouseup', onMouseUp);
          tripleTabIds.forEach(id => {
            const t = tabs[id];
            if (t && t.fitAddon) { t.fitAddon.fit(); sendResize(t); }
          });
        };

        window.addEventListener('mousemove', onMouseMove);
        window.addEventListener('mouseup', onMouseUp);
      };

      divV.addEventListener('mousedown', (e) => startDrag(e, 'triple-v'));
      divH.addEventListener('mousedown', (e) => startDrag(e, 'triple-h'));
    }

    function initTripleColDragging(div1, div2) {
      const startDrag = (e, mode) => {
        e.preventDefault();
        isDraggingDivider = true;
        dragMode = mode;
        document.body.style.cursor = 'col-resize';
        document.body.style.userSelect = 'none';

        const onMouseMove = (moveEvent) => {
          if (!isDraggingDivider) return;
          const container = document.getElementById('terminal-container');
          if (!container) return;
          const rect = container.getBoundingClientRect();
          const rx = (moveEvent.clientX - rect.left) / rect.width;

          if (dragMode === 'col1') {
            splitRatio3Col1 = Math.max(0.15, Math.min(splitRatio3Col2 - 0.1, rx));
          } else if (dragMode === 'col2') {
            splitRatio3Col2 = Math.max(splitRatio3Col1 + 0.1, Math.min(0.85, rx));
          }
          applySplitLayout();
        };

        const onMouseUp = () => {
          isDraggingDivider = false;
          dragMode = null;
          document.body.style.cursor = '';
          document.body.style.userSelect = '';
          window.removeEventListener('mousemove', onMouseMove);
          window.removeEventListener('mouseup', onMouseUp);
          tripleTabIds.forEach(id => {
            const t = tabs[id];
            if (t && t.fitAddon) { t.fitAddon.fit(); sendResize(t); }
          });
        };

        window.addEventListener('mousemove', onMouseMove);
        window.addEventListener('mouseup', onMouseUp);
      };

      div1.addEventListener('mousedown', (e) => startDrag(e, 'col1'));
      div2.addEventListener('mousedown', (e) => startDrag(e, 'col2'));
    }

    function switchTab(tabId) {
      if (!tabs[tabId]) return;

      if (splitMode === 'grid') {
        if (!gridTabIds.includes(tabId)) {
          // Replace inactive grid pane with this tab
          const idxToReplace = gridTabIds.indexOf(activeTabId);
          if (idxToReplace !== -1) {
            gridTabIds[idxToReplace] = tabId;
          } else {
            gridTabIds[0] = tabId;
          }
        }
        activeTabId = tabId;
        const activeTab = tabs[activeTabId];
        if (activeTab) activeTab.hasAlert = false;
        applySplitLayout();
        renderTabsList();
        saveTabsState();
        if (activeTab && activeTab.term) activeTab.term.focus();
        return;
      }

      if (splitMode === 'triple-left' || splitMode === 'triple-col') {
        if (!tripleTabIds.includes(tabId)) {
          const idxToReplace = tripleTabIds.indexOf(activeTabId);
          if (idxToReplace !== -1) {
            tripleTabIds[idxToReplace] = tabId;
          } else {
            tripleTabIds[0] = tabId;
          }
        }
        activeTabId = tabId;
        const activeTab = tabs[activeTabId];
        if (activeTab) activeTab.hasAlert = false;
        applySplitLayout();
        renderTabsList();
        saveTabsState();
        if (activeTab && activeTab.term) activeTab.term.focus();
        return;
      }

      if (splitMode === 'vertical' || splitMode === 'horizontal') {
        if (!dualTabIds.includes(tabId)) {
          const idxToReplace = dualTabIds.indexOf(activeTabId);
          if (idxToReplace !== -1) {
            dualTabIds[idxToReplace] = tabId;
          } else {
            dualTabIds[0] = tabId;
          }
        }
        activeTabId = tabId;
        secondaryTabId = dualTabIds.find(id => id !== activeTabId) || null;
        const activeTab = tabs[activeTabId];
        if (activeTab) activeTab.hasAlert = false;
        applySplitLayout();
        renderTabsList();
        saveTabsState();
        if (activeTab && activeTab.term) activeTab.term.focus();
        return;
      }

      activeTabId = tabId;
      const activeTab = tabs[tabId];
      activeTab.hasAlert = false;
      renderTabsList();
      saveTabsState();
      fetchCwdEntries(tabId);

      Object.keys(tabs).forEach(id => {
        const t = tabs[id];
        if (t && t.mountEl) {
          if (id === tabId) {
            t.mountEl.classList.remove('hidden');
          } else {
            t.mountEl.classList.add('hidden');
          }
        }
      });

      if (activeTab.fitAddon) {
        setTimeout(() => {
          activeTab.fitAddon.fit();
          activeTab.lastSentCols = null;
          activeTab.lastSentRows = null;
          sendResize(activeTab);
        }, 30);
      }
      if (activeTab.term) {
        activeTab.term.focus();
      }

      const connBadge = document.getElementById('conn-badge');
      if (connBadge) {
        if (activeTab.connected) {
          connBadge.innerHTML = '<span class="w-1.5 h-1.5 rounded-full bg-emerald-400 animate-pulse"></span> Connected';
          connBadge.className = 'text-[11px] sm:text-xs px-2 py-0.5 rounded-full bg-emerald-500/20 text-emerald-400 font-mono flex items-center gap-1';
        } else {
          connBadge.innerHTML = '<span class="w-1.5 h-1.5 rounded-full bg-amber-400 animate-ping"></span> Connecting...';
          connBadge.className = 'text-[11px] sm:text-xs px-2 py-0.5 rounded-full bg-amber-500/20 text-amber-400 font-mono flex items-center gap-1';
        }
      }

      updateCwd();
    }

    function closeTab(tabId, silent = false, keepBackendAlive = false) {
      const tabKeys = Object.keys(tabs);
      if (tabKeys.length <= 1 && !silent && !keepBackendAlive) {
        showToast('Cannot close the last open tab');
        return;
      }
      const tab = tabs[tabId];
      if (!tab) return;

      tab.isClosed = true;
      if (tab.pingTimer) { clearInterval(tab.pingTimer); tab.pingTimer = null; }
      if (tab.reconnectTimer) { clearTimeout(tab.reconnectTimer); tab.reconnectTimer = null; }
      if (tab.socket) {
        tab.socket.onopen = null;
        tab.socket.onmessage = null;
        tab.socket.onerror = null;
        tab.socket.onclose = null;
        try { tab.socket.close(); } catch(e) {}
        tab.socket = null;
      }

      if (!silent && !keepBackendAlive) {
        const closeUrl = `/api/tab_close?tab=${encodeURIComponent(tabId)}&token=${encodeURIComponent(sessionToken || '')}`;
        if (navigator.sendBeacon) {
          try {
            navigator.sendBeacon(closeUrl);
          } catch (e) {
            fetch(closeUrl, { method: 'POST', keepalive: true }).catch(() => {});
          }
        } else {
          fetch(closeUrl, { method: 'POST', keepalive: true }).catch(() => {});
        }
      }

      if (tab.mountEl && tab.mountEl.parentNode) {
        tab.mountEl.parentNode.removeChild(tab.mountEl);
      }
      if (tab.term) {
        try { tab.term.dispose(); } catch(e) {}
      }

      delete tabs[tabId];
      saveTabsState();

      if (splitMode === 'grid') {
        const remainingKeys = Object.keys(tabs);
        if (remainingKeys.length < 4) {
          setSplitMode('triple-left');
          return;
        } else {
          gridTabIds = gridTabIds.filter(id => id !== tabId);
          const unused = remainingKeys.find(id => !gridTabIds.includes(id));
          if (unused) gridTabIds.push(unused);
          if (activeTabId === tabId) {
            activeTabId = gridTabIds[0];
          }
          applySplitLayout();
          renderTabsList();
          return;
        }
      }

      if (splitMode === 'triple-left' || splitMode === 'triple-col') {
        const remainingKeys = Object.keys(tabs);
        if (remainingKeys.length < 3) {
          setSplitMode('vertical');
          return;
        } else {
          tripleTabIds = tripleTabIds.filter(id => id !== tabId);
          const unused = remainingKeys.find(id => !tripleTabIds.includes(id));
          if (unused) tripleTabIds.push(unused);
          if (activeTabId === tabId) {
            activeTabId = tripleTabIds[0];
          }
          applySplitLayout();
          renderTabsList();
          return;
        }
      }

      if (splitMode === 'vertical' || splitMode === 'horizontal') {
        const remainingKeys = Object.keys(tabs);
        if (remainingKeys.length < 2) {
          setSplitMode('none');
          return;
        } else {
          dualTabIds = dualTabIds.filter(id => id !== tabId);
          const unused = remainingKeys.find(id => !dualTabIds.includes(id));
          if (unused) dualTabIds.push(unused);
          if (activeTabId === tabId) {
            activeTabId = dualTabIds[0];
          }
          secondaryTabId = dualTabIds[1] || null;
          applySplitLayout();
          renderTabsList();
          return;
        }
      }

      if (activeTabId === tabId) {
        const remaining = Object.keys(tabs);
        if (remaining.length > 0) {
          switchTab(remaining[remaining.length - 1]);
        }
      } else {
        renderTabsList();
      }
    }

    function closeCurrentTab() {
      if (activeTabId) closeTab(activeTabId);
    }

    let draggedTabId = null;

    function moveTab(tabId, direction) {
      const keys = Object.keys(tabs);
      const curIdx = keys.indexOf(tabId);
      if (curIdx === -1) return;
      const targetIdx = curIdx + direction;
      if (targetIdx < 0 || targetIdx >= keys.length) return;

      const newOrder = [...keys];
      const [removed] = newOrder.splice(curIdx, 1);
      newOrder.splice(targetIdx, 0, removed);

      const reorderedTabs = {};
      newOrder.forEach(id => {
        reorderedTabs[id] = tabs[id];
      });
      tabs = reorderedTabs;

      renderTabsList();
      saveTabsState();
      fetchCwdEntries(tabId);
      showToast(`Tab moved ${direction < 0 ? 'left' : 'right'}`);
    }

    function reorderTabTo(draggedId, targetId, placeAfter) {
      if (!draggedId || !targetId || draggedId === targetId) return;
      const keys = Object.keys(tabs);
      const fromIdx = keys.indexOf(draggedId);
      const toIdx = keys.indexOf(targetId);
      if (fromIdx === -1 || toIdx === -1) return;

      const newOrder = [...keys];
      newOrder.splice(fromIdx, 1);
      const insertIdx = newOrder.indexOf(targetId) + (placeAfter ? 1 : 0);
      newOrder.splice(insertIdx, 0, draggedId);

      const reorderedTabs = {};
      newOrder.forEach(id => {
        reorderedTabs[id] = tabs[id];
      });
      tabs = reorderedTabs;

      renderTabsList();
      saveTabsState();
      fetchCwdEntries(tabId);
    }

    const WINDOW_INSTANCE_ID = 'win_' + Math.random().toString(36).slice(2, 10);
    const tabSyncChannel = (typeof BroadcastChannel === 'function') ? new BroadcastChannel('fire_ssh_tabs') : null;
    let claimedDraggedTabs = new Set();
    let dragStartClientY = 0;

    function detachTabLocally(tabId) {
      if (!tabs[tabId]) return;
      if (Object.keys(tabs).length <= 1) {
        createNewTab('bash');
      }
      closeTab(tabId, true, true);
    }

    function openDetachedTabWindow(tabId) {
      try {
        const u = new URL(window.location.href);
        u.searchParams.set('detachTab', tabId);
        const win = window.open(u.toString(), '_blank', 'width=1120,height=720');
        if (win) {
          detachTabLocally(tabId);
          return true;
        }
        showToast('Popup blocked — allow popups or use the ↗ pop-out button on the tab');
      } catch (err) {
        console.debug('openDetachedTabWindow error', err);
      }
      return false;
    }

    function adoptExternalTab(payload, targetId = null, placeAfter = true) {
      if (!payload || !payload.tabId) return false;
      const extTabId = payload.tabId;
      if (tabs[extTabId]) {
        switchTab(extTabId);
        return true;
      }
      const created = createNewTab(payload.title || 'bash', extTabId, true);
      if (created && payload.lockedTitle) {
        created.lockedTitle = payload.lockedTitle;
        created.title = payload.lockedTitle;
      }
      if (targetId && tabs[targetId]) {
        reorderTabTo(extTabId, targetId, placeAfter);
      }
      renderTabsList();
      saveTabsState();
      if (tabSyncChannel) {
        tabSyncChannel.postMessage({
          type: 'tab_claimed',
          tabId: extTabId,
          sourceWindowId: payload.sourceWindowId,
          targetWindowId: WINDOW_INSTANCE_ID,
        });
      }
      return true;
    }

    if (tabSyncChannel) {
      tabSyncChannel.onmessage = (event) => {
        const msg = event && event.data;
        if (!msg || msg.type !== 'tab_claimed') return;
        if (msg.sourceWindowId === WINDOW_INSTANCE_ID && msg.targetWindowId !== WINDOW_INSTANCE_ID) {
          claimedDraggedTabs.add(msg.tabId);
          detachTabLocally(msg.tabId);
        }
      };
    }

    function parseCrossWindowTabTransfer(e) {
      if (!e || !e.dataTransfer) return null;
      try {
        const raw = e.dataTransfer.getData('application/x-fire-ssh-tab');
        if (raw && raw.startsWith('{')) {
          const parsed = JSON.parse(raw);
          if (parsed && parsed.tabId) return parsed;
        }
      } catch (_) {}
      try {
        const stored = localStorage.getItem('fire_ssh_dragging_tab');
        if (stored && stored.startsWith('{')) {
          const parsed = JSON.parse(stored);
          if (parsed && parsed.tabId && (Date.now() - (parsed.ts || 0) < 15000)) {
            return parsed;
          }
        }
      } catch (_) {}
      return null;
    }

    function handleTabBarDragOver(e) {
      const ext = draggedTabId ? null : parseCrossWindowTabTransfer(e);
      if (draggedTabId || (ext && ext.sourceWindowId !== WINDOW_INSTANCE_ID)) {
        e.preventDefault();
        if (e.dataTransfer) e.dataTransfer.dropEffect = 'move';
      }
    }

    function handleTabBarDrop(e) {
      if (draggedTabId) return;
      const ext = parseCrossWindowTabTransfer(e);
      if (ext && ext.sourceWindowId !== WINDOW_INSTANCE_ID) {
        e.preventDefault();
        e.stopPropagation();
        adoptExternalTab(ext, null, true);
      }
    }

    function handleTabDragStart(e, tabId) {
      draggedTabId = tabId;
      dragStartClientY = e.clientY || 0;
      claimedDraggedTabs.delete(tabId);
      const tab = tabs[tabId] || {};
      const payload = JSON.stringify({
        tabId,
        title: tab.title || 'bash',
        lockedTitle: tab.lockedTitle || null,
        sourceWindowId: WINDOW_INSTANCE_ID,
        ts: Date.now(),
      });
      e.dataTransfer.effectAllowed = 'move';
      try {
        e.dataTransfer.setData('application/x-fire-ssh-tab', payload);
      } catch (err) {}
      try { localStorage.setItem('fire_ssh_dragging_tab', payload); } catch (_) {}
      e.dataTransfer.setData('text/plain', tabId);
      const tabEl = e.currentTarget;
      setTimeout(() => {
        if (tabEl) tabEl.classList.add('tab-dragging');
      }, 0);
    }

    function handleTabDragOver(e, tabId) {
      const ext = (!draggedTabId) ? parseCrossWindowTabTransfer(e) : null;
      const isCrossWindow = !!(ext && ext.sourceWindowId !== WINDOW_INSTANCE_ID);
      if ((!draggedTabId && !isCrossWindow) || draggedTabId === tabId) return;
      e.preventDefault();
      e.dataTransfer.dropEffect = 'move';
      const rect = e.currentTarget.getBoundingClientRect();
      const midpoint = rect.left + rect.width / 2;
      e.currentTarget.classList.remove('tab-drag-over-left', 'tab-drag-over-right');
      if (e.clientX < midpoint) {
        e.currentTarget.classList.add('tab-drag-over-left');
      } else {
        e.currentTarget.classList.add('tab-drag-over-right');
      }
    }

    function handleTabDragLeave(e) {
      e.currentTarget.classList.remove('tab-drag-over-left', 'tab-drag-over-right');
    }

    function handleTabDrop(e, targetId) {
      e.currentTarget.classList.remove('tab-drag-over-left', 'tab-drag-over-right');
      if (!draggedTabId) {
        const ext = parseCrossWindowTabTransfer(e);
        if (ext && ext.sourceWindowId !== WINDOW_INSTANCE_ID) {
          e.preventDefault();
          e.stopPropagation();
          const rect = e.currentTarget.getBoundingClientRect();
          const placeAfter = e.clientX >= (rect.left + rect.width / 2);
          adoptExternalTab(ext, targetId, placeAfter);
          return;
        }
        // Not a tab reorder — this is an external file drop over the tab bar!
        // Allow the event to bubble to the window drop handler so the file upload modal opens.
        return;
      }
      e.preventDefault();
      if (draggedTabId === targetId) {
        draggedTabId = null;
        return;
      }
      const rect = e.currentTarget.getBoundingClientRect();
      const placeAfter = e.clientX >= (rect.left + rect.width / 2);
      reorderTabTo(draggedTabId, targetId, placeAfter);
      draggedTabId = null;
    }

    function handleTabDragEnd(e) {
      const finishedTabId = draggedTabId;
      e.currentTarget.classList.remove('tab-dragging', 'tab-drag-over-left', 'tab-drag-over-right');
      document.querySelectorAll('.tab-item').forEach(el => {
        el.classList.remove('tab-dragging', 'tab-drag-over-left', 'tab-drag-over-right');
      });
      draggedTabId = null;
      dragCounter = 0;
      const overlay = document.getElementById('drop-overlay');
      if (overlay) overlay.classList.add('hidden');
      try { localStorage.removeItem('fire_ssh_dragging_tab'); } catch (_) {}

      // Tear-off into a new browser window when dragged outside the tab bar / viewport
      if (finishedTabId && !claimedDraggedTabs.has(finishedTabId) && Object.keys(tabs).length > 1) {
        const dropEffect = e.dataTransfer ? e.dataTransfer.dropEffect : 'none';
        const tabBar = document.getElementById('tab-bar-container');
        const barRect = tabBar ? tabBar.getBoundingClientRect() : null;
        const outsideBar = barRect
          ? (e.clientY > barRect.bottom + 55 || e.clientY < barRect.top - 30)
          : (Math.abs((e.clientY || 0) - dragStartClientY) > 65);
        const outsideViewport = (e.clientX <= 0 || e.clientY <= 0 || e.clientX >= window.innerWidth || e.clientY >= window.innerHeight);
        if (dropEffect === 'none' && (outsideBar || outsideViewport)) {
          openDetachedTabWindow(finishedTabId);
        }
      }
    }

    function renderTabsList() {
      const listEl = document.getElementById('tabs-list');
      if (!listEl) return;
      const tabKeys = Object.keys(tabs);
      if (tabKeys.length === 0) return;

      listEl.innerHTML = tabKeys.map((tabId, idx) => {
        const tab = tabs[tabId];
        tab.index = idx + 1;
        const isActive = tabId === activeTabId;
        const isDual = splitMode === 'vertical' || splitMode === 'horizontal';
        const dualPaneIdx = isDual ? dualTabIds.indexOf(tabId) : -1;
        const gridPaneIdx = splitMode === 'grid' ? gridTabIds.indexOf(tabId) : -1;
        const isTripleMode = splitMode === 'triple-left' || splitMode === 'triple-col';
        const triplePaneIdx = isTripleMode ? tripleTabIds.indexOf(tabId) : -1;
        const statusDot = tab.connected ? 'bg-emerald-400' : 'bg-amber-400';
        const alertBadge = tab.hasAlert ? '<span class="animate-bounce text-xs">🔔</span>' : '';
        
        let splitBadge = '';
        if (splitMode === 'grid' && gridPaneIdx !== -1) {
          const badgeClass = isActive
            ? 'bg-orange-950 text-orange-400 border-orange-800'
            : 'bg-slate-800 text-slate-400 border-slate-700';
          splitBadge = `<span class="text-[9px] px-1 py-0.2 rounded font-sans border ${badgeClass}">Pane ${gridPaneIdx + 1}</span>`;
        } else if (isTripleMode && triplePaneIdx !== -1) {
          const badgeClass = isActive
            ? 'bg-orange-950 text-orange-400 border-orange-800'
            : 'bg-slate-800 text-slate-400 border-slate-700';
          splitBadge = `<span class="text-[9px] px-1 py-0.2 rounded font-sans border ${badgeClass}">Pane ${triplePaneIdx + 1}</span>`;
        } else if (isDual && dualPaneIdx !== -1) {
          const badgeClass = isActive
            ? 'bg-orange-950 text-orange-400 border-orange-800'
            : 'bg-slate-800 text-slate-400 border-slate-700';
          splitBadge = `<span class="text-[9px] px-1 py-0.2 rounded font-sans border ${badgeClass}">Pane ${dualPaneIdx + 1}</span>`;
        }

        const popoutBtn = (!IS_DETACHED_WINDOW && !window.IS_READONLY) ? `
          <button onclick="event.stopPropagation(); openDetachedTabWindow('${tabId}')" title="Open Tab in New Window" class="opacity-0 group-hover:opacity-100 hover:text-orange-400 hover:bg-slate-800/80 p-0.5 rounded transition ml-0.5 text-[10px]">↗</button>` : '';

        const closeBtn = tabKeys.length > 1 ? `
          <button onclick="event.stopPropagation(); closeTab('${tabId}')" title="Close Tab (Alt+W)" class="opacity-40 group-hover:opacity-100 hover:text-rose-400 hover:bg-slate-800/80 p-0.5 rounded transition ml-0.5">
            <svg viewBox="0 0 24 24" width="10" height="10" fill="none" stroke="currentColor" stroke-width="2.5"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg>
          </button>` : '';

        const safeTitle = escapeHtml(tab.title || 'bash');
        let borderClass = 'bg-slate-950/70 text-slate-400 border-transparent hover:bg-slate-900/60 hover:text-slate-200';
        if (isActive) {
          borderClass = 'bg-slate-900 text-white border-orange-500 shadow-md font-semibold';
        } else if ((isDual && dualPaneIdx !== -1) || (splitMode === 'grid' && gridPaneIdx !== -1) || (isTripleMode && triplePaneIdx !== -1)) {
          borderClass = 'bg-slate-900/80 text-slate-200 border-slate-600 shadow-sm';
        }

        return `
          <div onclick="switchTab('${tabId}')"
               ondblclick="event.stopPropagation(); promptRenameTab('${tabId}')"
               draggable="true"
               ondragstart="handleTabDragStart(event, '${tabId}')"
               ondragover="handleTabDragOver(event, '${tabId}')"
               ondragleave="handleTabDragLeave(event)"
               ondrop="handleTabDrop(event, '${tabId}')"
               ondragend="handleTabDragEnd(event)"
               data-tab-id="${tabId}"
               title="Click to switch, drag to reorder, double-click to rename (Ctrl+Shift+←/→ to move)"
               class="tab-item group flex items-center gap-1.5 px-3 py-1 rounded-t-lg text-xs font-mono cursor-pointer transition select-none border-t-2 ${borderClass}">
            <span class="w-1.5 h-1.5 rounded-full ${statusDot} shrink-0"></span>
            ${alertBadge}
            <span class="truncate max-w-[100px] sm:max-w-[140px] pointer-events-none">${tab.index}: ${safeTitle}</span>
            ${splitBadge}
            ${popoutBtn}
            ${closeBtn}
          </div>
        `;
      }).join('');
    }

    function isTerminalQueryResponse(data) {
      if (!data || data.charCodeAt(0) !== 27) return false;
      if ((data.startsWith('\x1b[>') || data.startsWith('\x1b[?')) && /[cu]$/.test(data)) return true;
      if (data === '\x1b[0n' || data === '\x1b[3n') return true;
      return /^\x1b\](4|10|11|12);/.test(data);
    }

    function setupTabEvents(tab) {
      const t = tab.term;

      // Terminal Bell
      t.onBell(() => {
        const isBg = tab.id !== activeTabId;
        if (isBg) { tab.hasAlert = true; renderTabsList(); }
        triggerTaskAlert(
          isBg ? `[Tab ${tab.index}: ${tab.title}] Bell` : 'Terminal Bell',
          'Process requested attention',
          'bell'
        );
      });

      // OSC 9 & 777
      if (t.parser && t.parser.registerOscHandler) {
        t.parser.registerOscHandler(9, (data) => {
          const isBg = tab.id !== activeTabId;
          if (isBg) { tab.hasAlert = true; renderTabsList(); }
          triggerTaskAlert(isBg ? `[Tab ${tab.index}] Notification` : 'Antigravity Notification', data, 'osc9');
          return true;
        });
        t.parser.registerOscHandler(777, (data) => {
          const isBg = tab.id !== activeTabId;
          if (isBg) { tab.hasAlert = true; renderTabsList(); }
          const parts = data.split(';');
          if (parts[0] === 'notify') {
            const title = parts[1] || 'Antigravity Notification';
            const msg = parts.slice(2).join(';') || 'Task finished';
            triggerTaskAlert(isBg ? `[Tab ${tab.index}] ${title}` : title, msg, 'osc777');
          }
          return true;
        });
      }

      if (t.parser && t.parser.registerCsiHandler) {
        t.parser.registerCsiHandler({ prefix: '>', final: 'c' }, () => true);
        t.parser.registerCsiHandler({ prefix: '=', final: 'c' }, () => true);
      }

      // Mouse & contextmenu on mountEl
      tab.mountEl.addEventListener('contextmenu', (e) => {
        e.preventDefault();
        showContextMenu(e.clientX, e.clientY);
      });

      tab.mountEl.addEventListener('auxclick', (e) => {
        if (e.button === 1) {
          e.preventDefault();
          pasteFromClipboard(false, true);
        }
      });

      // Custom key event handler
      t.attachCustomKeyEventHandler((e) => {
        if (e.key === 'F12' || e.keyCode === 123) {
          return false;
        }
        if (e.type === 'keydown') {
          const isCtrlOrMeta = e.ctrlKey || e.metaKey;

          // Copy
          if ((isCtrlOrMeta && (e.key === 'c' || e.key === 'C')) || (isCtrlOrMeta && e.key === 'Insert')) {
            if (t.hasSelection()) {
              copySelectionToClipboard(true);
              return false;
            }
            if (e.metaKey && !e.ctrlKey) return false;
            if (e.shiftKey) return false;
            sendInterrupt();
            return false;
          }

          // Paste (handled by native document paste listener for Ctrl+V / Cmd+V; handle Shift+Insert / Paste key)
          if (e.shiftKey && (e.key === 'Insert' || e.key === 'Paste')) {
            pasteFromClipboard(true, true);
            return false;
          }

          // Select All
          if (((e.metaKey && !e.ctrlKey) || (e.ctrlKey && e.shiftKey)) && (e.key === 'a' || e.key === 'A')) {
            selectAllTerm();
            return false;
          }

          // Clear
          if (e.metaKey && !e.ctrlKey && (e.key === 'k' || e.key === 'K')) {
            clearTerm();
            return false;
          }

          // Ctrl+Z (Suspend)
          if (e.ctrlKey && (e.key === 'z' || e.key === 'Z')) {
            sendSuspend();
            return false;
          }

          // Ctrl+D (EOF)
          if (e.ctrlKey && (e.key === 'd' || e.key === 'D')) {
            sendEOF();
            return false;
          }

          // Ctrl+L (Clear screen)
          if (e.ctrlKey && (e.key === 'l' || e.key === 'L')) {
            if (tab.socket && tab.socket.readyState === WebSocket.OPEN) {
              tab.socket.send(JSON.stringify({ type: 'input', data: '\x0c' }));
            }
            return false;
          }

          // Ctrl+W / Alt+W
          if (e.altKey && (e.key === 'w' || e.key === 'W')) {
            const shells = ['bash', 'sh', 'zsh', 'fish', 'dash', 'ash'];
            if (Object.keys(tabs).length > 1 && shells.includes(tab.title)) {
              e.preventDefault();
              closeTab(tab.id);
              return false;
            }
            e.preventDefault();
            sendCtrlW();
            return false;
          }
          if (e.ctrlKey && (e.key === 'w' || e.key === 'W')) {
            e.preventDefault();
            sendCtrlW();
            return false;
          }

          // Alt+T: New Tab
          if (e.altKey && (e.key === 't' || e.key === 'T')) {
            e.preventDefault();
            createNewTab();
            return false;
          }

          // Alt+1 .. Alt+9: Switch Tab
          if (e.altKey && e.key >= '1' && e.key <= '9') {
            e.preventDefault();
            const targetIdx = parseInt(e.key, 10) - 1;
            const tabKeys = Object.keys(tabs);
            if (targetIdx < tabKeys.length) {
              switchTab(tabKeys[targetIdx]);
            }
            return false;
          }

          // Alt+V: Vertical Split
          if (e.altKey && (e.key === 'v' || e.key === 'V')) {
            e.preventDefault();
            setSplitMode(splitMode === 'vertical' ? 'none' : 'vertical');
            return false;
          }

          // Alt+H: Horizontal Split
          if (e.altKey && (e.key === 'h' || e.key === 'H')) {
            e.preventDefault();
            setSplitMode(splitMode === 'horizontal' ? 'none' : 'horizontal');
            return false;
          }

          // Alt+3: Triple Split (1 Left / 2 Right)
          if (e.altKey && e.key === '3') {
            e.preventDefault();
            setSplitMode(splitMode === 'triple-left' ? 'none' : 'triple-left');
            return false;
          }

          // Alt+C: 3 Columns
          if (e.altKey && (e.key === 'c' || e.key === 'C')) {
            e.preventDefault();
            setSplitMode(splitMode === 'triple-col' ? 'none' : 'triple-col');
            return false;
          }

          // Alt+G: 2x2 Quad Grid
          if (e.altKey && (e.key === 'g' || e.key === 'G')) {
            e.preventDefault();
            setSplitMode(splitMode === 'grid' ? 'none' : 'grid');
            return false;
          }

          // Alt+S: Single mode
          if (e.altKey && (e.key === 's' || e.key === 'S')) {
            e.preventDefault();
            setSplitMode('none');
            return false;
          }

          // Alt+O: Cycle split focus
          if (e.altKey && (e.key === 'o' || e.key === 'O')) {
            e.preventDefault();
            cycleSplitFocus();
            return false;
          }

          // Ctrl+Shift+Left / Ctrl+Shift+Right or PageUp / PageDown: Move / Reorder Tab
          if ((e.ctrlKey || e.metaKey) && e.shiftKey && (e.key === 'ArrowLeft' || e.key === 'ArrowRight' || e.key === 'PageUp' || e.key === 'PageDown' || e.key === 'Left' || e.key === 'Right')) {
            e.preventDefault();
            e.stopPropagation();
            if (activeTabId) {
              const isLeft = (e.key === 'ArrowLeft' || e.key === 'Left' || e.key === 'PageUp');
              moveTab(activeTabId, isLeft ? -1 : 1);
            }
            return false;
          }

          // Shift+Tab: Backtab
          if (e.shiftKey && e.key === 'Tab') {
            e.preventDefault();
            sendTerminalData('\x1b[Z');
            return false;
          }

          // F11: Toggle Fullscreen
          if (e.key === 'F11' || e.keyCode === 122) {
            e.preventDefault();
            e.stopPropagation();
            toggleFullscreen();
            return false;
          }

        }
        return true;
      });

      // Terminal Data handler
      if (!window.IS_READONLY) {
        t.onData(data => {
          if (isTerminalQueryResponse(data)) return;
          if (data.includes('\r') || data.includes('\n')) {
            if (typeof scheduleCwdEntriesRefresh === 'function') {
              scheduleCwdEntriesRefresh(tab.id);
            }
          }
          if (tab.fitAddon && tab.term) {
            if (tab.lastSentCols !== tab.term.cols || tab.lastSentRows !== tab.term.rows) {
              sendResize(tab);
            }
          }
          if (ctrlSticky && data.length > 0) {
            sendCtrlChar(data[0]);
            if (data.length > 1) {
              sendTerminalData(data.slice(1));
            }
            return;
          }
          if (altSticky && data.length > 0) {
            sendTerminalData('\x1b' + data);
            altSticky = false;
            updateModifierUI();
            return;
          }
          if (shiftSticky && data.length > 0) {
            if (data === '\t') {
              sendTerminalData('\x1b[Z');
              shiftSticky = false;
              updateModifierUI();
              return;
            }
            sendShiftChar(data[0]);
            if (data.length > 1) {
              sendTerminalData(data.slice(1));
            }
            return;
          }
          if (tab.socket && tab.socket.readyState === WebSocket.OPEN) {
            tab.socket.send(new TextEncoder().encode(data));
          }
        });
      }
    }

    function connectTabWebSocket(tab) {
      if (tab.reconnectTimer) clearTimeout(tab.reconnectTimer);
      if (tab.pingTimer) clearInterval(tab.pingTimer);

      const proto = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
      const wsUrl = window.IS_READONLY
        ? `${proto}//${window.location.host}/ws?share=${encodeURIComponent(window.SHARE_TOKEN || '')}&tab=${encodeURIComponent(tab.id)}`
        : `${proto}//${window.location.host}/ws?token=${encodeURIComponent(sessionToken)}&tab=${encodeURIComponent(tab.id)}`;

      tab.socket = new WebSocket(wsUrl);
      tab.socket.binaryType = 'arraybuffer';

      tab.socket.onopen = () => {
        tab.connected = true;
        tab.reconnectAttempts = 0;
        renderTabsList();

        if (tab.id === activeTabId) {
          const connBadge = document.getElementById('conn-badge');
          if (connBadge) {
            connBadge.innerHTML = '<span class="w-1.5 h-1.5 rounded-full bg-emerald-400 animate-pulse"></span> Connected';
            connBadge.className = 'text-[11px] sm:text-xs px-2 py-0.5 rounded-full bg-emerald-500/20 text-emerald-400 font-mono flex items-center gap-1';
          }
          if (tab.fitAddon) tab.fitAddon.fit();
          if (tab.term) tab.term.focus();
          if (!window.IS_READONLY) {
            sendResize(tab);
          }
        }

        tab.pingTimer = setInterval(() => {
          if (tab.socket && tab.socket.readyState === WebSocket.OPEN) {
            tab.socket.send(JSON.stringify({ type: 'ping' }));
          }
        }, 15000);

        if (tab.id === activeTabId) {
          setTimeout(measureLatency, 1000);
          if (!window.IS_READONLY) {
            setTimeout(updateCwd, 500);
          }
        }
      };

      tab.socket.onmessage = (event) => {
        if (typeof event.data === 'string') {
          try {
            const msg = JSON.parse(event.data);
            if (msg.type === 'output') {
              renderTabOutput(tab, msg.data);
            } else if (msg.type === 'session_closed') {
              handleSessionClosed(msg.message || msg.reason || "SSH session closed via 'fire ssh close'");
              return;
            } else if (msg.type === 'tabs_changed') {
              if (typeof syncServerTabs === 'function') {
                syncServerTabs();
              }
            } else if (msg.type === 'pty_resize') {
              if (msg.cols && msg.rows && tab.term) {
                if (!document.hasFocus() || document.visibilityState === 'hidden') {
                  tab.lastSentCols = msg.cols;
                  tab.lastSentRows = msg.rows;
                  if (tab.term.cols !== msg.cols || tab.term.rows !== msg.rows) {
                    tab.term.resize(msg.cols, msg.rows);
                  }
                }
              }
            } else if (msg.type === 'pong') {
              // pong
            } else if (msg.type === 'process_name') {
              if (msg.name && applyServerTabTitle(tab, msg.name)) {
                renderTabsList();
                saveTabsState();
              }
            } else if (msg.type === 'cwd_changed') {
              if (msg.cwd && tab.cwd !== msg.cwd) {
                tab.cwd = msg.cwd;
                clearTabPathCaches(tab.id);
                fetchCwdEntries(tab.id, true);
              }
            } else if (msg.type === 'task_alert') {
              const isBg = tab.id !== activeTabId;
              if (isBg) {
                tab.hasAlert = true;
                renderTabsList();
              }
              triggerTaskAlert(
                isBg ? `[Tab ${tab.index}: ${tab.title}] ${msg.command} finished` : `Fire SSH: ${msg.command} finished`,
                `Completed in ${msg.duration}s`,
                'process'
              );
            } else if (msg.type === 'latency_pong') {
              clientServerLatency = performance.now() - msg.timestamp;
              updateLatencyDisplay();
            } else if (msg.type === 'latency_terminal_result') {
              serverTerminalLatency = msg.latency;
              updateLatencyDisplay();
            } else if (msg.type === 'title_update') {
              applySessionTitle(msg.title);
            }
          } catch(e) {
            renderTabOutput(tab, event.data);
          }
        } else {
          const uint8 = new Uint8Array(event.data);
          renderTabOutput(tab, uint8);
        }
      };

      tab.socket.onclose = (event) => {
        if (tab.isClosed || !tabs[tab.id]) {
          return;
        }

        tab.connected = false;
        renderTabsList();

        if (sessionClosed) {
          return;
        }

        if (event && event.reason === 'Process exited') {
          if (Object.keys(tabs).length > 1) {
            closeTab(tab.id);
            showToast(`Tab ${tab.index || ''} closed (shell exited)`);
            return;
          } else {
            handleSessionClosed(event.reason);
            return;
          }
        }

        if (event && (event.code === 1000 || event.code === 1001) && event.reason && (event.reason.includes('closed') || event.reason.includes('fire ssh'))) {
          handleSessionClosed(event.reason);
          return;
        }

        if (tab.id === activeTabId) {
          const connBadge = document.getElementById('conn-badge');
          if (connBadge) {
            connBadge.innerHTML = '<span class="w-1.5 h-1.5 rounded-full bg-amber-400 animate-ping"></span> Reconnecting...';
            connBadge.className = 'text-[11px] sm:text-xs px-2 py-0.5 rounded-full bg-amber-500/20 text-amber-400 font-mono flex items-center gap-1';
          }
        }

        tab.reconnectAttempts = (tab.reconnectAttempts || 0) + 1;

        if (tab.reconnectAttempts >= 3) {
          fetch('/api/status')
            .then(res => {
              if (!res.ok) throw new Error('status ' + res.status);
            })
            .catch(() => {
              handleSessionClosed("SSH session closed or server unreachable (fire ssh close).");
            });
        }

        if (tab.reconnectAttempts >= 8) {
          handleSessionClosed("Server disconnected. The session was closed or is unreachable.");
          return;
        }

        tab.reconnectTimer = setTimeout(() => {
          if (!sessionClosed && !tab.isClosed && tabs[tab.id] && !document.getElementById('terminal-view').classList.contains('hidden')) {
            connectTabWebSocket(tab);
          }
        }, 1500);
      };

      tab.socket.onerror = (err) => {
        console.error('WebSocket Error:', err);
      };
    }

    // ==================== ASCIINEMA SESSION RECORDER ====================
    let isRecordingSession = false;
    let recordingStartTime = 0;
    let recordedEvents = [];

    function toggleSessionRecording() {
      if (!isRecordingSession) {
        startSessionRecording();
      } else {
        stopSessionRecording();
      }
    }

    function startSessionRecording() {
      const cur = getActiveTab();
      isRecordingSession = true;
      recordingStartTime = performance.now();
      const cols = cur && cur.term ? cur.term.cols : 80;
      const rows = cur && cur.term ? cur.term.rows : 24;

      // Asciinema v2 header
      const header = {
        version: 2,
        width: cols,
        height: rows,
        timestamp: Math.floor(Date.now() / 1000),
        title: "Fire PM Session Recording",
        env: { "TERM": "xterm-256color", "SHELL": "/bin/bash" }
      };
      recordedEvents = [JSON.stringify(header)];

      const btn = document.getElementById('record-btn');
      const dot = document.getElementById('record-dot');
      const text = document.getElementById('record-text');
      if (btn) btn.classList.add('bg-rose-950/80', 'border', 'border-rose-500/50', 'text-rose-200');
      if (dot) dot.classList.add('animate-ping');
      if (text) text.textContent = 'Recording...';
      showToast('Recording started (Asciinema .cast format)');
    }

    function stopSessionRecording() {
      if (!isRecordingSession) return;
      isRecordingSession = false;

      const btn = document.getElementById('record-btn');
      const dot = document.getElementById('record-dot');
      const text = document.getElementById('record-text');
      if (btn) btn.classList.remove('bg-rose-950/80', 'border', 'border-rose-500/50', 'text-rose-200');
      if (dot) dot.classList.remove('animate-ping');
      if (text) text.textContent = 'Rec';

      if (recordedEvents.length <= 1) {
        showToast('No terminal output recorded.');
        return;
      }

      const content = recordedEvents.join('\n') + '\n';
      const blob = new Blob([content], { type: 'application/x-asciicast' });
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      const ts = new Date().toISOString().replace(/[:.]/g, '-');
      a.href = url;
      a.download = `fire-pm-session-${ts}.cast`;
      document.body.appendChild(a);
      a.click();
      document.body.removeChild(a);
      URL.revokeObjectURL(url);
      showToast('Recording saved as .cast file!');
    }

    function recordTerminalOutputChunk(data) {
      if (!isRecordingSession) return;
      const timeOffset = Math.max(0, (performance.now() - recordingStartTime) / 1000);
      let textChunk = '';
      if (typeof data === 'string') {
        textChunk = data;
      } else if (data instanceof Uint8Array || data instanceof ArrayBuffer) {
        try {
          textChunk = new TextDecoder('utf-8').decode(data);
        } catch(e) {
          textChunk = String.fromCharCode.apply(null, new Uint8Array(data));
        }
      }
      if (textChunk) {
        recordedEvents.push(JSON.stringify([parseFloat(timeOffset.toFixed(4)), 'o', textChunk]));
      }
    }

    function renderTabOutput(tab, data) {
      if (tab && tab.term) {
        tab.term.write(data);
        recordTerminalOutputChunk(data);
        if (typeof detectImageOutputInChunk === 'function') {
          detectImageOutputInChunk(tab, data);
        }
      }
    }

    function sendResize(tab) {
      if (window.IS_READONLY) return;
      if (document.visibilityState === 'hidden') return;
      if (!tab || !tab.socket || tab.socket.readyState !== WebSocket.OPEN || !tab.term) return;
      if (splitMode === 'none' && activeTabId !== tab.id) return;

      if (tab.lastSentCols === tab.term.cols && tab.lastSentRows === tab.term.rows) return;
      tab.lastSentCols = tab.term.cols;
      tab.lastSentRows = tab.term.rows;

      tab.socket.send(JSON.stringify({ type: 'resize', cols: tab.term.cols, rows: tab.term.rows }));
    }

    function termFit() {
      const cur = getActiveTab();
      if (cur && cur.fitAddon && cur.term) {
        cur.fitAddon.fit();
        sendResize(cur);
      }
    }

    // Terminal Selection Quick Actions & Zero-Latency Command Runner
    let currentSelectedText = '';
    let selMenuHideTimer = null;
    let quickExecAbortController = null;
    let currentQuickExecId = '';

    function showTerminalSelectionMenu(x, y, text) {
      clearTimeout(selMenuHideTimer);
      const menu = document.getElementById('terminal-selection-menu');
      if (!menu || !text) return;
      currentSelectedText = text;

      const menuWidth = 230;
      const menuHeight = 36;
      let posX = Math.max(10, Math.min(x - menuWidth / 2, window.innerWidth - menuWidth - 10));
      let posY = y - menuHeight - 10;
      if (posY < 10) {
        posY = y + 18;
      }
      menu.style.left = `${posX}px`;
      menu.style.top = `${posY}px`;
      menu.classList.remove('hidden');
    }

    function hideTerminalSelectionMenu() {
      selMenuHideTimer = setTimeout(() => {
        const menu = document.getElementById('terminal-selection-menu');
        if (menu) menu.classList.add('hidden');
      }, 100);
    }

    function handleTerminalMouseUp(e) {
      setTimeout(() => {
        const cur = getActiveTab();
        if (cur && cur.term && cur.term.hasSelection()) {
          const text = cur.term.getSelection().trim();
          if (text.length > 0) {
            currentSelectedText = text;
            showTerminalSelectionMenu(e.clientX, e.clientY, text);
            return;
          }
        }
        hideTerminalSelectionMenu();
      }, 15);
    }

    function runSelectionCommand() {
      const text = currentSelectedText;
      hideTerminalSelectionMenu();
      if (!text) return;
      openQuickExecModal(text);
    }

    function copySelectionText() {
      const text = currentSelectedText;
      hideTerminalSelectionMenu();
      if (!text) return;
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(text).then(() => {
          showToast('Copied to clipboard');
        }).catch(() => {
          fallbackCopyText(text);
          showToast('Copied to clipboard');
        });
      } else {
        fallbackCopyText(text);
        showToast('Copied to clipboard');
      }
    }

    function openQuickExecModal(initialCmd = '') {
      const modal = document.getElementById('quick-exec-modal');
      const input = document.getElementById('quick-exec-input');
      const cwdEl = document.getElementById('quick-exec-cwd');
      if (modal) modal.classList.remove('hidden');

      const curTab = getActiveTab();
      const cwd = curTab ? (curTab.cwd || '/root') : '/root';
      if (cwdEl) cwdEl.textContent = cwd;

      if (input) {
        input.value = initialCmd;
        input.focus();
      }

      if (initialCmd) {
        executeQuickCommand(initialCmd);
      }
    }

    function closeQuickExecModal() {
      const modal = document.getElementById('quick-exec-modal');
      if (modal) modal.classList.add('hidden');
      killQuickExec();
    }

    function rerunQuickExec() {
      const input = document.getElementById('quick-exec-input');
      if (input && input.value.trim()) {
        executeQuickCommand(input.value.trim());
      }
    }

    async function executeQuickCommand(cmd) {
      if (!cmd) return;
      killQuickExec();

      const output = document.getElementById('quick-exec-output');
      const badge = document.getElementById('quick-exec-badge');
      const killBtn = document.getElementById('quick-exec-kill-btn');
      const spinner = document.getElementById('quick-exec-spinner');
      const curTab = getActiveTab();
      const tabId = curTab ? curTab.id : (activeTabId || 'default');

      if (output) output.textContent = '';
      if (spinner) spinner.classList.remove('hidden');
      if (killBtn) killBtn.classList.remove('hidden');
      if (badge) {
        badge.textContent = 'Running...';
        badge.className = 'px-2 py-0.5 rounded-full text-[10px] font-mono font-medium bg-amber-500/20 text-amber-300 border border-amber-500/30';
      }

      quickExecAbortController = new AbortController();
      currentQuickExecId = 'exec_' + Date.now() + '_' + Math.random().toString(36).substring(2, 7);

      try {
        const tokenParam = sessionToken ? `?token=${encodeURIComponent(sessionToken)}` : '';
        const res = await fetch(`/api/quick-exec${tokenParam}`, {
          method: 'POST',
          headers: {
            'Content-Type': 'application/json',
            ...(sessionToken ? { 'X-Auth-Token': sessionToken } : {})
          },
          body: JSON.stringify({
            command: cmd,
            tab: tabId,
            id: currentQuickExecId
          }),
          signal: quickExecAbortController.signal
        });

        if (!res.ok) {
          const errText = await res.text();
          let msg = errText;
          try { const j = JSON.parse(errText); if (j.error) msg = j.error; } catch(e) {}
          if (output) output.textContent = `[Error ${res.status}: ${msg}]\n`;
          if (badge) {
            badge.textContent = 'Failed';
            badge.className = 'px-2 py-0.5 rounded-full text-[10px] font-mono font-medium bg-red-500/20 text-red-300 border border-red-500/30';
          }
          return;
        }

        const reader = res.body.getReader();
        const decoder = new TextDecoder('utf-8');
        const viewport = document.getElementById('quick-exec-viewport');

        while (true) {
          const { done, value } = await reader.read();
          if (done) break;
          const text = decoder.decode(value, { stream: true });
          if (output) {
            output.textContent += text;
            if (viewport) viewport.scrollTop = viewport.scrollHeight;
          }
        }

        if (badge) {
          badge.textContent = 'Completed';
          badge.className = 'px-2 py-0.5 rounded-full text-[10px] font-mono font-medium bg-emerald-500/20 text-emerald-300 border border-emerald-500/30';
        }
      } catch (err) {
        if (err.name === 'AbortError') {
          if (output) output.textContent += '\n[Execution stopped by user]\n';
          if (badge) {
            badge.textContent = 'Stopped';
            badge.className = 'px-2 py-0.5 rounded-full text-[10px] font-mono font-medium bg-slate-500/20 text-slate-300 border border-slate-500/30';
          }
        } else {
          if (output) output.textContent += `\n[Error: ${err.message}]\n`;
          if (badge) {
            badge.textContent = 'Error';
            badge.className = 'px-2 py-0.5 rounded-full text-[10px] font-mono font-medium bg-red-500/20 text-red-300 border border-red-500/30';
          }
        }
      } finally {
        if (spinner) spinner.classList.add('hidden');
        if (killBtn) killBtn.classList.add('hidden');
        quickExecAbortController = null;
      }
    }

    function killQuickExec() {
      if (quickExecAbortController) {
        quickExecAbortController.abort();
        quickExecAbortController = null;
      }
      if (currentQuickExecId) {
        const tokenParam = sessionToken ? `?token=${encodeURIComponent(sessionToken)}` : '';
        fetch(`/api/quick-exec/kill${tokenParam}`, {
          method: 'POST',
          headers: {
            'Content-Type': 'application/json',
            ...(sessionToken ? { 'X-Auth-Token': sessionToken } : {})
          },
          body: JSON.stringify({ id: currentQuickExecId })
        }).catch(() => {});
        currentQuickExecId = '';
      }
    }

    function copyQuickExecOutput() {
      const output = document.getElementById('quick-exec-output');
      if (!output || !output.textContent) return;
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(output.textContent).then(() => {
          showToast('Output copied to clipboard');
        }).catch(() => fallbackCopyText(output.textContent));
      } else {
        fallbackCopyText(output.textContent);
        showToast('Output copied to clipboard');
      }
    }

    function initGlobalShortcuts() {
      if (typeof setupImageViewerInteractions === 'function') {
        setupImageViewerInteractions();
      }
      window.addEventListener('resize', () => updateViewportLayout());

      if (window.visualViewport) {
        window.visualViewport.addEventListener('resize', () => updateViewportLayout());
        window.visualViewport.addEventListener('scroll', () => updateViewportLayout());
      }

      window.addEventListener('orientationchange', () => {
        setTimeout(() => updateViewportLayout(), 200);
      });

      document.addEventListener('visibilitychange', () => {
        if (document.visibilityState === 'visible' && !window.IS_READONLY) {
          if (typeof syncServerTabs === 'function') {
            syncServerTabs();
          }
          const cur = getActiveTab();
          if (cur && cur.fitAddon && cur.term) {
            cur.fitAddon.fit();
            cur.lastSentCols = null;
            cur.lastSentRows = null;
            sendResize(cur);
          }
        }
      });

      window.addEventListener('focus', () => {
        if (!window.IS_READONLY) {
          const cur = getActiveTab();
          if (cur && cur.fitAddon && cur.term) {
            cur.fitAddon.fit();
            cur.lastSentCols = null;
            cur.lastSentRows = null;
            sendResize(cur);
          }
        }
      });

      // Terminal Selection Quick Actions
      const termContainer = document.getElementById('terminal-container');
      if (termContainer) {
        termContainer.addEventListener('mouseup', handleTerminalMouseUp);
      }
      document.addEventListener('mousedown', (e) => {
        const selMenu = document.getElementById('terminal-selection-menu');
        if (selMenu && !selMenu.classList.contains('hidden') && !selMenu.contains(e.target)) {
          hideTerminalSelectionMenu();
        }
      });

      // Dismiss mobile actions menu when tapping outside
      document.addEventListener('click', (e) => {
        const m = document.getElementById('mobile-actions-menu');
        const btn = document.getElementById('mobile-actions-btn');
        if (m && !m.classList.contains('hidden') && btn && !btn.contains(e.target) && !m.contains(e.target)) {
          m.classList.add('hidden');
        }
      });

      document.addEventListener('copy', (e) => {
        const active = document.activeElement;
        if (active && active.closest && active.closest('#floating-terminal-panel')) {
          if (floatingTerm && floatingTerm.hasSelection()) {
            const fText = floatingTerm.getSelection();
            if (fText && e.clipboardData) {
              e.clipboardData.setData('text/plain', fText);
              e.preventDefault();
              showToast('Copied to clipboard');
            }
          }
          return;
        }
        if (active && (active.tagName === 'INPUT' || (active.tagName === 'TEXTAREA' && !active.classList.contains('xterm-helper-textarea')))) {
          return;
        }
        const cur = getActiveTab();
        if (cur && cur.term && cur.term.hasSelection()) {
          const text = cur.term.getSelection();
          if (text && e.clipboardData) {
            e.clipboardData.setData('text/plain', text);
            e.preventDefault();
            showToast('Copied to clipboard');
          }
        }
      });

      document.addEventListener('paste', (e) => {
        if (window.IS_READONLY) return;
        const active = document.activeElement;
        if (active && (active.tagName === 'INPUT' || (active.tagName === 'TEXTAREA' && !active.classList.contains('xterm-helper-textarea')))) {
          return;
        }
        if (e.defaultPrevented) return;
        const text = e.clipboardData ? e.clipboardData.getData('text/plain') : '';
        if (text) {
          e.preventDefault();
          insertPastedText(text);
          showToast('Pasted');
        }
      });

      document.addEventListener('click', (e) => {
        const menu = document.getElementById('term-context-menu');
        if (menu && !menu.contains(e.target)) {
          hideContextMenu();
        }
      });

      document.addEventListener('keydown', (e) => {
        if ((e.ctrlKey || e.metaKey) && !e.altKey && !e.shiftKey && (e.key === 'x' || e.key === 'X')) {
          const floatPanel = document.getElementById('floating-terminal-panel');
          if (floatPanel && !floatPanel.classList.contains('hidden') && floatPanel.contains(document.activeElement)) {
            // Let floating terminal handle Ctrl+X
          } else {
            const imgModal = document.getElementById('image-preview-modal');
            const fileModal = document.getElementById('file-content-modal');
            if ((imgModal && !imgModal.classList.contains('hidden')) ||
                (fileModal && !fileModal.classList.contains('hidden'))) {
              e.preventDefault();
              e.stopPropagation();
              if (typeof isModalEditing !== 'undefined' && isModalEditing) {
                cancelFileModalEditor();
              } else if (typeof navigateModalBack === 'function') {
                navigateModalBack();
              }
              return;
            }
          }
        }
        if (e.key === 'Escape') {
          hideContextMenu();
          hideTerminalSelectionMenu();
          const termSearch = document.getElementById('term-search-bar');
          if (termSearch && !termSearch.classList.contains('hidden')) {
            e.preventDefault();
            closeTerminalSearch();
            return;
          }
          const quickModal = document.getElementById('quick-exec-modal');
          if (quickModal && !quickModal.classList.contains('hidden')) {
            e.preventDefault();
            closeQuickExecModal();
            return;
          }
        }

        const openFileModal = document.getElementById('file-content-modal');
        if (openFileModal && !openFileModal.classList.contains('hidden')) {
          return;
        }

        // Ctrl+Shift+F: Find in terminal output
        if ((e.ctrlKey || e.metaKey) && e.shiftKey && (e.key === 'f' || e.key === 'F')) {
          e.preventDefault();
          toggleTerminalSearch();
          return;
        }

        // Alt+T or Ctrl+Shift+T: New Tab
        if ((e.altKey && (e.key === 't' || e.key === 'T')) ||
            (e.ctrlKey && e.shiftKey && (e.key === 't' || e.key === 'T'))) {
          if (window.IS_READONLY) return;
          e.preventDefault();
          createNewTab();
          return;
        }

        // Alt+W: Close current tab
        if (e.altKey && (e.key === 'w' || e.key === 'W')) {
          if (window.IS_READONLY) return;
          e.preventDefault();
          closeCurrentTab();
          return;
        }

        // Alt+V: Toggle Vertical Side-by-Side Split
        if (e.altKey && (e.key === 'v' || e.key === 'V')) {
          e.preventDefault();
          setSplitMode(splitMode === 'vertical' ? 'none' : 'vertical');
          return;
        }

        // Alt+H: Toggle Horizontal Top-Bottom Split
        if (e.altKey && (e.key === 'h' || e.key === 'H')) {
          e.preventDefault();
          setSplitMode(splitMode === 'horizontal' ? 'none' : 'horizontal');
          return;
        }

        // Alt+3: Toggle Triple Split (1 Left / 2 Right)
        if (e.altKey && e.key === '3') {
          e.preventDefault();
          setSplitMode(splitMode === 'triple-left' ? 'none' : 'triple-left');
          return;
        }

        // Alt+C: Toggle 3 Columns
        if (e.altKey && (e.key === 'c' || e.key === 'C')) {
          e.preventDefault();
          setSplitMode(splitMode === 'triple-col' ? 'none' : 'triple-col');
          return;
        }

        // Alt+G: Toggle 2x2 Quad Grid
        if (e.altKey && (e.key === 'g' || e.key === 'G')) {
          e.preventDefault();
          setSplitMode(splitMode === 'grid' ? 'none' : 'grid');
          return;
        }

        // Alt+S: Single mode (unsplit)
        if (e.altKey && (e.key === 's' || e.key === 'S')) {
          e.preventDefault();
          setSplitMode('none');
          return;
        }

        // Alt+O: Cycle focus between split panes
        if (e.altKey && (e.key === 'o' || e.key === 'O')) {
          e.preventDefault();
          cycleSplitFocus();
          return;
        }

        // Alt+1 .. Alt+9: Switch to tab
        if (e.altKey && e.key >= '1' && e.key <= '9') {
          e.preventDefault();
          const targetIdx = parseInt(e.key, 10) - 1;
          const tabKeys = Object.keys(tabs);
          if (targetIdx < tabKeys.length) {
            switchTab(tabKeys[targetIdx]);
          }
          return;
        }

        // Alt+Left / Alt+Right: Cycle tabs
        if (e.altKey && (e.key === 'ArrowLeft' || e.key === 'ArrowRight')) {
          e.preventDefault();
          const tabKeys = Object.keys(tabs);
          if (tabKeys.length > 1) {
            const curIdx = tabKeys.indexOf(activeTabId);
            if (e.key === 'ArrowLeft') {
              const prev = (curIdx - 1 + tabKeys.length) % tabKeys.length;
              switchTab(tabKeys[prev]);
            } else {
              const next = (curIdx + 1) % tabKeys.length;
              switchTab(tabKeys[next]);
            }
          }
          return;
        }

        // Ctrl+Shift+Left / Ctrl+Shift+Right or Ctrl+Shift+PageUp / PageDown: Move / Reorder active tab
        if ((e.ctrlKey || e.metaKey) && e.shiftKey && (e.key === 'ArrowLeft' || e.key === 'ArrowRight' || e.key === 'PageUp' || e.key === 'PageDown' || e.key === 'Left' || e.key === 'Right')) {
          e.preventDefault();
          if (activeTabId) {
            const isLeft = (e.key === 'ArrowLeft' || e.key === 'Left' || e.key === 'PageUp');
            moveTab(activeTabId, isLeft ? -1 : 1);
          }
          return;
        }
      });
    }

    let isLoggingOut = false;
    window.addEventListener('beforeunload', (e) => {
      if (!isLoggingOut) {
        const cur = getActiveTab();
        if (cur && cur.socket && cur.socket.readyState === WebSocket.OPEN) {
          e.preventDefault();
          e.returnValue = '';
        }
      }
    });

    async function handleLogout() {
      isLoggingOut = true;
      try {
        localStorage.removeItem('fire_ssh_open_tabs');
        localStorage.removeItem('fire_ssh_active_tab');
      } catch (e) {}
      Object.keys(tabs).forEach(id => {
        const t = tabs[id];
        if (t.pingTimer) clearInterval(t.pingTimer);
        if (t.reconnectTimer) clearTimeout(t.reconnectTimer);
        if (t.socket) {
          try { t.socket.close(); } catch(e) {}
        }
      });
      if (latencyInterval) { clearInterval(latencyInterval); latencyInterval = null; }
      await fetch('/api/logout', { method: 'POST' });
      window.location.reload();
    }

    let sessionClosed = false;

    function handleSessionClosed(message) {
      if (sessionClosed) return;
      sessionClosed = true;

      Object.values(tabs).forEach(t => {
        if (t.reconnectTimer) {
          clearTimeout(t.reconnectTimer);
          t.reconnectTimer = null;
        }
        if (t.pingTimer) {
          clearInterval(t.pingTimer);
          t.pingTimer = null;
        }
        if (t.socket) {
          try { t.socket.close(); } catch(e) {}
        }
        if (t.term) {
          t.term.write('\r\n\x1b[33m[Fire SSH] ' + (message || "Session closed via 'fire ssh close'") + '\x1b[0m\r\n');
        }
      });

      const connBadge = document.getElementById('conn-badge');
      if (connBadge) {
        connBadge.innerHTML = '<span class="w-1.5 h-1.5 rounded-full bg-rose-500"></span> Closed';
        connBadge.className = 'text-[11px] sm:text-xs px-2 py-0.5 rounded-full bg-rose-500/20 text-rose-400 border border-rose-500/30 font-mono flex items-center gap-1';
      }

      const modal = document.getElementById('session-closed-modal');
      const msgEl = document.getElementById('session-closed-msg');
      if (msgEl && message) {
        msgEl.textContent = message;
      }
      if (modal) {
        modal.classList.remove('hidden');
      }
    }

    function handleSessionClosedReload() {
      try {
        localStorage.removeItem('fire_ssh_open_tabs');
        localStorage.removeItem('fire_ssh_active_tab');
      } catch (e) {}
      window.location.reload();
    }

    function toggleLatencyPanel() {
      const panel = document.getElementById('latency-panel');
      const isHidden = panel.classList.contains('hidden');
      panel.classList.toggle('hidden');
      if (isHidden) {
        measureLatency();
        latencyInterval = setInterval(measureLatency, 3000);
      } else {
        if (latencyInterval) { clearInterval(latencyInterval); latencyInterval = null; }
      }
      if (term) term.focus();
    }

    function measureLatency() {
      if (!socket || socket.readyState !== WebSocket.OPEN) return;
      latencyPingSent = performance.now();
      socket.send(JSON.stringify({ type: 'latency_ping', timestamp: latencyPingSent }));
      socket.send(JSON.stringify({ type: 'latency_terminal' }));
    }

    function updateLatencyDisplay() {
      const csEl = document.getElementById('latency-cs');
      const stEl = document.getElementById('latency-st');
      const csDot = document.getElementById('latency-cs-dot');
      const stDot = document.getElementById('latency-st-dot');
      const badge = document.getElementById('latency-badge');
      const wifiIcon = document.getElementById('wifi-icon');

      if (clientServerLatency >= 0) {
        const ms = Math.round(clientServerLatency);
        csEl.textContent = ms + ' ms';
        csDot.className = 'w-1.5 h-1.5 rounded-full shrink-0 ' + latencyDotColor(clientServerLatency);
        badge.textContent = ms + 'ms';
        badge.classList.remove('hidden');
        const mobLat = document.getElementById('mobile-latency-val');
        if (mobLat) mobLat.textContent = ms + 'ms';
      }
      if (serverTerminalLatency >= 0) {
        stEl.textContent = serverTerminalLatency < 1 ? '<1 ms' : Math.round(serverTerminalLatency) + ' ms';
        stDot.className = 'w-1.5 h-1.5 rounded-full shrink-0 ' + latencyDotColor(serverTerminalLatency);
      }

      const lat = clientServerLatency >= 0 ? clientServerLatency : 999;
      wifiIcon.style.color = lat < 80 ? '#4ade80' : lat < 200 ? '#fbbf24' : '#f87171';
    }

    function latencyDotColor(ms) {
      if (ms < 80) return 'bg-emerald-400';
      if (ms < 200) return 'bg-amber-400';
      return 'bg-red-400';
    }

    document.addEventListener('click', (e) => {
      const panel = document.getElementById('latency-panel');
      const btn = document.getElementById('network-btn');
      if (panel && btn && !panel.contains(e.target) && !btn.contains(e.target)) {
        panel.classList.add('hidden');
        if (latencyInterval) { clearInterval(latencyInterval); latencyInterval = null; }
      }
    });

    function initMobileKeysListScrolling() {
      const list = document.getElementById('mobile-keys-list');
      if (!list) return;

      list.addEventListener('wheel', (e) => {
        if (Math.abs(e.deltaY) > Math.abs(e.deltaX)) {
          list.scrollLeft += e.deltaY;
          e.preventDefault();
        }
      }, { passive: false });

      let isDown = false;
      let startX = 0;
      let scrollStart = 0;

      list.addEventListener('mousedown', (e) => {
        isDown = true;
        isListMouseDragging = false;
        startX = e.pageX - list.offsetLeft;
        scrollStart = list.scrollLeft;
      });

      window.addEventListener('mouseup', () => {
        if (isDown) {
          isDown = false;
          setTimeout(() => { isListMouseDragging = false; }, 50);
        }
      });

      list.addEventListener('mousemove', (e) => {
        if (!isDown) return;
        const x = e.pageX - list.offsetLeft;
        const dist = x - startX;
        if (Math.abs(dist) > 5) {
          isListMouseDragging = true;
          list.scrollLeft = scrollStart - dist;
        }
      });
    }

    initMobileKeysListScrolling();
    applySessionTitle();
    checkAuth();
  </script>
</body>
</html>
"""

# ==================== HTTP & WEBSOCKET SERVER ====================

class ThreadedHTTPServer(ThreadingMixIn, HTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 128

    def server_bind(self):
        super().server_bind()
        try:
            self.socket.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except Exception:
            pass

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.plain_password = None
        self.salt_hex = None
        self.hash_hex = None
        self.target_shell = '/bin/bash'
        self.rate_limiter = RateLimiter()
        self.sessions = SessionManager()
        self.terminals = TerminalSessionManager()
        self.shares = ShareTokenManager()
        self.quick_procs = {}
        self.quick_procs_lock = threading.Lock()


class FireSSHServerHandler(BaseHTTPRequestHandler):
    def get_client_ip(self) -> str:
        client_ip = self.client_address[0]
        # Only trust reverse-proxy headers if connection originated from local loopback
        if client_ip in ('127.0.0.1', '::1', 'localhost') or client_ip.startswith('127.'):
            forwarded = self.headers.get('CF-Connecting-IP') or self.headers.get('X-Forwarded-For')
            if forwarded:
                return forwarded.split(',')[0].strip()
        return client_ip

    def get_cookie_token(self) -> str:
        cookie_header = self.headers.get('Cookie', '')
        for part in cookie_header.split(';'):
            part = part.strip()
            if part.startswith('fire_ssh_session='):
                return part.split('=', 1)[1]
        return None

    def get_auth_token(self) -> str:
        token = self.get_cookie_token()
        if token:
            return token
        parsed = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(parsed.query)
        if 'token' in q and q['token']:
            return q['token'][0]
        auth_header = self.headers.get('Authorization', '')
        if auth_header.startswith('Bearer '):
            return auth_header[7:].strip()
        if 'X-Session-Token' in self.headers:
            return self.headers.get('X-Session-Token')
        return None

    def is_authenticated(self) -> bool:
        token = self.get_auth_token()
        if token and self.server.sessions.is_valid(token, self.get_client_ip()):
            return True
        return False

    def _read_content_length(self, max_bytes: int = 1024 * 1024):
        raw = self.headers.get('Content-Length', '0')
        try:
            content_len = int(raw)
        except (ValueError, TypeError):
            self.send_json({"success": False, "error": "Invalid Content-Length header"}, status=400)
            return None, False
        if content_len < 0:
            self.send_json({"success": False, "error": "Negative Content-Length header"}, status=400)
            return None, False
        if content_len > max_bytes:
            self.send_json({
                "success": False,
                "error": f"Payload exceeds maximum allowed size ({max_bytes // (1024 * 1024) or 1} MB)"
            }, status=413)
            return None, False
        return content_len, True

    def _stream_multipart_uploads(self, content_type: str, content_len: int, target_dir: str) -> list:
        import email.message
        import email.parser

        ct_msg = email.message.Message()
        ct_msg['content-type'] = content_type
        boundary = ct_msg.get_param('boundary')
        if isinstance(boundary, tuple):
            boundary = boundary[2]
        if not boundary:
            raise ValueError("Missing multipart boundary")

        delim = b"--" + str(boundary).strip().encode('latin-1', errors='ignore')
        next_delim = b"\r\n" + delim
        keep_len = len(next_delim)
        remaining = content_len
        buf = b""
        saved_files = []

        def fill_buf(min_bytes: int):
            nonlocal remaining, buf
            while len(buf) < min_bytes and remaining > 0:
                chunk = self.rfile.read(min(remaining, 65536))
                if not chunk:
                    remaining = 0
                    break
                remaining -= len(chunk)
                buf += chunk

        # Locate opening boundary
        while True:
            idx = buf.find(delim)
            if idx != -1:
                buf = buf[idx + len(delim):]
                break
            if remaining == 0:
                return saved_files
            if len(buf) > len(delim):
                buf = buf[-len(delim):]
            prev_len = len(buf)
            fill_buf(prev_len + 65536)
            if len(buf) == prev_len:
                return saved_files

        while True:
            fill_buf(2)
            if buf.startswith(b"--"):
                break
            if buf.startswith(b"\r\n"):
                buf = buf[2:]
            elif buf.startswith(b"\n"):
                buf = buf[1:]
            else:
                break

            # Read part headers up to \r\n\r\n (bounded to 64 KB)
            while b"\r\n\r\n" not in buf and len(buf) < 65536 and remaining > 0:
                fill_buf(len(buf) + 8192)
            hdr_end = buf.find(b"\r\n\r\n")
            if hdr_end == -1:
                raise ValueError("Malformed multipart part headers")
            hdr_bytes = buf[:hdr_end]
            buf = buf[hdr_end + 4:]

            part_hdrs = email.parser.BytesParser().parsebytes(hdr_bytes + b"\r\n\r\n")
            raw_fname = part_hdrs.get_filename()
            safe_fname = ""
            if raw_fname:
                candidate = os.path.basename(raw_fname).strip()
                if candidate and candidate not in ('.', '..'):
                    safe_fname = candidate

            tmp_path = None
            tmp_fp = None
            bytes_written = 0
            try:
                if safe_fname:
                    fd, tmp_path = tempfile.mkstemp(prefix=".upload-", dir=target_dir)
                    tmp_fp = os.fdopen(fd, 'wb')

                while True:
                    fill_buf(keep_len + 2)
                    d_idx = buf.find(next_delim)
                    if d_idx != -1:
                        tail = buf[:d_idx]
                        if tmp_fp is not None:
                            tmp_fp.write(tail)
                        bytes_written += len(tail)
                        buf = buf[d_idx + len(next_delim):]
                        break
                    if remaining == 0:
                        raise ValueError("Truncated multipart upload stream")
                    safe_flush = max(0, len(buf) - keep_len)
                    if safe_flush > 0:
                        if tmp_fp is not None:
                            tmp_fp.write(buf[:safe_flush])
                        bytes_written += safe_flush
                        buf = buf[safe_flush:]
                    else:
                        fill_buf(len(buf) + 65536)

                if tmp_fp is not None:
                    tmp_fp.close()
                    tmp_fp = None
                    final_path = os.path.join(target_dir, safe_fname)
                    os.replace(tmp_path, final_path)
                    tmp_path = None
                    saved_files.append({"filename": safe_fname, "path": final_path, "bytes": bytes_written})
            finally:
                if tmp_fp is not None:
                    try:
                        tmp_fp.close()
                    except Exception:
                        pass
                if tmp_path and os.path.exists(tmp_path):
                    try:
                        os.remove(tmp_path)
                    except Exception:
                        pass

        return saved_files

    def do_HEAD(self):
        parsed = urllib.parse.urlparse(self.path)
        norm_path = parsed.path.rstrip('/') or '/'
        if norm_path in ('/api/download', '/api/preview', '/api/view', '/api/stat', '/api/db/tables'):
            if not self.is_authenticated():
                self.send_response(401)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                return
            token = self.get_auth_token()
            query = urllib.parse.parse_qs(parsed.query)
            tab_id = query.get('tab', [None])[0]
            session = self.server.terminals.get(token, tab_id)
            cwd = session.get_cwd() if session else os.environ.get("HOME", "/root")
            file_param = query.get('file', [None])[0] or query.get('path', [None])[0]
            if not file_param:
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                return
            target_path = resolve_fs_path(cwd, file_param)

            if norm_path == '/api/stat':
                self.send_response(200 if os.path.exists(target_path) else 404)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                return

            if not os.path.exists(target_path):
                self.send_response(404)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                return

            if os.path.isdir(target_path):
                # Folders are automatically packaged and served as .zip archives
                folder_name = os.path.basename(target_path.rstrip(os.sep)) or "archive"
                clean_name = folder_name.replace('"', '\\"')
                safe_name = urllib.parse.quote(f"{folder_name}.zip")
                self.send_response(200)
                self.send_header("Content-Type", "application/zip")
                self.send_header("Access-Control-Expose-Headers", "Content-Disposition")
                self.send_header("Content-Disposition", f'attachment; filename="{clean_name}.zip"; filename*=UTF-8\'\'{safe_name}')
                self.end_headers()
                return

            if not os.path.isfile(target_path):
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                return

            try:
                file_size = os.path.getsize(target_path)
                content_type = mimetypes.guess_type(target_path)[0] or "application/octet-stream"
                filename = os.path.basename(target_path)
                clean_name = filename.replace('"', '\\"')
                safe_name = urllib.parse.quote(filename)
                disposition_type = "inline" if (norm_path in ('/api/preview', '/api/view') or query.get('inline', ['0'])[0] in ('1', 'true', 'yes')) else "attachment"
                is_raw = query.get('raw', ['0'])[0] in ('1', 'true', 'yes')
                has_slice_opt = any(
                    query.get(k, [None])[0] is not None
                    for k in ('start_line', 'start', 'end_line', 'end', 'line', 'offset')
                )
                if norm_path == '/api/view' and not is_raw:
                    if not has_slice_opt:
                        if file_size > 5 * 1024 * 1024:
                            self.send_response(413)
                            self.send_header("Content-Type", "application/json")
                            self.end_headers()
                            return
                    ext = (filename.split('.').pop() if '.' in filename else '').lower()
                    BLOCKED_VIEW_EXTS = {'exe', 'bin', 'dll', 'so', 'dylib', 'o', 'a', 'obj', 'pyc', 'pyo', 'class', 'wasm',
                                         'zip', 'tar', 'gz', 'tgz', 'bz2', 'xz', '7z', 'rar', 'zst', 'iso', 'dmg', 'deb', 'rpm', 'apk', 'msi'}
                    if ext in BLOCKED_VIEW_EXTS:
                        self.send_response(415)
                        self.send_header("Content-Type", "application/json")
                        self.end_headers()
                        return
                    if file_size > 0:
                        try:
                            with open(target_path, 'rb') as f:
                                sample = f.read(2048)
                                if b'\x00' in sample or sample.startswith(b'\x7fELF') or sample.startswith(b'MZ') or sample.startswith(b'\xfe\xed\xfa') or sample.startswith(b'\xcf\xfa\xed\xfe'):
                                    self.send_response(415)
                                    self.send_header("Content-Type", "application/json")
                                    self.end_headers()
                                    return
                        except Exception:
                            pass
                if disposition_type == "inline" and not is_raw:
                    if content_type == "application/octet-stream" or content_type.startswith("text/") or content_type in ("application/json", "application/javascript", "application/xml"):
                        content_type = "text/plain; charset=utf-8"
                elif is_raw and content_type == "text/html":
                    content_type = "text/html; charset=utf-8"

                self.send_response(200)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(file_size))
                self.send_header("X-File-Size", str(file_size))
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Access-Control-Expose-Headers", "Content-Disposition, Content-Range, Accept-Ranges, X-File-Size")
                self.send_header("Content-Disposition", f'{disposition_type}; filename="{clean_name}"; filename*=UTF-8\'\'{safe_name}')
                if parsed.path.rstrip('/') == '/api/preview':
                    self.send_header("Cache-Control", "private, max-age=60")
                if is_raw and content_type.startswith("text/html"):
                    self.send_header("Content-Security-Policy", "sandbox allow-scripts allow-forms allow-modals;")
                self.end_headers()
            except Exception:
                self.send_response(500)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
            return

        elif norm_path in ('/', '/index.html'):
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            return
        elif norm_path == '/favicon.ico':
            self.send_response(204)
            self.end_headers()
            return
        elif norm_path == '/health':
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            return
        else:
            self.send_error(404, "Not Found")
            return

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        ip = self.get_client_ip()

        if parsed.path == '/favicon.ico':
            self.send_response(204)
            self.end_headers()
            return

        # WebSocket Upgrade
        if parsed.path == '/ws':
            origin = self.headers.get('Origin')
            if origin:
                origin_host = urllib.parse.urlparse(origin).netloc.lower().split(':')[0]
                host_header = self.headers.get('X-Forwarded-Host') or self.headers.get('Host', '')
                expected_host = host_header.split(':')[0].lower()
                is_loopback_origin = origin_host in ('localhost', '127.0.0.1')
                is_loopback_host = expected_host in ('localhost', '127.0.0.1', '')
                if not (origin_host == expected_host or (is_loopback_origin and is_loopback_host)):
                    self.send_error(403, "Cross-Origin WebSocket Forbidden")
                    return

            query = urllib.parse.parse_qs(parsed.query)
            token = query.get('token', [None])[0] or self.get_cookie_token()
            tab_id = query.get('tab', [None])[0]
            share_token = query.get('share', [None])[0]

            is_readonly = False
            target_token = token

            if share_token:
                share_info = self.server.shares.validate(share_token)
                if not share_info:
                    self.send_error(403, "Invalid or Expired Share Token")
                    return
                is_readonly = True
                target_token = share_info["session_token"]
            else:
                if not self.server.sessions.is_valid(token, ip):
                    self.send_error(401, "Unauthorized")
                    return

            ws_key = self.headers.get('Sec-WebSocket-Key')
            if not ws_key:
                self.send_error(400, "Bad WebSocket Request")
                return

            self.wfile.write(ws_handshake_response(ws_key))
            self.wfile.flush()
            if is_readonly:
                self.handle_readonly_websocket(target_token, share_token=share_token, tab_id=tab_id)
            else:
                self.handle_websocket(target_token, tab_id=tab_id)
            return

        elif parsed.path == '/api/status':
            query = urllib.parse.parse_qs(parsed.query)
            share_token = query.get('share', [None])[0]
            server_title = getattr(self.server, "title", "") or None
            if share_token:
                share_info = self.server.shares.validate(share_token)
                if share_info:
                    self.send_json({"authenticated": True, "readonly": True, "label": share_info.get("label", "Shared Session"), "title": server_title})
                    return
                else:
                    self.send_json({"authenticated": False, "readonly": True, "error": "Expired or invalid share link"}, status=403)
                    return
            auth = self.is_authenticated()
            locked, rem = self.server.rate_limiter.is_locked(ip)
            data = {"authenticated": auth, "locked": locked, "lockout_remaining": rem, "title": server_title}
            if auth:
                token = self.get_auth_token()
                data["tabs"] = self.server.terminals.list_tabs(token)
                data["token"] = token
            self.send_json(data)
            return

        elif parsed.path == '/api/tabs':
            if not self.is_authenticated():
                self.send_error(401, "Unauthorized")
                return
            token = self.get_auth_token()
            tabs = self.server.terminals.list_tabs(token)
            self.send_json({"success": True, "tabs": tabs})
            return

        elif parsed.path == '/api/share/list':
            if not self.is_authenticated():
                self.send_error(401, "Unauthorized")
                return
            token = self.get_auth_token()
            shares = self.server.shares.list_shares(token)
            self.send_json({"success": True, "shares": shares})
            return

        elif parsed.path == '/api/cwd':
            if not self.is_authenticated():
                self.send_json({"success": False, "error": "Unauthorized session"}, status=401)
                return
            token = self.get_auth_token()
            query = urllib.parse.parse_qs(parsed.query)
            tab_id = query.get('tab', [None])[0]
            session = self.server.terminals.get(token, tab_id)
            cwd = session.get_cwd() if session else os.environ.get("HOME", "/root")
            self.send_json({"success": True, "cwd": cwd})
            return

        elif parsed.path == '/api/suggest':
            if not self.is_authenticated():
                self.send_json({"success": False, "error": "Unauthorized session"}, status=401)
                return
            token = self.get_auth_token()
            query = urllib.parse.parse_qs(parsed.query)
            tab_id = query.get('tab', [None])[0]
            session = self.server.terminals.get(token, tab_id)
            cwd = session.get_cwd() if session else os.environ.get("HOME", "/root")

            req_dir = query.get('dir', [None])[0]
            filter_type = query.get('type', ['all'])[0]
            depth_val = query.get('depth', ['1'])[0]
            status_code, payload = compute_dir_suggest(cwd, req_dir=req_dir, filter_type=filter_type, depth_val=depth_val)
            self.send_json(payload, status=status_code)
            return

        elif parsed.path == '/api/stat':
            if not self.is_authenticated():
                self.send_json({"success": False, "error": "Unauthorized session"}, status=401)
                return
            token = self.get_auth_token()
            query = urllib.parse.parse_qs(parsed.query)
            tab_id = query.get('tab', [None])[0]
            session = self.server.terminals.get(token, tab_id)
            cwd = session.get_cwd() if session else os.environ.get("HOME", "/root")

            file_param = query.get('file', [None])[0] or query.get('path', [None])[0]
            if not file_param:
                self.send_json({"success": False, "error": "Missing file parameter"}, status=400)
                return

            self.send_json(compute_path_stat(cwd, file_param))
            return

        elif parsed.path.rstrip('/') in ('/api/download', '/api/preview', '/api/view'):
            if not self.is_authenticated():
                self.send_json({"success": False, "error": "Unauthorized session"}, status=401)
                return

            token = self.get_auth_token()
            query = urllib.parse.parse_qs(parsed.query)
            tab_id = query.get('tab', [None])[0]
            session = self.server.terminals.get(token, tab_id)
            cwd = session.get_cwd() if session else os.environ.get("HOME", "/root")

            file_param = query.get('file', [None])[0] or query.get('path', [None])[0]

            if not file_param:
                self.send_json({"success": False, "error": "Missing file parameter"}, status=400)
                return

            target_path = resolve_fs_path(cwd, file_param)

            if not os.path.exists(target_path):
                self.send_json({"success": False, "error": f"Path not found: {file_param}"}, status=404)
                return

            if os.path.isdir(target_path):
                tmp_zip_path = None
                try:
                    folder_name = os.path.basename(target_path.rstrip(os.sep)) or "archive"
                    clean_name = folder_name.replace('"', '\\"')
                    safe_name = urllib.parse.quote(f"{folder_name}.zip")
                    
                    # Create temporary zip archive
                    with tempfile.NamedTemporaryFile(suffix='.zip', delete=False) as tmp_zip:
                        tmp_zip_path = tmp_zip.name

                    EXCLUDE_DIRS = {'.git', 'node_modules', '.venv', '__pycache__', '.pytest_cache', '.next'}
                    MAX_ZIP_FILES = 25000
                    file_count = 0

                    with zipfile.ZipFile(tmp_zip_path, 'w', zipfile.ZIP_DEFLATED) as zf:
                        base_parent = os.path.dirname(target_path) if os.path.dirname(target_path) != target_path else target_path
                        for root, dirs, files in os.walk(target_path):
                            dirs[:] = [d for d in dirs if d not in EXCLUDE_DIRS]
                            for f in files:
                                file_count += 1
                                if file_count > MAX_ZIP_FILES:
                                    break
                                full_fp = os.path.join(root, f)
                                if os.path.islink(full_fp):
                                    continue
                                rel_fp = os.path.relpath(full_fp, base_parent)
                                try:
                                    zf.write(full_fp, rel_fp)
                                except Exception:
                                    continue
                            if file_count > MAX_ZIP_FILES:
                                break

                    zip_size = os.path.getsize(tmp_zip_path)
                    self.send_response(200)
                    self.send_header("Content-Type", "application/zip")
                    self.send_header("Content-Length", str(zip_size))
                    self.send_header("Access-Control-Expose-Headers", "Content-Disposition")
                    self.send_header("Content-Disposition", f'attachment; filename="{clean_name}.zip"; filename*=UTF-8\'\'{safe_name}')
                    self.end_headers()

                    with open(tmp_zip_path, 'rb') as f:
                        while True:
                            chunk = f.read(65536)
                            if not chunk:
                                break
                            self.wfile.write(chunk)
                except Exception as e:
                    try:
                        self.send_json({"success": False, "error": f"Failed creating zip archive: {e}"}, status=500)
                    except Exception:
                        pass
                finally:
                    if tmp_zip_path and os.path.exists(tmp_zip_path):
                        try:
                            os.remove(tmp_zip_path)
                        except Exception:
                            pass
                return

            if not os.path.isfile(target_path):
                self.send_json({"success": False, "error": f"Target is not a regular file: {file_param}"}, status=400)
                return

            try:
                file_size = os.path.getsize(target_path)
                filename = os.path.basename(target_path)
                clean_name = filename.replace('"', '\\"')
                content_type = mimetypes.guess_type(target_path)[0] or "application/octet-stream"
                disposition_type = "inline" if (parsed.path.rstrip('/') in ('/api/preview', '/api/view') or query.get('inline', ['0'])[0] in ('1', 'true', 'yes')) else "attachment"
                is_raw = query.get('raw', ['0'])[0] in ('1', 'true', 'yes')
                start_line_opt = query.get('start_line', [None])[0] or query.get('start', [None])[0]
                end_line_opt = query.get('end_line', [None])[0] or query.get('end', [None])[0]
                target_line_opt = query.get('line', [None])[0]
                offset_opt = query.get('offset', [None])[0]
                has_slice_opt = bool(
                    start_line_opt
                    or end_line_opt
                    or target_line_opt
                    or (offset_opt is not None and offset_opt.isdigit())
                )
                if parsed.path.rstrip('/') == '/api/view' and not is_raw:
                    if not has_slice_opt:
                        if file_size > 5 * 1024 * 1024:
                            self.send_json({
                                "success": False,
                                "error": f"File size ({file_size} bytes) exceeds the 5 MB limit for inline inspection. Please use Download.",
                                "code": "FILE_TOO_LARGE",
                                "size": file_size,
                                "limit": 5 * 1024 * 1024
                            }, status=413)
                            return
                    ext = (filename.split('.').pop() if '.' in filename else '').lower()
                    BLOCKED_VIEW_EXTS = {'exe', 'bin', 'dll', 'so', 'dylib', 'o', 'a', 'obj', 'pyc', 'pyo', 'class', 'wasm',
                                         'zip', 'tar', 'gz', 'tgz', 'bz2', 'xz', '7z', 'rar', 'zst', 'iso', 'dmg', 'deb', 'rpm', 'apk', 'msi'}
                    if ext in BLOCKED_VIEW_EXTS:
                        self.send_json({
                            "success": False,
                            "error": f"Binary or executable file (.{ext}) cannot be inspected as text. Please use Download.",
                            "code": "BINARY_FILE",
                            "is_binary": True
                        }, status=415)
                        return
                    if file_size > 0:
                        try:
                            with open(target_path, 'rb') as f:
                                sample = f.read(2048)
                                if b'\x00' in sample or sample.startswith(b'\x7fELF') or sample.startswith(b'MZ') or sample.startswith(b'\xfe\xed\xfa') or sample.startswith(b'\xcf\xfa\xed\xfe'):
                                    self.send_json({
                                        "success": False,
                                        "error": "Binary or executable file content cannot be inspected as text. Please use Download.",
                                        "code": "BINARY_FILE",
                                        "is_binary": True
                                    }, status=415)
                                    return
                        except Exception:
                            pass

                safe_name = urllib.parse.quote(filename)
                if parsed.path.rstrip('/') == '/api/view' and not is_raw:
                    window_opt = query.get('window', [None])[0]

                    if start_line_opt or end_line_opt or target_line_opt:
                        try:
                            w_size = min(2500, max(1, int(window_opt))) if window_opt and window_opt.isdigit() else 500
                            if target_line_opt and target_line_opt.isdigit():
                                t_line = int(target_line_opt)
                                s_line = max(1, t_line - w_size)
                                e_line = t_line + w_size
                            else:
                                s_line = max(1, int(start_line_opt)) if start_line_opt and start_line_opt.isdigit() else 1
                                e_line = max(s_line, int(end_line_opt)) if end_line_opt and end_line_opt.isdigit() else s_line + 1000
                            if e_line - s_line > 5000:
                                e_line = s_line + 5000

                            total_lines = 0
                            window_lines = []
                            with open(target_path, 'r', encoding='utf-8', errors='replace') as f:
                                for idx, line in enumerate(f, start=1):
                                    if s_line <= idx <= e_line:
                                        window_lines.append(line)
                                    total_lines = idx

                            actual_end = min(e_line, total_lines) if total_lines > 0 else 0
                            text_payload = "".join(window_lines)
                            bytes_payload = text_payload.encode('utf-8')

                            self.send_response(200)
                            self.send_header("Content-Type", "text/plain; charset=utf-8")
                            self.send_header("Content-Length", str(len(bytes_payload)))
                            self.send_header("X-Total-Lines", str(total_lines))
                            self.send_header("X-Start-Line", str(s_line))
                            self.send_header("X-End-Line", str(actual_end))
                            self.send_header("X-Has-More-Before", "1" if s_line > 1 else "0")
                            self.send_header("X-Has-More-After", "1" if actual_end < total_lines else "0")
                            self.send_header("Access-Control-Expose-Headers", "Content-Disposition, X-Total-Lines, X-Start-Line, X-End-Line, X-Has-More-Before, X-Has-More-After")
                            self.send_header("Content-Disposition", f'inline; filename="{clean_name}"; filename*=UTF-8\'\'{safe_name}')
                            self.end_headers()
                            self.wfile.write(bytes_payload)
                            return
                        except Exception as e:
                            self.send_json({"success": False, "error": f"Failed reading line range: {e}"}, status=500)
                            return

                    offset_opt = query.get('offset', [None])[0]
                    if offset_opt is not None and offset_opt.isdigit():
                        try:
                            cur_offset = int(offset_opt)
                            if cur_offset > file_size:
                                read_start = 0
                                read_len = min(file_size, 64 * 1024)
                                is_truncated = True
                            else:
                                read_start = cur_offset
                                read_len = min(file_size - cur_offset, 256 * 1024)
                                is_truncated = False

                            with open(target_path, 'rb') as f:
                                f.seek(read_start)
                                chunk = f.read(read_len)

                            new_offset = read_start + len(chunk)
                            self.send_response(200)
                            self.send_header("Content-Type", "text/plain; charset=utf-8")
                            self.send_header("Content-Length", str(len(chunk)))
                            self.send_header("X-File-Size", str(file_size))
                            self.send_header("X-File-Offset", str(new_offset))
                            self.send_header("X-Truncated", "1" if is_truncated else "0")
                            self.send_header("Access-Control-Expose-Headers", "Content-Disposition, X-File-Size, X-File-Offset, X-Truncated")
                            self.send_header("Content-Disposition", f'inline; filename="{clean_name}"; filename*=UTF-8\'\'{safe_name}')
                            self.end_headers()
                            self.wfile.write(chunk)
                            return
                        except Exception as e:
                            self.send_json({"success": False, "error": f"Failed reading log offset: {e}"}, status=500)
                            return
                if disposition_type == "inline" and not is_raw:
                    if content_type == "application/octet-stream" or content_type.startswith("text/") or content_type in ("application/json", "application/javascript", "application/xml"):
                        content_type = "text/plain; charset=utf-8"
                elif is_raw and content_type == "text/html":
                    content_type = "text/html; charset=utf-8"

                safe_name = urllib.parse.quote(filename)

                # Check HTTP Range header
                range_header = self.headers.get('Range')
                if range_header and range_header.strip().startswith('bytes='):
                    range_val = range_header.strip()[6:].strip()
                    if ',' not in range_val:
                        parts = range_val.split('-')
                        start_str, end_str = parts[0].strip(), parts[1].strip()
                        try:
                            start = int(start_str) if start_str else None
                            end = int(end_str) if end_str else None

                            if start is None and end is not None:
                                start = max(0, file_size - end)
                                end = file_size - 1
                            elif start is not None and end is None:
                                end = file_size - 1

                            if start is not None and end is not None and 0 <= start <= end < file_size:
                                content_length = end - start + 1
                                self.send_response(206)
                                self.send_header("Content-Type", content_type)
                                self.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
                                self.send_header("Content-Length", str(content_length))
                                self.send_header("Accept-Ranges", "bytes")
                                self.send_header("Access-Control-Expose-Headers", "Content-Disposition, Content-Range, Accept-Ranges")
                                self.send_header("Content-Disposition", f'{disposition_type}; filename="{clean_name}"; filename*=UTF-8\'\'{safe_name}')
                                if is_raw and content_type.startswith("text/html"):
                                    self.send_header("Content-Security-Policy", "sandbox allow-scripts allow-forms allow-modals;")
                                self.end_headers()

                                with open(target_path, 'rb') as f:
                                    f.seek(start)
                                    bytes_left = content_length
                                    while bytes_left > 0:
                                        chunk = f.read(min(65536, bytes_left))
                                        if not chunk:
                                            break
                                        self.wfile.write(chunk)
                                        bytes_left -= len(chunk)
                                return
                            else:
                                self.send_response(416)
                                self.send_header("Content-Range", f"bytes */{file_size}")
                                self.end_headers()
                                return
                        except (ValueError, OSError):
                            pass

                self.send_response(200)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(file_size))
                self.send_header("X-File-Size", str(file_size))
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Access-Control-Expose-Headers", "Content-Disposition, Content-Range, Accept-Ranges, X-File-Size")
                self.send_header("Content-Disposition", f'{disposition_type}; filename="{clean_name}"; filename*=UTF-8\'\'{safe_name}')
                if parsed.path.rstrip('/') == '/api/preview':
                    self.send_header("Cache-Control", "private, max-age=60")
                if is_raw and content_type.startswith("text/html"):
                    self.send_header("Content-Security-Policy", "sandbox allow-scripts allow-forms allow-modals;")
                self.end_headers()

                with open(target_path, 'rb') as f:
                    while True:
                        chunk = f.read(65536)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
            except Exception as e:
                try:
                    self.send_json({"success": False, "error": f"Failed reading file: {e}"}, status=500)
                except Exception:
                    pass
            return

        elif parsed.path == '/api/db/tables':
            if not self.is_authenticated():
                self.send_json({"success": False, "error": "Unauthorized session"}, status=401)
                return

            token = self.get_auth_token()
            query = urllib.parse.parse_qs(parsed.query)
            tab_id = query.get('tab', [None])[0]
            session = self.server.terminals.get(token, tab_id)
            cwd = session.get_cwd() if session else os.environ.get("HOME", "/root")

            file_param = query.get('file', [None])[0] or query.get('path', [None])[0]
            if not file_param:
                self.send_json({"success": False, "error": "Missing file parameter"}, status=400)
                return

            target_path = resolve_fs_path(cwd, file_param)
            if not os.path.exists(target_path) or not os.path.isfile(target_path):
                self.send_json({"success": False, "error": f"Database file not found: {file_param}"}, status=404)
                return

            import sqlite3
            try:
                conn = sqlite3.connect(f"file:{target_path}?mode=ro", uri=True, timeout=5.0)
                cursor = conn.cursor()
                cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name;")
                table_names = [row[0] for row in cursor.fetchall()]

                tables = []
                for tbl in table_names:
                    safe_tbl = str(tbl).replace('"', '""')
                    cursor.execute(f'PRAGMA table_info("{safe_tbl}");')
                    cols = cursor.fetchall()
                    columns = [{"name": c[1], "type": c[2] or "TEXT", "pk": bool(c[5])} for c in cols]
                    row_count = 0
                    try:
                        cursor.execute(f'SELECT COUNT(*) FROM "{safe_tbl}";')
                        cnt_row = cursor.fetchone()
                        row_count = cnt_row[0] if cnt_row else 0
                    except Exception:
                        pass
                    tables.append({
                        "name": tbl,
                        "columns": columns,
                        "count": row_count
                    })
                conn.close()
                self.send_json({
                    "success": True,
                    "file": file_param,
                    "path": target_path,
                    "tables": tables
                })
            except Exception as e:
                self.send_json({"success": False, "error": f"SQLite error: {e}"}, status=400)
            return

        elif parsed.path == '/health':
            self.send_json({"status": "ok", "service": "fire-ssh"})
            return

        elif parsed.path == '/api/security/events':
            token = self.get_auth_token() or self.get_cookie_token()
            ip = self.get_client_ip()
            if not self.server.sessions.is_valid(token, ip):
                self.send_json({"error": "Unauthorized"}, status=401)
                return
            events = self.server.security_events.get_recent_events(limit=50) if hasattr(self.server, 'security_events') else []
            self.send_json({"events": events, "count": len(events)})
            return

        elif parsed.path == '/' or parsed.path == '/index.html':
            query = urllib.parse.parse_qs(parsed.query)
            share_token = query.get('share', [None])[0]
            rendered_html = HTML_TEMPLATE

            custom_title = getattr(self.server, 'title', '') or query.get('title', [None])[0] or ''
            inject_vars = []

            if custom_title:
                safe_title_esc = html.escape(custom_title)
                rendered_html = rendered_html.replace(
                    '<title>Fire PM — Remote Terminal</title>',
                    f'<title>{safe_title_esc}</title>',
                    1
                )
                safe_title_json = json.dumps(custom_title).replace('</', r'<\/')
                inject_vars.append(f"window.SESSION_TITLE = {safe_title_json};")

            if share_token:
                share_info = self.server.shares.validate(share_token)
                if not share_info:
                    self.send_response(403)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.end_headers()
                    expired_html = """<!DOCTYPE html><html><head><title>Fire PM - Share Expired</title><script src="https://cdn.tailwindcss.com"></script></head><body class="bg-slate-950 text-slate-100 flex items-center justify-center min-h-screen"><div class="bg-slate-900 border border-red-500/40 rounded-2xl p-8 max-w-md text-center shadow-2xl"><div class="text-4xl mb-4">🔒</div><h1 class="text-xl font-bold text-red-400 mb-2">Share Link Expired or Invalid</h1><p class="text-sm text-slate-400 mb-6">This read-only session sharing link has expired or was revoked by the host.</p><a href="/" class="px-4 py-2 bg-orange-600 hover:bg-orange-500 text-white rounded-lg text-sm font-semibold transition">Back to Terminal</a></div></body></html>"""
                    self.wfile.write(expired_html.encode('utf-8'))
                    return
                safe_token = json.dumps(str(share_token)).replace('</', r'<\/')
                safe_label = json.dumps(str(share_info.get('label', 'Shared Session'))[:64]).replace('</', r'<\/')
                inject_vars.append("window.IS_READONLY = true;")
                inject_vars.append(f"window.SHARE_TOKEN = {safe_token};")
                inject_vars.append(f"window.SHARE_LABEL = {safe_label};")

            if inject_vars:
                inject_script = f"<script>{' '.join(inject_vars)}</script>"
                rendered_html = rendered_html.replace('</head>', f'{inject_script}\n</head>', 1)

            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy", "frame-ancestors 'none';")
            self.end_headers()
            self.wfile.write(rendered_html.encode('utf-8'))
            return

        else:
            self.send_error(404, "Not Found")

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        ip = self.get_client_ip()

        if parsed.path == '/api/login':
            locked, rem = self.server.rate_limiter.is_locked(ip)
            if locked:
                self.send_json({
                    "success": False,
                    "error": f"Too many failed login attempts. Locked out for {rem} seconds."
                }, status=429)
                return

            content_len, ok = self._read_content_length(max_bytes=64 * 1024)
            if not ok:
                return
            body = self.rfile.read(content_len).decode('utf-8', errors='ignore') if content_len > 0 else ''
            
            password = ""
            try:
                data = json.loads(body)
                password = data.get('password', '')
            except Exception:
                post_data = urllib.parse.parse_qs(body)
                password = post_data.get('password', [''])[0]

            if not password:
                self.send_json({"success": False, "error": "Password is required"}, status=400)
                return

            valid = False
            if self.server.salt_hex and self.server.hash_hex:
                valid = PasswordManager.verify(password, self.server.salt_hex, self.server.hash_hex)
            elif self.server.plain_password:
                valid = hmac.compare_digest(password, self.server.plain_password)

            if valid:
                self.server.rate_limiter.record_success(ip)
                old_token = self.get_cookie_token()
                token = self.server.sessions.create_session(ip)
                if old_token:
                    self.server.terminals.migrate_token(old_token, token)
                    self.server.sessions.revoke(old_token)
                
                tabs = self.server.terminals.list_tabs(token)
                proto = self.headers.get('X-Forwarded-Proto', '').lower()
                is_https = proto == 'https' or 'https' in self.headers.get('CF-Visitor', '')
                secure_attr = "; Secure" if is_https else ""
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Set-Cookie", f"fire_ssh_session={token}; Path=/; HttpOnly; SameSite=Lax{secure_attr}; Max-Age={SESSION_EXPIRY_SECONDS}")
                self.end_headers()
                self.wfile.write(json.dumps({"success": True, "token": token, "tabs": tabs}).encode('utf-8'))
            else:
                is_now_locked, lock_sec, attempts_left = self.server.rate_limiter.record_failure(ip)
                if is_now_locked:
                    self.send_json({
                        "success": False,
                        "error": f"Invalid password. Maximum attempts exceeded. Locked out for {lock_sec} seconds."
                    }, status=429)
                else:
                    self.send_json({
                        "success": False,
                        "error": f"Invalid password. {attempts_left} attempt(s) remaining."
                    }, status=401)
            return

        elif parsed.path.rstrip('/') == '/api/upload':
            if not self.is_authenticated():
                self.send_json({"success": False, "error": "Unauthorized session"}, status=401)
                return

            token = self.get_auth_token()
            query = urllib.parse.parse_qs(parsed.query)
            tab_id = query.get('tab', [None])[0]
            session = self.server.terminals.get(token, tab_id)
            cwd = session.get_cwd() if session else os.environ.get("HOME", "/root")

            filename = query.get('name', [None])[0] or self.headers.get('X-Filename')
            dest = query.get('dest', [None])[0]
            content_type = self.headers.get('Content-Type', '')
            content_len, ok = self._read_content_length(max_bytes=MAX_UPLOAD_BYTES)
            if not ok:
                return

            target_dir = resolve_fs_path(cwd, dest) if dest else cwd

            if not os.path.isdir(target_dir):
                try:
                    os.makedirs(target_dir, exist_ok=True)
                except Exception as e:
                    self.send_json({"success": False, "error": f"Cannot create target directory: {e}"}, status=400)
                    return

            # Support multipart/form-data (streamed directly to disk)
            if 'multipart/form-data' in content_type:
                try:
                    saved_files = self._stream_multipart_uploads(content_type, content_len, target_dir)
                    self.send_json({"success": True, "files": saved_files, "dest": target_dir})
                    return
                except ValueError as e:
                    self.send_json({"success": False, "error": f"Invalid multipart upload: {e}"}, status=400)
                    return
                except Exception as e:
                    self.send_json({"success": False, "error": f"Multipart upload failed: {e}"}, status=500)
                    return

            # Raw binary stream upload
            if not filename:
                self.send_json({"success": False, "error": "Missing filename parameter (?name=... or X-Filename)"}, status=400)
                return

            filename = os.path.basename(filename).strip()
            if not filename:
                self.send_json({"success": False, "error": "Invalid filename"}, status=400)
                return

            target_path = os.path.join(target_dir, filename)

            try:
                bytes_written = 0
                rem = content_len
                with open(target_path, 'wb') as f:
                    while rem > 0:
                        chunk_size = min(rem, 65536)
                        chunk = self.rfile.read(chunk_size)
                        if not chunk:
                            break
                        f.write(chunk)
                        bytes_written += len(chunk)
                        rem -= len(chunk)

                self.send_json({
                    "success": True,
                    "filename": filename,
                    "path": target_path,
                    "bytes": bytes_written
                })
            except Exception as e:
                self.send_json({"success": False, "error": f"Failed writing file: {e}"}, status=500)
            return

        elif parsed.path == '/api/tab_close':
            if not self.is_authenticated():
                self.send_error(401, "Unauthorized")
                return
            token = self.get_auth_token()
            query = urllib.parse.parse_qs(parsed.query)
            tab_id = query.get('tab', [None])[0]
            if tab_id:
                self.server.terminals.remove(token, tab_id)
            self.send_json({"success": True})
            return

        elif parsed.path == '/api/share/create':
            if not self.is_authenticated():
                self.send_error(401, "Unauthorized")
                return
            token = self.get_auth_token()
            content_len, ok = self._read_content_length(max_bytes=64 * 1024)
            if not ok:
                return
            body = self.rfile.read(content_len).decode('utf-8', errors='ignore') if content_len > 0 else '{}'
            data = {}
            try:
                data = json.loads(body)
            except Exception:
                pass
            raw_exp = data.get('expires_in', 3600)
            try:
                expires_in = float(raw_exp) if raw_exp is not None and float(raw_exp) > 0 else None
            except Exception:
                expires_in = 3600.0
            label = str(data.get('label', '')).strip() or "Shared Session"
            share_token = self.server.shares.create_share(token, expires_in_seconds=expires_in, label=label)
            self.send_json({
                "success": True,
                "share_token": share_token,
                "share_url": f"/?share={share_token}"
            })
            return

        elif parsed.path == '/api/share/revoke':
            if not self.is_authenticated():
                self.send_error(401, "Unauthorized")
                return
            token = self.get_auth_token()
            content_len, ok = self._read_content_length(max_bytes=64 * 1024)
            if not ok:
                return
            body = self.rfile.read(content_len).decode('utf-8', errors='ignore') if content_len > 0 else '{}'
            data = {}
            try:
                data = json.loads(body)
            except Exception:
                pass
            share_token = data.get('share_token')
            if not share_token:
                self.send_json({"success": False, "error": "Missing share_token"}, status=400)
                return
            info = self.server.shares.validate(share_token)
            if info and info["session_token"] == token:
                self.server.shares.revoke(share_token)
                self.send_json({"success": True})
            else:
                self.send_json({"success": False, "error": "Invalid share token or unauthorized"}, status=403)
            return

        elif parsed.path == '/api/title':
            client_ip = self.get_client_ip()
            is_loopback = client_ip in ('127.0.0.1', '::1', 'localhost') or client_ip.startswith('127.')

            if not is_loopback:
                if not self.is_authenticated():
                    self.send_json({"success": False, "error": "Unauthorized"}, status=401)
                    return
                token = self.get_auth_token() or self.get_cookie_token()
                if not token or (hasattr(self.server, 'shares') and self.server.shares.validate(token)):
                    self.send_json({"success": False, "error": "Read-only users cannot modify session title"}, status=403)
                    return

            content_len, ok = self._read_content_length(max_bytes=64 * 1024)
            if not ok:
                return
            body = self.rfile.read(content_len).decode('utf-8', errors='ignore') if content_len > 0 else '{}'
            new_title = ""
            try:
                data = json.loads(body)
                new_title = str(data.get('title', '')).strip()
            except Exception:
                pass

            self.server.title = new_title

            try:
                port = self.server.server_address[1]
                state_file = f"/tmp/fire-ssh/{port}.json"
                if os.path.exists(state_file):
                    with open(state_file, 'r', encoding='utf-8') as f:
                        s_data = json.load(f)
                    s_data['title'] = new_title
                    with open(state_file, 'w', encoding='utf-8') as f:
                        json.dump(s_data, f, indent=2)
            except Exception:
                pass

            try:
                msg = {"type": "title_update", "title": new_title}
                for sess in self.server.terminals.list_all():
                    sess.send_ws_json(msg)
            except Exception:
                pass

            self.send_json({"success": True, "title": new_title})
            return

        elif parsed.path == '/api/stat/batch':
            if not self.is_authenticated():
                self.send_json({"success": False, "error": "Unauthorized session"}, status=401)
                return

            content_len, ok = self._read_content_length(max_bytes=256 * 1024)
            if not ok:
                return

            try:
                body = self.rfile.read(content_len).decode('utf-8', errors='replace')
                data = json.loads(body)
            except Exception as e:
                self.send_json({"success": False, "error": f"Invalid JSON payload: {e}"}, status=400)
                return

            token = self.get_auth_token()
            req_tab = data.get('tab')
            paths = data.get('paths') or []
            if not isinstance(paths, list):
                self.send_json({"success": False, "error": "paths must be a list"}, status=400)
                return
            session = self.server.terminals.get(token, req_tab)
            cwd = session.get_cwd() if session else os.environ.get("HOME", "/root")
            results = compute_path_stat_batch(cwd, paths)
            self.send_json({"success": True, "results": results})
            return

        elif parsed.path == '/api/save':
            if not self.is_authenticated():
                self.send_json({"success": False, "error": "Unauthorized session"}, status=401)
                return

            content_len, ok = self._read_content_length(max_bytes=10 * 1024 * 1024)
            if not ok:
                return

            try:
                body = self.rfile.read(content_len).decode('utf-8', errors='replace')
                data = json.loads(body)
            except Exception as e:
                self.send_json({"success": False, "error": f"Invalid JSON payload: {e}"}, status=400)
                return

            token = self.get_auth_token()
            tab_id = data.get('tab')
            file_param = data.get('file') or data.get('path')
            content = data.get('content')

            if not file_param or content is None:
                self.send_json({"success": False, "error": "Missing file or content parameter"}, status=400)
                return

            session = self.server.terminals.get(token, tab_id)
            cwd = session.get_cwd() if session else os.environ.get("HOME", "/root")
            target_path = resolve_fs_path(cwd, file_param)

            if os.path.isdir(target_path):
                self.send_json({"success": False, "error": "Cannot overwrite directory with file content"}, status=400)
                return

            temp_name = None
            try:
                target_dir = os.path.dirname(target_path) or '.'
                os.makedirs(target_dir, exist_ok=True)
                with tempfile.NamedTemporaryFile('w', dir=target_dir, delete=False, encoding='utf-8') as tf:
                    tf.write(content)
                    temp_name = tf.name
                os.replace(temp_name, target_path)

                stat = os.stat(target_path)
                self.send_json({
                    "success": True,
                    "path": target_path,
                    "size": stat.st_size
                })
            except Exception as e:
                if temp_name and os.path.exists(temp_name):
                    try:
                        os.remove(temp_name)
                    except Exception:
                        pass
                self.send_json({"success": False, "error": f"Failed to save file: {e}"}, status=500)
            return

        elif parsed.path == '/api/file-op':
            if not self.is_authenticated():
                self.send_json({"success": False, "error": "Unauthorized session"}, status=401)
                return

            content_len, ok = self._read_content_length(max_bytes=1024 * 1024)
            if not ok:
                return

            try:
                body = self.rfile.read(content_len).decode('utf-8', errors='replace')
                data = json.loads(body)
            except Exception as e:
                self.send_json({"success": False, "error": f"Invalid JSON payload: {e}"}, status=400)
                return

            token = self.get_auth_token()
            tab_id = data.get('tab')
            op = (data.get('op') or '').strip().lower()
            path_param = (data.get('path') or '').strip()
            new_name = (data.get('new_name') or data.get('target') or '').strip()

            if not op or not path_param:
                self.send_json({"success": False, "error": "Missing 'op' or 'path' parameter"}, status=400)
                return

            session = self.server.terminals.get(token, tab_id)
            cwd = session.get_cwd() if session else os.environ.get("HOME", "/root")

            # Preserve unresolved path for symlink-safe rename/delete while still normalizing ~ / relative paths
            raw_param = path_param
            if raw_param.startswith("file://"):
                try:
                    raw_param = urllib.parse.unquote(urllib.parse.urlparse(raw_param).path)
                except Exception:
                    raw_param = raw_param[7:]
            expanded_raw = os.path.expanduser(raw_param)
            unresolved_path = os.path.normpath(expanded_raw if os.path.isabs(expanded_raw) else os.path.join(cwd, expanded_raw))
            target_path = resolve_fs_path(cwd, path_param)

            PROTECTED_SYSTEM_DIRS = {
                '/', '/root', '/bin', '/sbin', '/boot', '/dev', '/etc', '/etc/systemd',
                '/etc/systemd/system', '/etc/ssh', '/etc/nginx', '/etc/fire-pm',
                '/lib', '/lib64', '/proc', '/sys', '/usr', '/usr/bin', '/usr/sbin',
                '/usr/lib', '/var', '/home', '/mnt', '/media', '/opt', '/run', '/srv', '/tmp'
            }

            try:
                if op == 'mkdir':
                    if os.path.exists(target_path):
                        self.send_json({"success": False, "error": f"Path already exists: {os.path.basename(target_path)}"}, status=400)
                        return
                    os.makedirs(target_path, exist_ok=False)
                    self.send_json({"success": True, "op": "mkdir", "path": target_path})
                    return

                elif op == 'touch':
                    if os.path.isdir(target_path):
                        self.send_json({"success": False, "error": "Cannot touch an existing directory"}, status=400)
                        return
                    parent = os.path.dirname(target_path) or '.'
                    os.makedirs(parent, exist_ok=True)
                    with open(target_path, 'a', encoding='utf-8'):
                        os.utime(target_path, None)
                    self.send_json({"success": True, "op": "touch", "path": target_path})
                    return

                elif op == 'rename':
                    if not new_name:
                        self.send_json({"success": False, "error": "Missing new_name parameter for rename"}, status=400)
                        return
                    if not os.path.lexists(unresolved_path):
                        self.send_json({"success": False, "error": "Source path does not exist"}, status=404)
                        return
                    real_target = os.path.realpath(unresolved_path)
                    if unresolved_path in PROTECTED_SYSTEM_DIRS or real_target in PROTECTED_SYSTEM_DIRS:
                        self.send_json({"success": False, "error": "Cannot rename protected system directory"}, status=403)
                        return
                    src_for_op = unresolved_path if os.path.islink(unresolved_path) else real_target
                    parent_dir = os.path.dirname(src_for_op)
                    dest_path = resolve_fs_path(parent_dir, new_name) if '/' in new_name else os.path.join(parent_dir, new_name)
                    if os.path.lexists(dest_path):
                        self.send_json({"success": False, "error": f"Destination already exists: {os.path.basename(dest_path)}"}, status=400)
                        return
                    os.rename(src_for_op, dest_path)
                    self.send_json({"success": True, "op": "rename", "old_path": src_for_op, "new_path": dest_path})
                    return

                elif op == 'delete':
                    if not os.path.lexists(unresolved_path):
                        self.send_json({"success": False, "error": "Target does not exist"}, status=404)
                        return
                    real_target = os.path.realpath(unresolved_path)
                    if (
                        unresolved_path in PROTECTED_SYSTEM_DIRS
                        or real_target in PROTECTED_SYSTEM_DIRS
                        or len(real_target.strip('/').split('/')) < 2
                    ):
                        self.send_json({"success": False, "error": "Deleting critical system directories is forbidden"}, status=403)
                        return
                    if os.path.islink(unresolved_path):
                        os.unlink(unresolved_path)
                        self.send_json({"success": True, "op": "delete", "path": unresolved_path})
                    elif os.path.isdir(real_target):
                        shutil.rmtree(real_target)
                        self.send_json({"success": True, "op": "delete", "path": real_target})
                    else:
                        os.remove(real_target)
                        self.send_json({"success": True, "op": "delete", "path": real_target})
                    return

                elif op == 'duplicate':
                    if not os.path.exists(target_path):
                        self.send_json({"success": False, "error": "Target does not exist"}, status=404)
                        return
                    real_target = os.path.realpath(target_path)
                    parent_dir = os.path.dirname(real_target)
                    base_name = os.path.basename(real_target)
                    if new_name:
                        dest_path = resolve_fs_path(parent_dir, new_name) if '/' in new_name else os.path.join(parent_dir, new_name)
                    else:
                        if os.path.isdir(real_target):
                            dest_path = os.path.join(parent_dir, f"{base_name}-copy")
                        else:
                            parts = base_name.rsplit('.', 1)
                            if len(parts) == 2:
                                dest_path = os.path.join(parent_dir, f"{parts[0]}-copy.{parts[1]}")
                            else:
                                dest_path = os.path.join(parent_dir, f"{base_name}-copy")
                    counter = 1
                    initial_dest = dest_path
                    while os.path.exists(dest_path):
                        if os.path.isdir(real_target):
                            dest_path = f"{initial_dest}-{counter}"
                        else:
                            parts = initial_dest.rsplit('.', 1)
                            if len(parts) == 2:
                                dest_path = f"{parts[0]}-{counter}.{parts[1]}"
                            else:
                                dest_path = f"{initial_dest}-{counter}"
                        counter += 1

                    if os.path.isdir(real_target):
                        shutil.copytree(real_target, dest_path)
                    else:
                        shutil.copy2(real_target, dest_path)
                    self.send_json({"success": True, "op": "duplicate", "source": real_target, "dest": dest_path})
                    return

                else:
                    self.send_json({"success": False, "error": f"Unsupported op: {op}"}, status=400)
                    return
            except Exception as e:
                self.send_json({"success": False, "error": f"File operation '{op}' failed: {e}"}, status=500)
                return

        elif parsed.path == '/api/db/query':
            if not self.is_authenticated():
                self.send_json({"success": False, "error": "Unauthorized session"}, status=401)
                return

            content_len, ok = self._read_content_length(max_bytes=1024 * 1024)
            if not ok:
                return

            try:
                body = self.rfile.read(content_len).decode('utf-8', errors='replace')
                data = json.loads(body)
            except Exception as e:
                self.send_json({"success": False, "error": f"Invalid JSON payload: {e}"}, status=400)
                return

            token = self.get_auth_token()
            tab_id = data.get('tab')
            file_param = data.get('file') or data.get('path')
            sql_query = (data.get('query') or '').strip()

            if not file_param or not sql_query:
                self.send_json({"success": False, "error": "Missing file or query parameter"}, status=400)
                return

            session = self.server.terminals.get(token, tab_id)
            cwd = session.get_cwd() if session else os.environ.get("HOME", "/root")
            target_path = resolve_fs_path(cwd, file_param)

            if not os.path.exists(target_path) or not os.path.isfile(target_path):
                self.send_json({"success": False, "error": f"Database file not found: {file_param}"}, status=404)
                return

            import sqlite3
            start_t = time.time()
            try:
                conn = sqlite3.connect(f"file:{target_path}?mode=ro", uri=True, timeout=5.0)
                conn.row_factory = sqlite3.Row
                cursor = conn.cursor()
                cursor.execute(sql_query)

                rows_raw = cursor.fetchmany(1000)
                col_names = [d[0] for d in cursor.description] if cursor.description else []

                rows = []
                for r in rows_raw:
                    row_dict = {}
                    for col in col_names:
                        val = r[col]
                        if isinstance(val, bytes):
                            val = f"<BLOB {len(val)} bytes>"
                        row_dict[col] = val
                    rows.append(row_dict)

                elapsed_ms = round((time.time() - start_t) * 1000, 2)
                conn.close()

                self.send_json({
                    "success": True,
                    "columns": col_names,
                    "rows": rows,
                    "count": len(rows),
                    "execution_time_ms": elapsed_ms
                })
            except Exception as e:
                self.send_json({"success": False, "error": f"Query execution failed: {e}"}, status=400)
            return

        elif parsed.path == '/api/quick-exec':
            if not self.is_authenticated():
                self.send_json({"success": False, "error": "Unauthorized session"}, status=401)
                return

            content_len, ok = self._read_content_length(max_bytes=1024 * 1024)
            if not ok:
                return

            try:
                body = self.rfile.read(content_len).decode('utf-8', errors='replace')
                data = json.loads(body)
            except Exception as e:
                self.send_json({"success": False, "error": f"Invalid JSON payload: {e}"}, status=400)
                return

            cmd = (data.get('command') or '').strip()
            if not cmd:
                self.send_json({"success": False, "error": "Command is required"}, status=400)
                return

            token = self.get_auth_token()
            tab_id = data.get('tab')
            session = self.server.terminals.get(token, tab_id)
            cwd = session.get_cwd() if session else os.environ.get("HOME", "/root")
            if not os.path.exists(cwd) or not os.path.isdir(cwd):
                cwd = os.environ.get("HOME", "/root")

            exec_id = data.get('id') or uuid.uuid4().hex[:12]

            try:
                proc = subprocess.Popen(
                    cmd,
                    shell=True,
                    executable='/bin/bash',
                    cwd=cwd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    bufsize=0,
                    preexec_fn=os.setsid
                )
            except Exception as e:
                self.send_json({"success": False, "error": f"Failed to execute command: {e}"}, status=500)
                return

            quick_procs = getattr(self.server, 'quick_procs', None)
            quick_lock = getattr(self.server, 'quick_procs_lock', None)
            if quick_procs is not None:
                if quick_lock:
                    with quick_lock:
                        quick_procs[exec_id] = proc
                else:
                    quick_procs[exec_id] = proc

            self.send_response(200)
            self.send_header('Content-Type', 'text/plain; charset=utf-8')
            self.send_header('Transfer-Encoding', 'chunked')
            self.send_header('X-Exec-Id', exec_id)
            self.send_header('X-Exec-Pid', str(proc.pid))
            self.end_headers()

            def write_chunk(data_bytes: bytes):
                if not data_bytes:
                    return
                header = f"{len(data_bytes):X}\r\n".encode('ascii')
                self.wfile.write(header + data_bytes + b"\r\n")
                self.wfile.flush()

            start_time = time.time()
            try:
                while True:
                    chunk = proc.stdout.read1(4096) if hasattr(proc.stdout, 'read1') else proc.stdout.read(4096)
                    if not chunk:
                        break
                    write_chunk(chunk)
                proc.wait()
            except (BrokenPipeError, ConnectionResetError):
                if proc.poll() is None:
                    try:
                        proc_pid = getattr(proc, 'pid', None)
                        if isinstance(proc_pid, int) and proc_pid > 1:
                            pgid = os.getpgid(proc_pid)
                            if pgid > 1:
                                os.killpg(pgid, signal.SIGTERM)
                            else:
                                proc.terminate()
                        else:
                            proc.terminate()
                    except Exception:
                        try:
                            proc.terminate()
                        except Exception:
                            pass
            except Exception:
                pass
            finally:
                elapsed_ms = round((time.time() - start_time) * 1000, 1)
                exit_code = proc.returncode if proc.returncode is not None else -1
                summary = f"\n[Process completed: exit code {exit_code} in {elapsed_ms}ms]\n".encode('utf-8')
                try:
                    write_chunk(summary)
                    self.wfile.write(b"0\r\n\r\n")
                    self.wfile.flush()
                except Exception:
                    pass

                if quick_procs is not None:
                    if quick_lock:
                        with quick_lock:
                            quick_procs.pop(exec_id, None)
                    else:
                        quick_procs.pop(exec_id, None)
            return

        elif parsed.path == '/api/quick-exec/kill':
            if not self.is_authenticated():
                self.send_json({"success": False, "error": "Unauthorized session"}, status=401)
                return

            content_len, ok = self._read_content_length(max_bytes=64 * 1024)
            if not ok:
                return
            try:
                body = self.rfile.read(content_len).decode('utf-8', errors='replace') if content_len > 0 else '{}'
                data = json.loads(body)
            except Exception:
                data = {}

            exec_id = data.get('id')
            if not exec_id:
                self.send_json({"success": False, "error": "Missing id"}, status=400)
                return

            quick_procs = getattr(self.server, 'quick_procs', None)
            quick_lock = getattr(self.server, 'quick_procs_lock', None)
            killed = False
            if quick_procs is not None:
                if quick_lock:
                    with quick_lock:
                        proc = quick_procs.get(exec_id)
                else:
                    proc = quick_procs.get(exec_id)

                if proc and proc.poll() is None:
                    try:
                        proc_pid = getattr(proc, 'pid', None)
                        if isinstance(proc_pid, int) and proc_pid > 1:
                            pgid = os.getpgid(proc_pid)
                            if pgid > 1:
                                os.killpg(pgid, signal.SIGTERM)
                                killed = True
                            else:
                                proc.terminate()
                                killed = True
                        else:
                            proc.terminate()
                            killed = True
                    except Exception:
                        try:
                            proc.terminate()
                            killed = True
                        except Exception:
                            pass

            self.send_json({"success": True, "killed": killed})
            return

        elif parsed.path == '/api/logout':
            token = self.get_auth_token() or self.get_cookie_token()
            if token:
                self.server.shares.revoke_by_session(token)
                self.server.sessions.revoke(token)
            proto = self.headers.get('X-Forwarded-Proto', '').lower()
            is_https = proto == 'https' or 'https' in self.headers.get('CF-Visitor', '')
            secure_attr = "; Secure" if is_https else ""
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Set-Cookie", f"fire_ssh_session=; Path=/; HttpOnly; SameSite=Lax{secure_attr}; Max-Age=0")
            self.end_headers()
            self.wfile.write(b'{"success":true}')
            return

        else:
            self.send_error(404, "Not Found")

    def send_json(self, data: dict, status: int = 200):
        body = json.dumps(data).encode('utf-8')
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def handle_websocket(self, token: str, tab_id: str = None):
        """Bridges WebSocket client with a persistent TerminalSession."""
        sock = self.connection
        sock.setblocking(True)
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        except Exception:
            pass

        target_shell = getattr(self.server, 'target_shell', None)
        session = self.server.terminals.get_or_create(token, tab_id, target_shell)
        session.attach_socket(sock)

        last_ping_sent = time.time()

        try:
            sessions_mgr = getattr(self.server, 'sessions', None)
            while session.is_alive():
                if sessions_mgr is not None and not sessions_mgr.is_valid(token):
                    try:
                        close_msg = ws_make_frame(json.dumps({
                            "type": "session_closed",
                            "reason": "Session expired or logged out",
                            "message": "Your session has expired or was logged out."
                        }).encode('utf-8'), opcode=1)
                        sock.sendall(close_msg)
                        sock.sendall(ws_make_frame(struct.pack("!H", 1008) + b"Session invalid", opcode=8))
                    except Exception:
                        pass
                    break
                rlist, _, _ = select.select([sock], [], [], 5.0)

                # Proactive server WebSocket ping frame every 20 seconds
                now = time.time()
                if now - last_ping_sent > 20:
                    try:
                        sock.sendall(ws_make_frame(b"", opcode=9))
                        last_ping_sent = now
                    except Exception:
                        break

                if not rlist:
                    continue

                opcode, payload = ws_read_frame(sock)
                if opcode is None or opcode == 8:
                    break
                elif opcode == 9:
                    sock.sendall(ws_make_frame(payload, opcode=10))
                elif opcode == 10:
                    pass
                elif opcode == 1:
                    try:
                        msg = json.loads(payload.decode('utf-8', errors='ignore'))
                        mtype = msg.get('type')
                        if mtype == 'input':
                            session.write_input(msg.get('data', '').encode('utf-8'))
                        elif mtype == 'signal' or mtype == 'interrupt':
                            sig_name = msg.get('signal', 'SIGINT')
                            sig_map = {
                                'SIGINT': signal.SIGINT,
                                'SIGQUIT': signal.SIGQUIT,
                                'SIGTSTP': signal.SIGTSTP,
                                'SIGKILL': signal.SIGKILL
                            }
                            session.send_signal(sig_map.get(sig_name, signal.SIGINT))
                        elif mtype == 'resize':
                            cols = int(msg.get('cols', 80))
                            rows = int(msg.get('rows', 24))
                            session.resize(cols, rows)
                            session.send_ws_json({"type": "pty_resize", "cols": cols, "rows": rows})
                        elif mtype == 'ping':
                            sock.sendall(ws_make_frame(json.dumps({"type": "pong"}), opcode=1))
                        elif mtype == 'latency_ping':
                            ts = msg.get('timestamp', 0)
                            sock.sendall(ws_make_frame(json.dumps({"type": "latency_pong", "timestamp": ts}), opcode=1))
                        elif mtype == 'latency_terminal':
                            pty_lat = session.measure_pty_latency()
                            sock.sendall(ws_make_frame(json.dumps({"type": "latency_terminal_result", "latency": round(pty_lat, 2)}), opcode=1))
                    except Exception:
                        pass
                elif opcode == 2:
                    session.write_input(payload)

        finally:
            session.detach_socket(sock)

    def handle_readonly_websocket(self, token: str, share_token: str, tab_id: str = None):
        """Bridges a read-only viewer WebSocket with a TerminalSession."""
        sock = self.connection
        sock.setblocking(True)
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        except Exception:
            pass

        session = self.server.terminals.get(token, tab_id)
        if not session:
            session = self.server.terminals.get(token, None)
        if not session:
            try:
                sock.close()
            except Exception:
                pass
            return

        self.server.shares.register_socket(share_token, sock)
        session.attach_readonly_socket(sock)

        last_ping_sent = time.time()

        try:
            while session.is_alive() and self.server.shares.validate(share_token):
                rlist, _, _ = select.select([sock], [], [], 5.0)

                now = time.time()
                if now - last_ping_sent > 20:
                    try:
                        sock.sendall(ws_make_frame(b"", opcode=9))
                        last_ping_sent = now
                    except Exception:
                        break

                if not rlist:
                    continue

                opcode, payload = ws_read_frame(sock)
                if opcode is None or opcode == 8:
                    break
                elif opcode == 9:
                    sock.sendall(ws_make_frame(payload, opcode=10))
                elif opcode == 10:
                    pass
                elif opcode == 1:
                    try:
                        msg = json.loads(payload.decode('utf-8', errors='ignore'))
                        mtype = msg.get('type')
                        if mtype == 'ping':
                            sock.sendall(ws_make_frame(json.dumps({"type": "pong"}), opcode=1))
                        elif mtype == 'latency_ping':
                            ts = msg.get('timestamp', 0)
                            sock.sendall(ws_make_frame(json.dumps({"type": "latency_pong", "timestamp": ts}), opcode=1))
                        # Note: resize, input, signals are strictly ignored for read-only viewers
                    except Exception:
                        pass
                elif opcode == 2:
                    # STRICTLY IGNORED: Binary terminal input rejected for read-only viewers
                    pass

        finally:
            self.server.shares.unregister_socket(share_token, sock)
            session.detach_readonly_socket(sock)
            try:
                sock.close()
            except Exception:
                pass

    def log_message(self, format, *args):
        pass


def run_server(port: int, plain_password: str = None, salt_hex: str = None, hash_hex: str = None, shell: str = None, title: str = None):
    if not plain_password and not hash_hex:
        salt_hex, hash_hex = PasswordManager.load_stored_credentials()

    server = ThreadedHTTPServer(('127.0.0.1', port), FireSSHServerHandler)
    server.plain_password = plain_password
    server.salt_hex = salt_hex
    server.hash_hex = hash_hex
    server.target_shell = shell
    server.title = title.strip() if title else ""
    server.rate_limiter = RateLimiter()
    server.sessions = SessionManager()
    server.terminals = TerminalSessionManager()
    server.shares = ShareTokenManager()
    server.security_events = SecurityEventManager()

    def _shutdown_handler(signum, frame):
        try:
            close_data = {
                "type": "session_closed",
                "reason": "SSH session closed via 'fire ssh close'",
                "message": "This remote web terminal session was closed (fire ssh close)."
            }
            payload = json.dumps(close_data).encode('utf-8')
            msg_frame = ws_make_frame(payload, opcode=1)
            close_frame = ws_make_frame(struct.pack("!H", 1000) + b"Session closed", opcode=8)

            with server.terminals.lock:
                for sess in list(server.terminals.sessions.values()):
                    with sess.sock_lock:
                        for s in list(sess.interactive_socks):
                            try:
                                s.sendall(msg_frame)
                                s.sendall(close_frame)
                            except Exception:
                                pass
                        for ro in list(sess.readonly_socks):
                            try:
                                ro.sendall(msg_frame)
                                ro.sendall(close_frame)
                            except Exception:
                                pass
            time.sleep(0.15)
        except Exception:
            pass
        sys.exit(0)

    try:
        signal.signal(signal.SIGTERM, _shutdown_handler)
        signal.signal(signal.SIGINT, _shutdown_handler)
    except Exception:
        pass

    print(json.dumps({
        "status": "ready",
        "port": port,
        "title": server.title,
        "auth_configured": bool(plain_password or hash_hex),
        "shell": shell or os.environ.get('SHELL', '/bin/bash')
    }), flush=True)

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.terminals.stop()
        server.server_close()


# ==================== CLI ENTRYPOINT ====================

def main():
    import argparse
    parser = argparse.ArgumentParser(description="Fire PM Remote Terminal Engine")
    subparsers = parser.add_subparsers(dest="command")

    p_start = subparsers.add_parser("start", help="Start web terminal server")
    p_start.add_argument("--port", type=int, default=DEFAULT_PORT, help="Port to bind (127.0.0.1)")
    p_start.add_argument("--password", type=str, help="Plaintext session password")
    p_start.add_argument("--pass-stdin", action="store_true", help="Read plaintext password from stdin")
    p_start.add_argument("--salt", type=str, help="Salt hex for PBKDF2 hash")
    p_start.add_argument("--hash", type=str, help="Hash hex for PBKDF2 verification")
    p_start.add_argument("--shell", type=str, help="Target shell executable")
    p_start.add_argument("--title", type=str, default="", help="Web terminal session title")
    p_start.add_argument("--name", "-n", type=str, default="", help="Web terminal session name (alias for title)")

    p_hash = subparsers.add_parser("hash-password", help="Hash password using PBKDF2-HMAC-SHA256")
    p_hash.add_argument("password", type=str, help="Plaintext password to hash")
    p_hash.add_argument("--save", action="store_true", help="Save hashed password to /etc/fire-pm/ssh-auth.json")

    p_check = subparsers.add_parser("check-password", help="Verify password against salt and hash")
    p_check.add_argument("password", type=str, help="Plaintext password")
    p_check.add_argument("salt", type=str, help="Salt hex")
    p_check.add_argument("hash", type=str, help="Hash hex")

    p_title = subparsers.add_parser("title", help="Update web terminal session title")
    p_title.add_argument("new_title", type=str, help="New session title")
    p_title.add_argument("--port", type=int, default=DEFAULT_PORT, help="Port of running session")

    args = parser.parse_args()

    if args.command == "hash-password":
        salt, hsh = PasswordManager.hash_password(args.password)
        if args.save:
            PasswordManager.save_credentials(salt, hsh)
            print(json.dumps({"success": True, "saved": True, "path": PasswordManager.get_auth_file_path(), "salt": salt, "hash": hsh}))
        else:
            print(json.dumps({"success": True, "salt": salt, "hash": hsh}))

    elif args.command == "check-password":
        valid = PasswordManager.verify(args.password, args.salt, args.hash)
        print(json.dumps({"valid": valid}))

    elif args.command == "start":
        plain_pw = args.password
        if getattr(args, "pass_stdin", False):
            try:
                plain_pw = sys.stdin.readline().rstrip('\r\n')
            except Exception:
                plain_pw = None
        session_title = args.title or getattr(args, "name", None) or None
        run_server(args.port, plain_password=plain_pw, salt_hex=args.salt, hash_hex=args.hash, shell=args.shell, title=session_title)

    elif args.command == "title":
        import urllib.request
        url = f"http://127.0.0.1:{args.port}/api/title"
        req = urllib.request.Request(
            url,
            data=json.dumps({"title": args.new_title}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST"
        )
        try:
            with urllib.request.urlopen(req, timeout=3) as r:
                res = json.loads(r.read().decode("utf-8"))
                print(json.dumps(res))
        except Exception as e:
            print(json.dumps({"success": False, "error": str(e)}))

    else:
        parser.print_help()


if __name__ == "__main__":
    main()
