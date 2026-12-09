"""Tests for floating interactive editor terminal and IDE-like variable/identifier suggest."""

import json
import os
import re
import subprocess
import sys
from unittest.mock import MagicMock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))
from fire_ssh import HTML_TEMPLATE, TerminalSessionManager  # noqa: E402


class TestFloatingTerminalBackendIsolation:
    """Verify float-* auxiliary sessions stay isolated from main tab syncing."""

    def test_float_session_excluded_from_list_tabs_and_broadcasts(self):
        mgr = TerminalSessionManager()
        mgr.stop()
        broadcasts = []
        mgr.broadcast_all = lambda data: broadcasts.append(data)

        fake_main = MagicMock()
        fake_main.is_alive.return_value = True
        fake_main.active_cmd_name = "bash"
        fake_main.last_reported_comm = "bash"
        fake_main.get_cwd.return_value = "/root"

        fake_float = MagicMock()
        fake_float.is_alive.return_value = True
        fake_float.active_cmd_name = "bash"
        fake_float.last_reported_comm = "bash"
        fake_float.get_cwd.return_value = "/root/fire-pm"

        with mgr.lock:
            mgr.sessions["tab-1"] = fake_main
            mgr.sessions["float-editor-term"] = fake_float

        tabs = mgr.list_tabs("tok-1")
        assert [t["id"] for t in tabs] == ["tab-1"]

        # Existing float session returns without tabs_changed
        assert mgr.get_or_create("tok-1", "float-editor-term") is fake_float
        assert broadcasts == []

        # Removing float session closes it without broadcasting tabs_changed
        mgr.remove("tok-1", "float-editor-term")
        fake_float.close.assert_called_once()
        assert broadcasts == []
        assert [t["id"] for t in mgr.list_tabs("tok-1")] == ["tab-1"]


class TestFloatingTerminalAndSuggestDOM:
    """Verify HTML/CSS structure and inline JS syntax in HTML_TEMPLATE."""

    def test_inline_scripts_pass_node_syntax_check(self, tmp_path):
        scripts = re.findall(r"<script(?:\s[^>]*)?>(.*?)</script>", HTML_TEMPLATE, re.DOTALL | re.IGNORECASE)
        inline_scripts = [s for s in scripts if s.strip()]
        assert inline_scripts, "Expected inline <script> block in HTML_TEMPLATE"
        for idx, code in enumerate(inline_scripts):
            js_file = tmp_path / f"inline_{idx}.js"
            js_file.write_text(code, encoding="utf-8")
            proc = subprocess.run(["node", "--check", str(js_file)], capture_output=True, text=True)
            assert proc.returncode == 0, f"JS syntax error in inline script #{idx}: {proc.stderr}"

    def test_floating_terminal_and_suggest_elements_present(self):
        expected_ids = [
            'id="file-modal-term-btn"',
            'id="floating-terminal-panel"',
            'id="floating-term-header"',
            'id="floating-term-dot"',
            'id="floating-term-status"',
            'id="floating-term-cd-btn"',
            'id="floating-term-min-btn"',
            'id="floating-term-restart-btn"',
            'id="floating-term-body"',
            'id="floating-term-mount"',
            'id="floating-term-resize-e"',
            'id="floating-term-resize-s"',
            'id="floating-term-resize-se"',
            'id="editor-suggest-popup"',
            'id="editor-suggest-list"',
        ]
        for eid in expected_ids:
            assert eid in HTML_TEMPLATE, f"Missing element {eid}"

        for css_token in [
            "#floating-terminal-panel.is-minimized",
            ".floating-term-resize-handle",
            ".editor-suggest-item.is-active",
            ".editor-suggest-kind-var",
            ".editor-suggest-kind-fn",
        ]:
            assert css_token in HTML_TEMPLATE, f"Missing CSS rule {css_token}"

    def test_focus_copy_paste_and_shortcut_isolation_present(self):
        assert "activeEl.closest('#floating-terminal-panel')" in HTML_TEMPLATE
        assert "active.closest('#floating-terminal-panel')" in HTML_TEMPLATE
        assert "if (isModalEditing && isEditorSuggestOpen())" in HTML_TEMPLATE
        assert "if (openFileModal && !openFileModal.classList.contains('hidden'))" in HTML_TEMPLATE
        assert HTML_TEMPLATE.count("e.key === 'F12' || e.keyCode === 123") >= 2


