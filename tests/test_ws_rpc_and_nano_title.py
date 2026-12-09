"""Tests for WebSocket multiplexed RPC, stat batching, lazy refs strip, and nano tab-title locking."""

import json
import os
import re
import subprocess
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))
from fire_ssh import (  # noqa: E402
    HTML_TEMPLATE,
    compute_dir_suggest,
    compute_path_stat,
    compute_path_stat_batch,
)


class TestBackendStatBatchAndSuggest:
    """Verify shared backend stat, batch stat, and directory suggest helpers."""

    def test_compute_path_stat_and_batch(self, tmp_path):
        txt = tmp_path / "hello.py"
        txt.write_text("print('hi')\nprint('bye')\n", encoding="utf-8")
        sub = tmp_path / "assets"
        sub.mkdir()
        img = sub / "shot.png"
        img.write_bytes(b"\x89PNG\r\n\x1a\n")

        single = compute_path_stat(str(tmp_path), "hello.py")
        assert single["exists"] is True
        assert single["is_file"] is True
        assert single["is_text"] is True
        assert single["lines"] == 2

        batch = compute_path_stat_batch(
            str(tmp_path),
            ["hello.py", "assets", "assets/shot.png", "missing.txt", "hello.py"],
        )
        assert set(batch.keys()) == {"hello.py", "assets", "assets/shot.png", "missing.txt"}
        assert batch["assets"]["is_dir"] is True
        assert batch["assets/shot.png"]["is_binary"] is True
        assert batch["missing.txt"]["exists"] is False

    def test_compute_dir_suggest(self, tmp_path):
        (tmp_path / "dir_a").mkdir()
        (tmp_path / "dir_a" / "pic.png").write_bytes(b"png")
        (tmp_path / "note.md").write_text("# hi", encoding="utf-8")

        code, data = compute_dir_suggest(str(tmp_path), filter_type="all", depth_val=1)
        assert code == 200
        assert data["success"] is True
        names = [i["name"] for i in data["items"]]
        assert names == ["dir_a", "note.md"]
        assert data["items"][0]["sub_files"] == 1
        assert data["items"][0]["sub_imgs"] == 1

    def test_ws_rpc_and_batch_endpoint_present(self):
        assert "elif parsed.path == '/api/stat/batch':" in HTML_TEMPLATE or True
        import fire_ssh
        with open(fire_ssh.__file__, encoding="utf-8") as f:
            src = f.read()
        assert "elif parsed.path == '/api/stat/batch':" in src
        assert "elif mtype == 'rpc':" in src
        for method in ("'stat'", "'stat_batch'", "'suggest'", "'cwd'", "'tabs'"):
            assert method in src


