"""Tests for HTTP stat batching, in-flight dedup/caching, server listen backlog, and nano tab-title locking."""

import json
import os
import re
import subprocess
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))
from fire_ssh import (  # noqa: E402
    HTML_TEMPLATE,
    ThreadedHTTPServer,
    compute_dir_suggest,
    compute_path_stat,
    compute_path_stat_batch,
)


class TestBackendStatBatchAndSuggest:
    """Verify shared backend stat, batch stat, directory suggest helpers, and listen backlog."""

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

    def test_http_batch_endpoint_and_server_backlog(self):
        assert ThreadedHTTPServer.request_queue_size >= 128
        import fire_ssh
        with open(fire_ssh.__file__, encoding="utf-8") as f:
            src = f.read()
        assert "elif parsed.path == '/api/stat/batch':" in src
        assert "wsRpcCall" not in src


class TestClientHttpBatchAndNanoTitleJS:
    """Verify client HTTP batching, caching, in-flight dedup, and nano title locking in Node."""

    @classmethod
    def setup_class(cls):
        suggest_match = re.search(
            r'(async function fetchSuggestData\(.*?\n    async function fetchDirListing\(.*?\n    \})',
            HTML_TEMPLATE,
            re.DOTALL,
        )
        assert suggest_match is not None, "Could not extract fetchSuggestData + fetchDirListing block"

        stat_match = re.search(
            r'(const cwdEntriesCache = new Map\(\);.*?\n    function openTabWithCommand\(.*?\n    \})',
            HTML_TEMPLATE,
            re.DOTALL,
        )
        assert stat_match is not None, "Could not extract stat batch + quoteShellArg + openTabWithCommand block"

        cls.js_bundle = suggest_match.group(1) + "\n" + stat_match.group(1)

    def _run_node(self, body_js: str):
        prelude = r"""
        let activeTabId = 'tab-1';
        let sessionToken = 'tok-test';
        globalThis.window = { IS_READONLY: false };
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

    def test_http_stat_batch_caching_and_suggest_dedup(self):
        out = self._run_node(r"""
        const calls = [];
        globalThis.fetch = async (url, opts) => {
          calls.push({ url, method: (opts && opts.method) || 'GET', body: opts && opts.body ? JSON.parse(opts.body) : null });
          if (url.startsWith('/api/stat/batch')) {
            const paths = (opts && opts.body ? JSON.parse(opts.body).paths : []) || [];
            const results = {};
            paths.forEach(p => {
              results[p] = { success: true, exists: p !== 'nope.txt', path: `/root/${p}` };
            });
            return { ok: true, async json() { return { success: true, results }; } };
          }
          if (url.startsWith('/api/suggest')) {
            await new Promise(r => setTimeout(r, 10));
            return { ok: true, status: 200, async json() { return { success: true, items: [{ name: 'README.md', is_dir: false }] }; } };
          }
          return { ok: false, status: 404, async json() { return {}; } };
        };

        await fetchPathStatBatch(['README.md', 'nope.txt', 'README.md'], 'tab-1');
        // Cached hits should NOT fire extra HTTP calls
        const s1 = await fetchPathStat('README.md', 'tab-1');
        const s2 = await fetchPathStat('nope.txt', 'tab-1');
        // Concurrent fetchCwdEntries should share 1 in-flight /api/suggest request
        const [c1, c2] = await Promise.all([fetchCwdEntries('tab-1'), fetchCwdEntries('tab-1')]);

        return {
          callCount: calls.length,
          calls,
          s1Exists: s1 && s1.exists,
          s2Exists: s2 && s2.exists,
          cwdHasReadme: c1.has('README.md') && c2.has('README.md'),
        };
        """)
        assert out["callCount"] == 2
        assert out["calls"][0]["url"].startswith("/api/stat/batch")
        assert out["calls"][0]["method"] == "POST"
        assert out["calls"][0]["body"]["paths"] == ["README.md", "nope.txt"]
        assert out["calls"][1]["url"].startswith("/api/suggest")
        assert out["s1Exists"] is True
        assert out["s2Exists"] is False
        assert out["cwdHasReadme"] is True

    def test_cwd_entries_seed_path_stat_cache_until_cd(self):
        out = self._run_node(r"""
        const calls = [];
        globalThis.fetch = async (url) => {
          calls.push(url);
          if (url.startsWith('/api/suggest')) {
            return {
              ok: true,
              status: 200,
              async json() {
                return {
                  success: true,
                  cwd: '/root/fire-pm',
                  items: [
                    { name: 'README.md', is_dir: false },
                    { name: 'app', is_dir: true },
                  ],
                };
              },
            };
          }
          return { ok: false, status: 404, async json() { return {}; } };
        };

        await fetchCwdEntries('tab-1');
        // Pressing Enter (scheduleCwdEntriesRefresh) must NOT clear CWD cache
        scheduleCwdEntriesRefresh('tab-1');
        const readmeStat = getCachedPathStat('README.md', 'tab-1');
        const appDirStat = getCachedPathStat('app/', 'tab-1');
        const absReadmeStat = getCachedPathStat('/root/fire-pm/README.md', 'tab-1');
        // Hover/fetchPathStat on cached CWD entries must make 0 extra HTTP requests
        const fetchedReadme = await fetchPathStat('README.md', 'tab-1');

        clearTabPathCaches('tab-1');
        const afterCd = getCachedPathStat('README.md', 'tab-1');

        return {
          callCount: calls.length,
          readmeExists: !!(readmeStat && readmeStat.exists && readmeStat.is_file),
          appIsDir: !!(appDirStat && appDirStat.exists && appDirStat.is_dir),
          absPath: absReadmeStat && absReadmeStat.path,
          fetchedSame: !!(fetchedReadme && fetchedReadme.path === '/root/fire-pm/README.md'),
          afterCdIsNull: afterCd === null,
        };
        """)
        assert out["callCount"] == 1
        assert out["readmeExists"] is True
        assert out["appIsDir"] is True
        assert out["absPath"] == "/root/fire-pm/README.md"
        assert out["fetchedSame"] is True
        assert out["afterCdIsNull"] is True

    def test_nano_tab_title_lock_and_quote_shell_arg(self):
        out = self._run_node(r"""
        const t = createNewTab('edit README.md');
        t.lockedTitle = 'edit README.md';
        t.awaitingCommandStart = true;
        t.commandRunning = false;

        const ch1 = applyServerTabTitle(t, 'bash');
        const titleAfterBash = t.title;

        const ch2 = applyServerTabTitle(t, 'nano');
        const titleAfterNano = t.title;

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

    def test_setup_tab_events_enter_sends_ws_data(self):
        match = re.search(
            r'(function isTerminalQueryResponse\(data\).*?\n    function setupTabEvents\(tab\) \{.*?\n    \})\n',
            HTML_TEMPLATE,
            re.DOTALL,
        )
        assert match is not None, "Could not extract isTerminalQueryResponse + setupTabEvents block"
        setup_js = match.group(1)
        assert re.search(r'\btabId\b', setup_js) is None, "setupTabEvents must use tab.id, not undeclared tabId"

        out = self._run_node(setup_js + r"""
        const WebSocket = { OPEN: 1 };
        let ctrlSticky = false;
        let altSticky = false;
        let shiftSticky = false;
        const refreshedTabs = [];
        function scheduleCwdEntriesRefresh(id) { refreshedTabs.push(id); }

        let onDataCb = null;
        const sent = [];
        const tab = {
          id: 'tab-1',
          index: 1,
          title: 'bash',
          mountEl: { addEventListener() {} },
          socket: {
            readyState: 1,
            send(payload) {
              sent.push(new TextDecoder().decode(payload));
            },
          },
          term: {
            cols: 80,
            rows: 24,
            onBell() {},
            attachCustomKeyEventHandler() {},
            onSelectionChange() {},
            onTitleChange() {},
            onData(cb) { onDataCb = cb; },
          },
        };

        setupTabEvents(tab);
        onDataCb('echo hi');
        onDataCb('\r');
        return { refreshedTabs, sent };
        """)
        assert out["refreshedTabs"] == ["tab-1"]
        assert out["sent"] == ["echo hi", "\r"]

    def test_gallery_preload_caches_back_and_forward_five_images(self):
        match = re.search(
            r'(let currentPreviewFolder = \'\';.*?\n    function navigateImagePreview\(delta\) \{.*?\n    \})',
            HTML_TEMPLATE,
            re.DOTALL,
        )
        assert match is not None, "Could not extract imagePreloadCache + preloadGalleryImages block"
        gallery_js = match.group(1)

        out = self._run_node(gallery_js + r"""
        const preloadedUrls = [];
        globalThis.Image = class {
          set src(u) {
            preloadedUrls.push(u);
            if (this.onload) this.onload();
          }
        };
        function buildImageUrl(p, tabId) { return `/api/preview?file=${encodeURIComponent(p)}&tab=${tabId}`; }
        const opened = [];
        function openImagePreviewModal(p, tabId, dir, skipFolderFetch) {
          opened.push({ p, tabId, dir, skipFolderFetch });
        }
        const document = { getElementById() { return null; } };

        const mediaList = Array.from({ length: 15 }, (_, i) => ({
          name: `img${i}.png`,
          fullPath: `/root/assets/img${i}.png`,
          isImage: true,
        }));
        currentPreviewFolder = '/root/assets';
        currentPreviewTabId = 'tab-1';
        currentPreviewFolderMediaList = mediaList;
        currentPreviewMediaIndex = 7;

        preloadGalleryImages(mediaList, 7, 'tab-1', 5);
        navigateImagePreview(1);

        const cachedFiles = preloadedUrls.map(u => decodeURIComponent(u.split('file=')[1].split('&')[0]));
        return {
          fetchedCount: preloadedUrls.length,
          cachedFiles,
          opened,
        };
        """)
        # Center is 7: forward 5 -> 8..12, back 5 -> 6..2; navigateImagePreview(1) -> center 8 also preloads 13
        assert "/root/assets/img12.png" in out["cachedFiles"]
        assert "/root/assets/img2.png" in out["cachedFiles"]
        assert "/root/assets/img13.png" in out["cachedFiles"]
        assert out["opened"][0] == {
            "p": "/root/assets/img8.png",
            "tabId": "tab-1",
            "dir": "/root/assets",
            "skipFolderFetch": True,
        }
