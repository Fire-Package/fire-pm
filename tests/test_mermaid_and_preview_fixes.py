"""Tests for Mermaid diagram rendering, image reference detection, Hide Headers toggle, and collapsible refs strip."""

import json
import os
import re
import subprocess
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))
from fire_ssh import HTML_TEMPLATE  # noqa: E402


class TestMermaidAndPreviewDOM:
    """Verify Mermaid CDN, Hide Headers button, clickable refs header, and CSS rules."""

    def test_mermaid_and_hide_headers_assets_present(self):
        assert "mermaid@" in HTML_TEMPLATE
        for eid in [
            'id="file-modal-hide-headers-btn"',
            'id="file-modal-hide-headers-label"',
            'id="file-modal-refs-header"',
        ]:
            assert eid in HTML_TEMPLATE, f"Missing element {eid}"

        for css_rule in [
            "#file-content-modal.hide-image-headers .md-embedded-image-bar",
            ".md-badge-img",
            ".md-mermaid-card",
            ".md-mermaid-diagram",
            ".md-mermaid-src-toggle",
        ]:
            assert css_rule in HTML_TEMPLATE, f"Missing CSS rule {css_rule}"

        assert 'onclick="toggleFileRefsStripExpanded()"' in HTML_TEMPLATE
        assert 'id="file-modal-refs-body" class="hidden' in HTML_TEMPLATE