class TestEditorSuggestAndFloatingTermJSBehavior:
    """Execute extracted JS functions under Node.js to verify behavior."""

    @classmethod
    def setup_class(cls):
        suggest_match = re.search(
            r'(let isModalEditing = false;.*?\n    function onModalEditorInput\(\) \{.*?\n    \})',
            HTML_TEMPLATE,
            re.DOTALL,
        )
        assert suggest_match is not None, "Could not extract editor suggest JS block"

        float_match = re.search(
            r"(const FLOAT_TERM_TAB_ID = 'float-editor-term';.*?\n    async function restartFloatingTerminal\(\) \{.*?\n    \})",
            HTML_TEMPLATE,
            re.DOTALL,
        )
        assert float_match is not None, "Could not extract floating terminal JS block"

        cls.js_bundle = suggest_match.group(1) + "\n" + float_match.group(1)

    def _run_node(self, body_js: str):
        prelude = r"""
        const _store = {};
        globalThis.localStorage = {
          getItem(k) { return Object.prototype.hasOwnProperty.call(_store, k) ? _store[k] : null; },
          setItem(k, v) { _store[k] = String(v); },
          removeItem(k) { delete _store[k]; },
        };
        globalThis.window = {
          innerWidth: 1280,
          innerHeight: 800,
          IS_READONLY: false,
          location: { protocol: 'https:', host: 'example.test' },
          getComputedStyle() {
            return {
              fontFamily: 'monospace',
              fontSize: '13px',
              fontWeight: '400',
              letterSpacing: 'normal',
              lineHeight: '24px',
              paddingTop: '0px',
              paddingRight: '16px',
              paddingBottom: '0px',
              paddingLeft: '16px',
              tabSize: '2',
              boxSizing: 'border-box',
              width: '600px',
            };
          },
          addEventListener() {},
          removeEventListener() {},
        };
        globalThis.WebSocket = { OPEN: 1, CONNECTING: 0 };
        let currentModalFilePath = '/root/fire-pm/app/sample.py';
        let currentModalIsDir = false;
        let sessionToken = 'tok-123';
        let currentFontSize = 14;
        function getLanguageFromPath(p) {
          if (p && p.endsWith('.py')) return 'python';
          if (p && p.endsWith('.js')) return 'javascript';
          return null;
        }
        function renderModalCodeContent() {}
        function cancelFileModalEditor() {}
        function saveModalFile() {}
        function showToast() {}
        const _elements = new Map();
        function makeEl(id) {
          const cls = new Set(['hidden']);
          const el = {
            id,
            value: '',
            textContent: '',
            innerHTML: '',
            selectionStart: 0,
            selectionEnd: 0,
            scrollWidth: 600,
            offsetWidth: 230,
            offsetHeight: 160,
            children: [],
            style: {},
            dataset: {},
            parentElement: null,
            classList: {
              add(...a) { a.forEach(c => cls.add(c)); },
              remove(...a) { a.forEach(c => cls.delete(c)); },
              contains(c) { return cls.has(c); },
            },
            appendChild(ch) { this.children.push(ch); ch.parentElement = this; return ch; },
            focus() {},
          };
          _elements.set(id, el);
          return el;
        }
        ['file-modal-code-editor', 'editor-suggest-popup', 'editor-suggest-list', 'file-modal-viewport',
         'floating-terminal-panel', 'floating-term-dot', 'floating-term-status', 'file-modal-term-btn',
         'floating-term-min-btn'].forEach(makeEl);
        globalThis.document = {
          activeElement: _elements.get('file-modal-code-editor'),
          getElementById(id) { return _elements.get(id) || null; },
          createElement(tag) {
            return {
              tagName: tag.toUpperCase(),
              style: {},
              dataset: {},
              children: [],
              className: '',
              textContent: '',
              offsetLeft: 40,
              offsetTop: 48,
              appendChild(ch) { this.children.push(ch); return ch; },
              setAttribute() {},
              scrollIntoView() {},
            };
          },
        };
        """
        full_js = prelude + "\n" + self.js_bundle + "\n" + body_js
        proc = subprocess.run(["node", "-e", full_js], capture_output=True, text=True)
        assert proc.returncode == 0, f"Node failed: {proc.stderr}\nStdout: {proc.stdout}"
        return json.loads(proc.stdout.strip())

    def test_collect_editor_suggestions_ranks_local_identifiers_and_keywords(self):
        out = self._run_node(r"""
        const code = [
          'max_retries = 5',
          'def fetch_user_profile(user_id):',
          '    user_name = "ada"',
          '    return user_',
        ].join('\n');
        const cursor = code.length;
        const res = collectEditorSuggestions(code, cursor, 'python', false);

        const shortAuto = collectEditorSuggestions('u', 1, 'python', false);
        const manualSrc = 'def my_func():\n    m';
        const shortManual = collectEditorSuggestions(manualSrc, manualSrc.length, 'python', true);
        const kwMatch = collectEditorSuggestions('retu', 4, 'python', false);
        const dotSrc = 'obj.user_name = 1\nobj.u';
        const dotMatch = collectEditorSuggestions(dotSrc, dotSrc.length, 'python', false);

        console.log(JSON.stringify({
          resNames: res.items.map(i => i.name),
          resKinds: res.items.map(i => i.kind),
          shortAutoLen: shortAuto.items.length,
          shortManualNames: shortManual.items.map(i => i.name),
          kwNames: kwMatch.items.map(i => i.name),
          dotNames: dotMatch.items.map(i => i.name),
        }));
        """)
        assert "user_name" in out["resNames"]
        assert out["resNames"][0] == "user_name"
        assert "user_id" in out["resNames"]
        assert out["shortAutoLen"] == 0
        assert "my_func" in out["shortManualNames"]
        assert "return" in out["kwNames"]
        assert "user_name" in out["dotNames"]

    def test_accept_editor_suggest_replaces_prefix_and_closes_popup(self):
        out = self._run_node(r"""
        isModalEditing = true;
        const editor = document.getElementById('file-modal-code-editor');
        editor.value = 'const totalCount = 10;\nconsole.log(tot);';
        const pos = editor.value.indexOf('tot)') + 3;
        editor.selectionStart = editor.selectionEnd = pos;
        updateEditorSuggestFromInput(false);
        const popupOpenBefore = isEditorSuggestOpen();
        const accepted = acceptEditorSuggestSelection();
        console.log(JSON.stringify({
          popupOpenBefore,
          accepted,
          valueAfter: editor.value,
          cursorAfter: editor.selectionStart,
          popupOpenAfter: isEditorSuggestOpen(),
        }));
        """)
        assert out["popupOpenBefore"] is True
        assert out["accepted"] is True
        assert out["valueAfter"] == "const totalCount = 10;\nconsole.log(totalCount);"
        assert out["cursorAfter"] == len("const totalCount = 10;\nconsole.log(totalCount")
        assert out["popupOpenAfter"] is False

    def test_clamp_floating_term_rect_and_cd_escaping(self):
        out = self._run_node(r"""
        const clamped = clampFloatingTermRect({ left: -200, top: 5000, width: 9999, height: 40 });
        const sent = [];
        floatingTermSocket = {
          readyState: 1,
          send(payload) { sent.push(JSON.parse(payload)); },
        };
        currentModalFilePath = "/tmp/my'dir/test.py";
        currentModalIsDir = false;
        cdFloatingTerminalToFileDir();

        currentModalFilePath = "/var/log/nginx";
        currentModalIsDir = true;
        cdFloatingTerminalToFileDir();

        console.log(JSON.stringify({ clamped, sent }));
        """)
        assert out["clamped"]["left"] >= 8
        assert out["clamped"]["width"] <= 1280 - 16
        assert out["clamped"]["height"] >= 180
        assert out["clamped"]["top"] <= 800 - 44 - 8
        assert out["sent"][0]["data"] == "cd '/tmp/my'\\''dir'\r"
        assert out["sent"][1]["data"] == "cd '/var/log/nginx'\r"