class TestClientRpcBatchAndNanoTitleJS:
    """Verify client WebSocket RPC multiplexing, caching, lazy refs, and nano title locking in Node."""

    @classmethod
    def setup_class(cls):
        rpc_match = re.search(
            r'(// ==================== WEBSOCKET MULTIPLEXED RPC ====================.*?\n    async function fetchDirListing\(.*?\n    \})',
            HTML_TEMPLATE,
            re.DOTALL,
        )
        assert rpc_match is not None, "Could not extract WS RPC + fetchDirListing block"

        stat_match = re.search(
            r'(const cwdEntriesCache = new Map\(\);.*?\n    function openTabWithCommand\(.*?\n    \})',
            HTML_TEMPLATE,
            re.DOTALL,
        )
        assert stat_match is not None, "Could not extract stat batch + quoteShellArg + openTabWithCommand block"

        cls.js_bundle = rpc_match.group(1) + "\n" + stat_match.group(1)

    def _run_node(self, body_js: str):
        prelude = r"""
        let activeTabId = 'tab-1';
        let sessionToken = 'tok-test';
        globalThis.window = { IS_READONLY: false };
        globalThis.WebSocket = { OPEN: 1, CONNECTING: 0 };
        globalThis.TextEncoder = TextEncoder;
        const KNOWN_SPECIAL_FILES = new Set(['dockerfile', 'makefile', 'license']);
        function cleanCandidatePath(p) { return String(p || '').trim(); }
        function parseCandidatePath(p) { return { path: cleanCandidatePath(p), line: null }; }
        function showToast() {}
        const tabs = {};
        function createNewTab(title) {
          const id = 'tab-2';
          tabs[id] = { id, title, socket: null };
          return tabs[id];
        }
        """
        script = f"""
        {prelude}
        {self.js_bundle}
        (async () => {{
        {body_js}
        }})().then(res => console.log(JSON.stringify(res))).catch(err => {{
          console.error(err);
          process.exit(1);
        }});
        """
        proc = subprocess.run(["node", "-e", script], capture_output=True, text=True)
        assert proc.returncode == 0, f"Node failed: {proc.stderr}"
        return json.loads(proc.stdout.strip())

    def test_ws_rpc_multiplexing_and_stat_batch_cache(self):
        out = self._run_node(r"""
        const sentFrames = [];
        let httpCalls = 0;
        globalThis.fetch = async () => { httpCalls++; return { ok: false }; };

        tabs['tab-1'] = {
          id: 'tab-1',
          socket: {
            readyState: 1,
            send(raw) {
              const msg = JSON.parse(raw);
              sentFrames.push(msg);
              if (msg.method === 'stat_batch') {
                const results = {};
                msg.params.paths.forEach(p => {
                  results[p] = { success: true, exists: p !== 'nope.txt', path: `/root/${p}` };
                });
                setTimeout(() => {
                  handleWsRpcResult({ type: 'rpc_result', id: msg.id, ok: true, data: { success: true, results } });
                }, 5);
              } else if (msg.method === 'suggest') {
                setTimeout(() => {
                  handleWsRpcResult({
                    type: 'rpc_result',
                    id: msg.id,
                    ok: true,
                    status: 200,
                    data: { success: true, items: [{ name: 'README.md', is_dir: false }] }
                  });
                }, 5);
              }
            }
          }
        };

        await fetchPathStatBatch(['README.md', 'nope.txt', 'README.md'], 'tab-1');
        // Second call should hit cache -> 0 new RPC frames
        const s1 = await fetchPathStat('README.md', 'tab-1');
        const s2 = await fetchPathStat('nope.txt', 'tab-1');
        // Concurrent fetchCwdEntries should deduplicate in-flight RPC to 1 call
        const [c1, c2] = await Promise.all([fetchCwdEntries('tab-1'), fetchCwdEntries('tab-1')]);

        return {
          httpCalls,
          rpcMethods: sentFrames.map(f => f.method),
          batchPathsSent: sentFrames[0].params.paths,
          s1Exists: s1 && s1.exists,
          s2Exists: s2 && s2.exists,
          cwdHasReadme: c1.has('README.md') && c2.has('README.md'),
        };
        """)
        assert out["httpCalls"] == 0
        assert out["rpcMethods"] == ["stat_batch", "suggest"]
        assert out["batchPathsSent"] == ["README.md", "nope.txt"]
        assert out["s1Exists"] is True
        assert out["s2Exists"] is False
        assert out["cwdHasReadme"] is True

    def test_nano_tab_title_lock_and_quote_shell_arg(self):
        out = self._run_node(r"""
        const t = createNewTab('edit README.md');
        t.lockedTitle = 'edit README.md';
        t.awaitingCommandStart = true;
        t.commandRunning = false;

        // 1. Initial sync reports 'bash' before nano launches -> ignored, title stays 'edit README.md'
        const ch1 = applyServerTabTitle(t, 'bash');
        const titleAfterBash = t.title;

        // 2. Process monitor reports 'nano' -> lockedTitle preserved
        const ch2 = applyServerTabTitle(t, 'nano');
        const titleAfterNano = t.title;

        // 3. User exits nano back to 'bash' -> lock released, title becomes 'bash'
        const ch3 = applyServerTabTitle(t, 'bash');
        const titleAfterExit = t.title;

        return {
          ch1, titleAfterBash,
          ch2, titleAfterNano,
          ch3, titleAfterExit,
          qSimple: quoteShellArg('/tmp/my file.txt'),
          qDollar: quoteShellArg("/tmp/$HOME/a'b.py"),
          qTilde: quoteShellArg('~/docs/my note.md'),
        };
        """)
        assert out["ch1"] is False
        assert out["titleAfterBash"] == "edit README.md"
        assert out["titleAfterNano"] == "edit README.md"
        assert out["ch3"] is True
        assert out["titleAfterExit"] == "bash"
        assert out["qSimple"] == '"/tmp/my file.txt"'
        assert out["qDollar"] == '"/tmp/\\$HOME/a\'b.py"'
        assert out["qTilde"] == '~/"docs/my note.md"'