class TestMermaidAndPreviewJSBehavior:
    """Execute extracted preview/mermaid/refs JS helpers under Node.js."""

    @classmethod
    def setup_class(cls):
        hover_match = re.search(
            r'(const BLOCKED_EXTENSIONS = new Set\(.*?\n    function cleanCandidatePath\(.*?\n    \})',
            HTML_TEMPLATE,
            re.DOTALL,
        )
        assert hover_match is not None

        cat_match = re.search(r'(function getFileCategory\(.*?\n    \})', HTML_TEMPLATE, re.DOTALL)
        assert cat_match is not None

        build_url_match = re.search(r'(function buildImageUrl\(.*?\n    \})', HTML_TEMPLATE, re.DOTALL)
        assert build_url_match is not None

        preview_match = re.search(
            r'(let currentModalFilePath = \x27\x27;.*?\n    function getLanguageFromPath\(.*?\n    \})',
            HTML_TEMPLATE,
            re.DOTALL,
        )
        assert preview_match is not None

        tail_match = re.search(
            r'(function sanitizeMarkdownHtml\(.*?\n    async function enhanceCodeAndRefsPreview\(.*?\n    \})',
            HTML_TEMPLATE,
            re.DOTALL,
        )
        assert tail_match is not None

        cls.js_bundle = "\n".join([
            hover_match.group(1),
            cat_match.group(1),
            build_url_match.group(1),
            preview_match.group(1),
            tail_match.group(1),
        ])

    def _run_node(self, body_js: str):
        prelude = r"""
        const _store = {};
        globalThis.localStorage = {
          getItem(k) { return Object.prototype.hasOwnProperty.call(_store, k) ? _store[k] : null; },
          setItem(k, v) { _store[k] = String(v); },
          removeItem(k) { delete _store[k]; },
        };
        let activeTabId = 'tab-1';
        let sessionToken = 'tok-test';
        let isModalEditing = false;
        function showToast() {}
        function openReferencedTargetFromModal() {}
        async function fetchPathStat() { return null; }

        function makeClassList(el) {
          const set = new Set();
          return {
            _set: set,
            add(...cls) { cls.forEach(c => { if (c) set.add(c); }); },
            remove(...cls) { cls.forEach(c => set.delete(c)); },
            contains(c) { return set.has(c); },
            toggle(c, force) {
              if (force === undefined) {
                if (set.has(c)) { set.delete(c); return false; }
                set.add(c); return true;
              }
              if (force) set.add(c); else set.delete(c);
              return Boolean(force);
            },
          };
        }

        const _dom = new Map();
        function makeEl(tag, id = '') {
          const classList = makeClassList();
          const el = {
            tagName: tag.toUpperCase(),
            attrs: id ? { id } : {},
            children: [],
            get childNodes() { return this.children; },
            parentNode: null,
            parentElement: null,
            textContent: '',
            innerHTML: '',
            style: {},
            dataset: {},
            classList,
            get className() { return Array.from(classList._set).join(' '); },
            set className(v) {
              classList._set.clear();
              String(v || '').split(/\s+/).filter(Boolean).forEach(c => classList.add(c));
            },
            setAttribute(k, v) { this.attrs[k] = String(v); },
            getAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : null; },
            removeAttribute(k) { delete this.attrs[k]; },
            appendChild(ch) { ch.parentNode = this; ch.parentElement = this; this.children.push(ch); return ch; },
            cloneNode() {
              const c = makeEl(this.tagName);
              c.textContent = this.textContent;
              c.innerHTML = this.innerHTML;
              c.attrs = Object.assign({}, this.attrs);
              return c;
            },
            replaceWith(node) {
              if (!this.parentNode) return;
              const idx = this.parentNode.children.indexOf(this);
              if (idx !== -1) {
                node.parentNode = this.parentNode;
                node.parentElement = this.parentNode;
                this.parentNode.children[idx] = node;
              }
            },
            remove() {
              if (!this.parentNode) return;
              const idx = this.parentNode.children.indexOf(this);
              if (idx !== -1) this.parentNode.children.splice(idx, 1);
            },
            closest(sel) {
              let cur = this;
              const tags = sel.split(',').map(s => s.trim().toLowerCase());
              while (cur) {
                if (tags.includes(cur.tagName.toLowerCase()) || (sel.startsWith('.') && cur.classList.contains(sel.slice(1)))) return cur;
                cur = cur.parentElement;
              }
              return null;
            },
            querySelector(sel) { return this.querySelectorAll(sel)[0] || null; },
            querySelectorAll(sel) {
              const out = [];
              const walk = (n) => {
                for (const ch of n.children) {
                  if (sel === 'pre > code.language-mermaid, pre > code.language-mmd') {
                    if (ch.tagName === 'CODE' && n.tagName === 'PRE' && (ch.classList.contains('language-mermaid') || ch.classList.contains('language-mmd'))) out.push(ch);
                  } else if (sel.startsWith('.')) {
                    if (ch.classList.contains(sel.slice(1))) out.push(ch);
                  } else if (sel === 'img') {
                    if (ch.tagName === 'IMG') out.push(ch);
                  } else if (sel === 'a[href]') {
                    if (ch.tagName === 'A' && ch.getAttribute('href') !== null) out.push(ch);
                  } else if (sel === 'picture source[srcset], img[srcset]') {
                    if ((ch.tagName === 'IMG' || (ch.tagName === 'SOURCE' && n.tagName === 'PICTURE')) && ch.getAttribute('srcset') !== null) out.push(ch);
                  } else if (sel === 'code') {
                    if (ch.tagName === 'CODE') out.push(ch);
                  }
                  walk(ch);
                }
              };
              walk(this);
              return out;
            },
          };
          if (id) _dom.set(id, el);
          return el;
        }
        ['file-content-modal', 'file-modal-hide-headers-btn', 'file-modal-hide-headers-label',
         'file-modal-refs-strip', 'file-modal-refs-body', 'file-modal-refs-toggle-btn'].forEach(id => {
          makeEl(id.includes('btn') ? 'button' : 'div', id);
        });
        globalThis.document = {
          getElementById(id) { return _dom.get(id) || null; },
          createElement(tag) { return makeEl(tag); },
          querySelectorAll() { return []; },
        };
        globalThis.window = { _mermaidInitialized: false, _markedHljsConfigured: false };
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

    def test_mermaid_block_preserved_and_rendered(self):
        out = self._run_node(r"""
        const renderedArgs = [];
        globalThis.mermaid = {
          initialize(cfg) { renderedArgs.push({ init: cfg }); },
          async render(id, src) {
            renderedArgs.push({ id, src });
            return { svg: `<svg id="${id}"><text>${src}</text></svg>` };
          },
        };
        const fallbackHtml = renderMarkdownFallback("```mermaid\nflowchart TD\n  A[Start] --> B[Done]\n```");
        const mdBody = document.createElement('div');
        const pre = document.createElement('pre');
        const code = document.createElement('code');
        code.classList.add('language-mermaid');
        code.textContent = "flowchart TD\n  A[Start] --> B[Done]";
        pre.appendChild(code);
        mdBody.appendChild(pre);

        await enhanceMarkdownPreview(mdBody, '/root/fire-pm/README.md', 'tab-1');
        const card = mdBody.querySelector('.md-mermaid-card');
        const diag = mdBody.querySelector('.md-mermaid-diagram');
        return {
          fallbackHtml,
          hasCard: Boolean(card),
          diagHtml: diag ? diag.innerHTML : '',
          renderedArgs,
        };
        """)
        assert '<pre><code class="language-mermaid">' in out["fallbackHtml"]
        assert "flowchart TD" in out["fallbackHtml"]
        assert out["hasCard"] is True
        assert "<svg " in out["diagHtml"]
        assert any(item.get("init", {}).get("theme") == "dark" for item in out["renderedArgs"])

    def test_readme_all_images_detected_and_badges_stay_inline(self):
        readme_path = os.path.join(os.path.dirname(__file__), "..", "README.md")
        with open(readme_path, encoding="utf-8") as f:
            readme_text = f.read()

        out = self._run_node(
            f"const readme = {json.dumps(readme_text)};\n"
            + r"""
        const cands = extractPathCandidatesFromText(readme, 100);
        const angleAndSrcset = extractPathCandidatesFromText(
          '![x](<img/my pic.png>) <img src=assets/bare.png srcset="assets/hi@2x.png 2x"> style="background:url(\'assets/bg.svg\')"',
          50
        );

        const mdBody = document.createElement('div');
        // Linked badge <img> inside <a>
        const pBadge = document.createElement('p');
        const aBadge = document.createElement('a');
        aBadge.setAttribute('href', 'LICENSE');
        const imgBadge = document.createElement('img');
        imgBadge.setAttribute('src', 'https://img.shields.io/badge/License-MIT-blue.svg');
        imgBadge.setAttribute('alt', 'License');
        aBadge.appendChild(imgBadge);
        pBadge.appendChild(aBadge);
        mdBody.appendChild(pBadge);

        // Standalone screenshot <img>
        const pShot = document.createElement('p');
        const imgShot = document.createElement('img');
        imgShot.setAttribute('src', 'assets/web-logs.png');
        imgShot.setAttribute('alt', 'Logs');
        pShot.appendChild(imgShot);
        mdBody.appendChild(pShot);

        await enhanceMarkdownPreview(mdBody, '/root/fire-pm/README.md', 'tab-1');
        return {
          cands,
          angleAndSrcset,
          badgeInAnchorHasBadgeClass: Boolean(aBadge.querySelector('.md-badge-img')),
          badgeWrappedInCard: Boolean(aBadge.querySelector('.md-embedded-image-card')),
          standaloneCardsCount: mdBody.querySelectorAll('.md-embedded-image-card').length,
        };
        """
        )
        for img_ref in [
            "assets/web-dashboard.png",
            "assets/web-tunnels.png",
            "assets/web-terminal.png",
            "assets/web-terminal-share.png",
            "assets/web-terminal-alerts.png",
            "assets/web-processes.png",
            "assets/web-launch-modal.png",
            "assets/web-logs.png",
        ]:
            assert img_ref in out["cands"], f"Missing README image candidate {img_ref}"

        assert "img/my pic.png" in out["angleAndSrcset"]
        assert "assets/bare.png" in out["angleAndSrcset"]
        assert "assets/hi@2x.png" in out["angleAndSrcset"]
        assert "assets/bg.svg" in out["angleAndSrcset"]
        assert out["badgeInAnchorHasBadgeClass"] is True
        assert out["badgeWrappedInCard"] is False
        assert out["standaloneCardsCount"] == 1

    def test_hide_headers_and_refs_strip_default_collapsed(self):
        out = self._run_node(r"""
        const refsBody = document.getElementById('file-modal-refs-body');
        refsBody.classList.add('hidden');
        const refsBtn = document.getElementById('file-modal-refs-toggle-btn');

        const initialCollapsed = fileRefsStripCollapsed;
        toggleFileRefsStripExpanded();
        const afterFirstToggle = {
          collapsed: fileRefsStripCollapsed,
          bodyHidden: refsBody.classList.contains('hidden'),
          btnText: refsBtn.textContent,
        };
        toggleFileRefsStripExpanded();
        const afterSecondToggle = {
          collapsed: fileRefsStripCollapsed,
          bodyHidden: refsBody.classList.contains('hidden'),
          btnText: refsBtn.textContent,
        };

        const modal = document.getElementById('file-content-modal');
        const initialHide = hideImageHeaders;
        toggleHideImageHeaders();
        const afterHideOn = {
          flag: hideImageHeaders,
          modalHasClass: modal.classList.contains('hide-image-headers'),
          stored: localStorage.getItem('fire_ssh_hide_image_headers'),
          label: document.getElementById('file-modal-hide-headers-label').textContent,
        };
        toggleHideImageHeaders();
        const afterHideOff = {
          flag: hideImageHeaders,
          modalHasClass: modal.classList.contains('hide-image-headers'),
          stored: localStorage.getItem('fire_ssh_hide_image_headers'),
          label: document.getElementById('file-modal-hide-headers-label').textContent,
        };
        return { initialCollapsed, afterFirstToggle, afterSecondToggle, initialHide, afterHideOn, afterHideOff };
        """)
        assert out["initialCollapsed"] is True
        assert out["afterFirstToggle"]["collapsed"] is False
        assert out["afterFirstToggle"]["bodyHidden"] is False
        assert out["afterFirstToggle"]["btnText"] == "▾ Collapse"
        assert out["afterSecondToggle"]["collapsed"] is True
        assert out["afterSecondToggle"]["bodyHidden"] is True
        assert out["afterSecondToggle"]["btnText"] == "▸ Expand"

        assert out["initialHide"] is False
        assert out["afterHideOn"]["flag"] is True
        assert out["afterHideOn"]["modalHasClass"] is True
        assert out["afterHideOn"]["stored"] == "true"
        assert out["afterHideOn"]["label"] == "Headers: Hidden"
        assert out["afterHideOff"]["flag"] is False
        assert out["afterHideOff"]["modalHasClass"] is False
        assert out["afterHideOff"]["stored"] == "false"
        assert out["afterHideOff"]["label"] == "Hide Headers"
