"""Direct async Chrome DevTools Protocol (CDP) engine over websockets + httpx.

Launches an invisible headless Chromium/Edge instance (or attaches to an existing
CDP endpoint) with zero host cursor, focus, or clipboard interference.
Maintains a hot Page.startScreencast latest-frame buffer for sub-2ms reads,
extracts visible interactive DOM elements with stable `data-shadow-id` anchors
via a single Runtime.evaluate call, and performs closed-loop actions with
adaptive DOM-mutation settle waiting.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from collections import deque
from dataclasses import dataclass
from typing import Any

import httpx
import websockets

from shadow_cua.protocol import (
    ActionResult,
    ActionSpec,
    Observation,
    UIElement,
)

from .audit import build_interference_audit, snapshot_host_state

logger = logging.getLogger(__name__)

_DEFAULT_BROWSER_CANDIDATES_WIN = [
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\BraveSoftware\Brave-Browser\Application\brave.exe",
]

_DEFAULT_BROWSER_CANDIDATES_POSIX = [
    "google-chrome",
    "chromium",
    "chromium-browser",
    "microsoft-edge",
    "msedge",
]

_KEY_SPECS: dict[str, tuple[str, int, str]] = {
    "enter": ("Enter", 13, "\r"),
    "return": ("Enter", 13, "\r"),
    "tab": ("Tab", 9, "\t"),
    "escape": ("Escape", 27, ""),
    "esc": ("Escape", 27, ""),
    "backspace": ("Backspace", 8, ""),
    "delete": ("Delete", 46, ""),
    "del": ("Delete", 46, ""),
    "insert": ("Insert", 45, ""),
    "home": ("Home", 36, ""),
    "end": ("End", 35, ""),
    "pageup": ("PageUp", 33, ""),
    "pagedown": ("PageDown", 34, ""),
    "arrowup": ("ArrowUp", 38, ""),
    "up": ("ArrowUp", 38, ""),
    "arrowdown": ("ArrowDown", 40, ""),
    "down": ("ArrowDown", 40, ""),
    "arrowleft": ("ArrowLeft", 37, ""),
    "left": ("ArrowLeft", 37, ""),
    "arrowright": ("ArrowRight", 39, ""),
    "right": ("ArrowRight", 39, ""),
    "space": ("Space", 32, " "),
    " ": ("Space", 32, " "),
    "control": ("ControlLeft", 17, ""),
    "ctrl": ("ControlLeft", 17, ""),
    "shift": ("ShiftLeft", 16, ""),
    "alt": ("AltLeft", 18, ""),
    "meta": ("MetaLeft", 91, ""),
    "cmd": ("MetaLeft", 91, ""),
    "win": ("MetaLeft", 91, ""),
}
for _i in range(1, 13):
    _KEY_SPECS[f"f{_i}"] = (f"F{_i}", 111 + _i, "")

_MODIFIER_FLAGS: dict[str, int] = {
    "alt": 1,
    "ctrl": 2,
    "control": 2,
    "meta": 4,
    "cmd": 4,
    "command": 4,
    "win": 4,
    "shift": 8,
}

# Single fast JS evaluation collecting visible interactive elements with stable data-shadow-id,
# recursively piercing open Shadow DOM roots and accessible same-origin iframes.
_OBSERVE_JS = r"""
(() => {
  const INTERACTIVE_SEL = [
    'a[href]',
    'button',
    'input:not([type="hidden"])',
    'textarea',
    'select',
    'summary',
    '[contenteditable=""]',
    '[contenteditable="true"]',
    '[role="button"]',
    '[role="link"]',
    '[role="checkbox"]',
    '[role="radio"]',
    '[role="switch"]',
    '[role="tab"]',
    '[role="menuitem"]',
    '[role="option"]',
    '[role="combobox"]',
    '[role="textbox"]',
    '[role="searchbox"]',
    '[role="slider"]',
    '[role="spinbutton"]',
    '[onclick]'
  ].join(',');

  const state = window.__shadowCuaState || (window.__shadowCuaState = {});
  if (typeof state.nextId !== 'number') state.nextId = 1;
  if (typeof state.lastMutation !== 'number') state.lastMutation = Date.now();
  if (typeof state.mutations !== 'number') state.mutations = 0;
  if (!(state.refs instanceof Map)) state.refs = new Map();
  if (!(state.observedRoots instanceof WeakSet)) state.observedRoots = new WeakSet();

  function ensureObserver(targetNode) {
    if (!targetNode || state.observedRoots.has(targetNode)) return;
    try {
      const obs = new MutationObserver((records) => {
        for (let i = 0; i < records.length; i++) {
          const rec = records[i];
          if (rec.type === 'attributes' && rec.attributeName === 'data-shadow-id') continue;
          state.lastMutation = Date.now();
          state.mutations += 1;
          break;
        }
      });
      obs.observe(targetNode, {
        subtree: true,
        childList: true,
        attributes: true,
        characterData: true
      });
      state.observedRoots.add(targetNode);
    } catch (_) {}
  }

  ensureObserver(document.documentElement || document.body);

  function getWin(el) {
    return (el && el.ownerDocument && el.ownerDocument.defaultView) || window;
  }

  function isVisible(el, rect) {
    if (rect.width < 2 || rect.height < 2) return false;
    if (el.getAttribute('aria-hidden') === 'true') return false;
    const style = getWin(el).getComputedStyle(el);
    if (style.display === 'none' || style.visibility === 'hidden') return false;
    if (parseFloat(style.opacity || '1') === 0 && el.tagName !== 'INPUT') return false;
    return true;
  }

  function inferRole(el) {
    const explicit = el.getAttribute('role');
    if (explicit) return explicit.toLowerCase();
    const tag = el.tagName.toLowerCase();
    if (tag === 'a') return 'link';
    if (tag === 'button' || tag === 'summary') return 'button';
    if (tag === 'textarea') return 'textbox';
    if (tag === 'select') return el.multiple ? 'listbox' : 'combobox';
    if (tag === 'input') {
      const t = (el.getAttribute('type') || 'text').toLowerCase();
      if (t === 'checkbox') return 'checkbox';
      if (t === 'radio') return 'radio';
      if (t === 'button' || t === 'submit' || t === 'reset') return 'button';
      if (t === 'range') return 'slider';
      if (t === 'number') return 'spinbutton';
      if (t === 'search') return 'searchbox';
      return 'textbox';
    }
    if (el.isContentEditable) return 'textbox';
    return tag;
  }

  function getAccessibleName(el) {
    const ariaLabel = el.getAttribute('aria-label');
    if (ariaLabel && ariaLabel.trim()) return ariaLabel.trim().slice(0, 160);

    const root = (el.getRootNode && el.getRootNode()) || el.ownerDocument || document;
    const labelledBy = el.getAttribute('aria-labelledby');
    if (labelledBy) {
      const parts = labelledBy.split(/\s+/).map(id => {
        const ref = (root.getElementById && root.getElementById(id)) || (el.ownerDocument && el.ownerDocument.getElementById(id));
        return ref ? (ref.innerText || ref.textContent || '').trim() : '';
      }).filter(Boolean);
      if (parts.length) return parts.join(' ').slice(0, 160);
    }

    const tag = el.tagName.toLowerCase();
    if (el.id) {
      try {
        const esc = (getWin(el).CSS && getWin(el).CSS.escape) ? getWin(el).CSS.escape(el.id) : el.id;
        const lbl = root.querySelector(`label[for="${esc}"]`) || (el.ownerDocument && el.ownerDocument.querySelector(`label[for="${esc}"]`));
        if (lbl) {
          const lt = (lbl.innerText || lbl.textContent || '').trim();
          if (lt) return lt.slice(0, 160);
        }
      } catch (_) {}
    }

    if (tag === 'input' || tag === 'textarea' || tag === 'select') {
      const wrap = el.closest('label');
      if (wrap) {
        const wt = (wrap.innerText || wrap.textContent || '').trim();
        if (wt) return wt.slice(0, 160);
      }
      if (tag === 'input') {
        const t = (el.getAttribute('type') || 'text').toLowerCase();
        if (t === 'button' || t === 'submit' || t === 'reset') {
          if (el.value) return String(el.value).trim().slice(0, 160);
        }
      }
      const ph = el.getAttribute('placeholder');
      if (ph && ph.trim()) return ph.trim().slice(0, 160);
      const nameAttr = el.getAttribute('name');
      if (nameAttr && nameAttr.trim()) return nameAttr.trim().slice(0, 160);
    }

    const title = el.getAttribute('title');
    if (title && title.trim()) return title.trim().slice(0, 160);

    const alt = el.getAttribute('alt');
    if (alt && alt.trim()) return alt.trim().slice(0, 160);

    const txt = (el.innerText || el.textContent || '').replace(/\s+/g, ' ').trim();
    if (txt) return txt.slice(0, 160);

    const img = el.querySelector && el.querySelector('img[alt]');
    if (img && img.alt) return img.alt.trim().slice(0, 160);

    return '';
  }

  function getToggleState(el, role) {
    if (el.tagName === 'INPUT') {
      const t = (el.getAttribute('type') || '').toLowerCase();
      if (t === 'checkbox' || t === 'radio') {
        if (el.indeterminate) return 'indeterminate';
        return el.checked ? 'on' : 'off';
      }
    }
    const ariaChecked = el.getAttribute('aria-checked');
    if (ariaChecked === 'true') return 'on';
    if (ariaChecked === 'false') return 'off';
    if (ariaChecked === 'mixed') return 'indeterminate';
    const ariaPressed = el.getAttribute('aria-pressed');
    if (ariaPressed === 'true') return 'on';
    if (ariaPressed === 'false') return 'off';
    const ariaExpanded = el.getAttribute('aria-expanded');
    if (ariaExpanded === 'true') return 'on';
    if (ariaExpanded === 'false') return 'off';
    if (role === 'checkbox' || role === 'switch' || role === 'radio') return 'off';
    return null;
  }

  function getPatterns(el, role) {
    const p = [];
    const tag = el.tagName.toLowerCase();
    if (['button', 'link', 'tab', 'menuitem', 'option'].includes(role) || tag === 'button' || tag === 'a') {
      p.push('Invoke');
    }
    if (['textbox', 'searchbox', 'spinbutton', 'slider'].includes(role) || tag === 'textarea' || (tag === 'input' && !['checkbox','radio','button','submit','reset'].includes((el.type||'').toLowerCase()))) {
      p.push('Value');
    }
    if (['checkbox', 'radio', 'switch'].includes(role)) p.push('Toggle');
    if (tag === 'select' || role === 'combobox' || role === 'listbox') {
      p.push('Select');
      p.push('Value');
    }
    if (el.hasAttribute('aria-expanded')) p.push('ExpandCollapse');
    return p.length ? p : ['Invoke'];
  }

  function frameDescriptor(frameEl, idx) {
    if (frameEl.id) return `${frameEl.tagName.toLowerCase()}#${frameEl.id}`;
    return idx;
  }

  function hostDescriptor(hostEl) {
    const tag = hostEl.tagName.toLowerCase();
    return hostEl.id ? `${tag}#${hostEl.id}` : tag;
  }

  const vw = window.innerWidth || document.documentElement.clientWidth || 1280;
  const vh = window.innerHeight || document.documentElement.clientHeight || 800;
  const maxElements = MAX_ELEMENTS_PLACEHOLDER;
  const seen = new Set();
  const elements = [];

  function pushElement(el, offsetX, offsetY, iframePath, shadowPath, baseDepth) {
    if (elements.length >= maxElements || seen.has(el)) return;
    seen.add(el);

    const rect = el.getBoundingClientRect();
    if (!isVisible(el, rect)) return;

    let sid = el.getAttribute('data-shadow-id');
    if (!sid) {
      sid = `cdp:${state.nextId++}`;
      el.setAttribute('data-shadow-id', sid);
    }
    state.refs.set(sid, el);

    const role = inferRole(el);
    const name = getAccessibleName(el);
    const tag = el.tagName.toLowerCase();
    const isInput = tag === 'input';
    const inputType = isInput ? (el.getAttribute('type') || 'text').toLowerCase() : '';
    let value = null;
    if (tag === 'textarea' || tag === 'select') {
      value = el.value ?? '';
    } else if (isInput && !['checkbox','radio','button','submit','reset','file'].includes(inputType)) {
      value = inputType === 'password' ? (el.value ? '***' : '') : (el.value ?? '');
    } else if (el.isContentEditable) {
      value = (el.innerText || '').trim().slice(0, 200);
    }

    const toggleState = getToggleState(el, role);
    const enabled = !(el.disabled || el.getAttribute('aria-disabled') === 'true');
    const adjLeft = rect.left + offsetX;
    const adjTop = rect.top + offsetY;
    const adjRight = rect.right + offsetX;
    const adjBottom = rect.bottom + offsetY;
    const offscreen = (adjRight <= 0 || adjBottom <= 0 || adjLeft >= vw || adjTop >= vh);

    const l = Math.round(adjLeft);
    const t = Math.round(adjTop);
    const r = Math.round(adjRight);
    const b = Math.round(adjBottom);

    let depth = baseDepth;
    let cur = el.parentElement;
    while (cur && depth < 32) { depth++; cur = cur.parentElement; }

    const extra = {};
    if (shadowPath.length > 0) {
      extra.in_shadow_dom = true;
      extra.shadow_path = shadowPath.slice();
    }
    if (iframePath.length > 0) {
      extra.iframe_path = iframePath.slice();
    }

    elements.push({
      ref_id: sid,
      som_id: elements.length + 1,
      name: name,
      automation_id: el.id || el.getAttribute('data-testid') || el.getAttribute('name') || '',
      role: role,
      control_type: role.charAt(0).toUpperCase() + role.slice(1),
      class_name: typeof el.className === 'string' ? el.className.slice(0, 80) : tag,
      selector: `[data-shadow-id="${sid}"]`,
      rect: [l, t, r, b],
      window_rel_rect: [l, t, Math.max(0, r - l), Math.max(0, b - t)],
      enabled: enabled,
      offscreen: offscreen,
      value: value,
      toggle_state: toggleState,
      patterns: getPatterns(el, role),
      depth: depth,
      extra: extra
    });
  }

  function walkRoot(root, offsetX, offsetY, iframePath, shadowPath, baseDepth) {
    if (!root || elements.length >= maxElements) return;
    const nodes = root.querySelectorAll('*');
    let frameCounter = 0;

    for (let i = 0; i < nodes.length && elements.length < maxElements; i++) {
      const el = nodes[i];
      let isInteractive = false;
      try {
        isInteractive = el.matches(INTERACTIVE_SEL);
      } catch (_) {}
      if (isInteractive) {
        pushElement(el, offsetX, offsetY, iframePath, shadowPath, baseDepth);
      }

      if (el.shadowRoot) {
        const hostStyle = getWin(el).getComputedStyle(el);
        if (hostStyle.display !== 'none' && hostStyle.visibility !== 'hidden') {
          ensureObserver(el.shadowRoot);
          walkRoot(
            el.shadowRoot,
            offsetX,
            offsetY,
            iframePath,
            shadowPath.concat([hostDescriptor(el)]),
            baseDepth + 1
          );
        }
      }

      if (el.tagName === 'IFRAME') {
        const fIdx = frameCounter++;
        let childDoc = null;
        try {
          childDoc = el.contentDocument;
        } catch (_) {
          childDoc = null;
        }
        if (childDoc && childDoc.documentElement) {
          const fr = el.getBoundingClientRect();
          if (isVisible(el, fr)) {
            const fStyle = getWin(el).getComputedStyle(el);
            const bl = parseFloat(fStyle.borderLeftWidth || '0') || 0;
            const bt = parseFloat(fStyle.borderTopWidth || '0') || 0;
            const pl = parseFloat(fStyle.paddingLeft || '0') || 0;
            const pt = parseFloat(fStyle.paddingTop || '0') || 0;
            ensureObserver(childDoc.documentElement || childDoc.body);
            walkRoot(
              childDoc,
              offsetX + fr.left + bl + pl,
              offsetY + fr.top + bt + pt,
              iframePath.concat([frameDescriptor(el, fIdx)]),
              shadowPath,
              baseDepth + 1
            );
          }
        }
      }
    }
  }

  walkRoot(document, 0, 0, [], [], 0);

  return {
    url: location.href,
    title: document.title || '',
    viewport: [vw, vh],
    scroll: [Math.round(window.scrollX), Math.round(window.scrollY)],
    mutations: state.mutations,
    elements: elements
  };
})()
"""

# Shared JS helper piercing open Shadow DOM roots and accessible same-origin iframes.
_PIERCING_HELPER_JS = r"""
  function __shadowCuaFind(refId, selector) {
    const state = window.__shadowCuaState;
    if (refId && state && state.refs instanceof Map) {
      const cached = state.refs.get(refId);
      if (cached && cached.isConnected) return cached;
      if (cached) state.refs.delete(refId);
    }
    const sel = selector || '';
    if (!sel) return null;
    function searchRoot(root) {
      if (!root) return null;
      try {
        const direct = root.querySelector(sel);
        if (direct) return direct;
      } catch (_) {}
      const nodes = root.querySelectorAll('*');
      for (let i = 0; i < nodes.length; i++) {
        const el = nodes[i];
        if (el.shadowRoot) {
          const hit = searchRoot(el.shadowRoot);
          if (hit) return hit;
        }
        if (el.tagName === 'IFRAME') {
          let childDoc = null;
          try { childDoc = el.contentDocument; } catch (_) { childDoc = null; }
          if (childDoc) {
            const hit = searchRoot(childDoc);
            if (hit) return hit;
          }
        }
      }
      return null;
    }
    return searchRoot(document);
  }

  function __shadowCuaIframeOffset(el) {
    let ox = 0;
    let oy = 0;
    let curWin = el.ownerDocument && el.ownerDocument.defaultView;
    while (curWin && curWin !== window) {
      let frameEl = null;
      try { frameEl = curWin.frameElement; } catch (_) { break; }
      if (!frameEl) break;
      const fr = frameEl.getBoundingClientRect();
      const parentWin = (frameEl.ownerDocument && frameEl.ownerDocument.defaultView) || window;
      const fStyle = parentWin.getComputedStyle(frameEl);
      const bl = parseFloat(fStyle.borderLeftWidth || '0') || 0;
      const bt = parseFloat(fStyle.borderTopWidth || '0') || 0;
      const pl = parseFloat(fStyle.paddingLeft || '0') || 0;
      const pt = parseFloat(fStyle.paddingTop || '0') || 0;
      ox += fr.left + bl + pl;
      oy += fr.top + bt + pt;
      curWin = parentWin;
    }
    return [ox, oy];
  }
"""


def discover_browser(prefer: str | None = None) -> str:
    """Locate an installed Chrome/Edge/Chromium executable."""
    env_override = os.environ.get("SHADOW_CUA_BROWSER") or os.environ.get("CHROME_PATH")
    if env_override and os.path.isfile(env_override):
        return env_override

    candidates: list[str] = []
    if sys.platform == "win32":
        if prefer and prefer.lower() == "edge":
            candidates.extend(
                [p for p in _DEFAULT_BROWSER_CANDIDATES_WIN if "msedge" in p.lower()]
                + [p for p in _DEFAULT_BROWSER_CANDIDATES_WIN if "msedge" not in p.lower()]
            )
        else:
            candidates.extend(_DEFAULT_BROWSER_CANDIDATES_WIN)
        for path in candidates:
            if os.path.isfile(path):
                return path
        for cmd in ("chrome", "msedge"):
            found = shutil.which(cmd)
            if found:
                return found
    else:
        for cmd in _DEFAULT_BROWSER_CANDIDATES_POSIX:
            found = shutil.which(cmd)
            if found:
                return found

    raise FileNotFoundError(
        "No Chromium-based browser found. Install Google Chrome or Microsoft Edge, "
        "or set SHADOW_CUA_BROWSER."
    )


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _frame_hash(data: bytes) -> str:
    return hashlib.blake2b(data, digest_size=8).hexdigest()


def _parse_key_spec(key: str) -> tuple[str, int, str]:
    raw = key.strip()
    lower = raw.lower()
    if lower in _KEY_SPECS:
        return _KEY_SPECS[lower]
    if len(raw) == 1:
        ch = raw
        code_ord = ord(ch.upper())
        if "a" <= ch.lower() <= "z":
            return (f"Key{ch.upper()}", code_ord, ch)
        if "0" <= ch <= "9":
            return (f"Digit{ch}", ord(ch), ch)
        return (ch, code_ord, ch)
    return (raw, 0, "")


def _split_hotkey(combo: str) -> tuple[list[str], str]:
    parts = [p.strip() for p in combo.replace("-", "+").split("+") if p.strip()]
    if not parts:
        return ([], "")
    if len(parts) == 1:
        return ([], parts[0])
    return (parts[:-1], parts[-1])


@dataclass
class HotFrame:
    data: bytes
    format: str
    width: int
    height: int
    frame_hash: str
    timestamp: float
    source: str  # "screencast" | "screenshot"


class CdpBrowserBackend:
    """Direct async CDP browser automation backend with zero host interference."""

    def __init__(self, *, browser_path: str | None = None, viewport: tuple[int, int] = (1280, 800)) -> None:
        self._browser_path = browser_path
        self._viewport = viewport
        self._proc: subprocess.Popen[bytes] | None = None
        self._user_data_dir: str | None = None
        self._debug_port: int | None = None
        self._ws_url: str | None = None
        self._ws: Any = None
        self._reader_task: asyncio.Task[None] | None = None
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._msg_id = 0
        self._screencast_active = False
        self._screencast_format = "jpeg"
        self._screencast_quality = 75
        self._hot_frame: HotFrame | None = None
        self._last_url = ""
        self._last_title = ""
        self._load_event = asyncio.Event()
        self._closed = True
        self._own_pid: int | None = None
        self._lock = asyncio.Lock()
        # v2 browser state: JS dialogs & downloads
        self._pending_dialog: dict[str, Any] | None = None
        self._downloads: dict[str, dict[str, Any]] = {}
        self._download_events: dict[str, asyncio.Event] = {}
        self._last_download_guid: str | None = None
        # v3 browser state: frame counter + bounded observability ring buffers
        self._frame_seq = 0
        self._console_logs: deque[dict[str, Any]] = deque(maxlen=200)
        self._network_logs: deque[dict[str, Any]] = deque(maxlen=200)
        self._network_by_id: dict[str, dict[str, Any]] = {}

    @property
    def is_running(self) -> bool:
        return self._ws is not None and not self._closed

    @property
    def is_connected(self) -> bool:
        return self.is_running

    @property
    def browser_pid(self) -> int | None:
        return self._own_pid

    @property
    def debug_port(self) -> int | None:
        return self._debug_port

    @property
    def last_url(self) -> str:
        return self._last_url

    @property
    def last_title(self) -> str:
        return self._last_title

    async def __aenter__(self) -> CdpBrowserBackend:
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.close()

    async def launch_isolated(
        self,
        url: str | None = None,
        *,
        browser: str | None = None,
        prefer: str | None = None,
        width: int | None = None,
        height: int | None = None,
        headless: bool = True,
        start_screencast: bool = True,
        timeout_s: float = 15.0,
        extra_args: list[str] | None = None,
    ) -> str:
        """Spawn an isolated invisible Chromium/Edge process and attach over CDP."""
        if self.is_running:
            await self.close()

        exe = browser or self._browser_path or discover_browser(prefer=prefer)
        vw = width or self._viewport[0]
        vh = height or self._viewport[1]
        self._viewport = (vw, vh)

        port = _find_free_port()
        user_data_dir = tempfile.mkdtemp(prefix="shadow_cua_cdp_")
        self._debug_port = port
        self._user_data_dir = user_data_dir

        args = [
            exe,
            f"--remote-debugging-port={port}",
            "--remote-debugging-address=127.0.0.1",
            f"--user-data-dir={user_data_dir}",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-background-timer-throttling",
            "--disable-renderer-backgrounding",
            "--disable-backgrounding-occluded-windows",
            "--disable-features=Translate,MediaRouter",
            "--disable-sync",
            "--disable-extensions",
            "--disable-popup-blocking",
            "--mute-audio",
            f"--window-size={vw},{vh}",
        ]
        if headless:
            args.append("--headless=new")
        if extra_args:
            args.extend(extra_args)
        args.append("about:blank")

        creationflags = 0
        if sys.platform == "win32":
            creationflags = (
                getattr(subprocess, "CREATE_NO_WINDOW", 0)
                | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            )

        self._proc = subprocess.Popen(
            args,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=creationflags,
        )
        self._own_pid = self._proc.pid

        try:
            ws_url = await self._wait_for_page_ws(port, timeout_s=timeout_s)
            await self._connect_ws(ws_url, start_screencast=start_screencast)
            if url:
                await self.navigate(url, timeout_s=timeout_s)
            return ws_url
        except Exception:
            await self.close()
            raise

    async def attach(
        self,
        ws_or_http_url: str,
        *,
        start_screencast: bool = True,
        timeout_s: float = 10.0,
    ) -> str:
        """Attach directly to an existing CDP HTTP debug endpoint or WebSocket URL."""
        if self.is_running:
            await self.close()

        url = ws_or_http_url.strip()
        if url.startswith(("http://", "https://")):
            base = url.rstrip("/")
            async with httpx.AsyncClient(timeout=timeout_s, trust_env=False) as client:
                resp = await client.get(f"{base}/json/list")
                resp.raise_for_status()
                targets = resp.json()
            page = next(
                (t for t in targets if t.get("type") == "page" and t.get("webSocketDebuggerUrl")),
                None,
            )
            if page is None:
                async with httpx.AsyncClient(timeout=timeout_s, trust_env=False) as client:
                    ver = await client.get(f"{base}/json/version")
                    ver.raise_for_status()
                    ws_url = ver.json()["webSocketDebuggerUrl"]
            else:
                ws_url = page["webSocketDebuggerUrl"]
        elif url.startswith(("ws://", "wss://")):
            ws_url = url
        else:
            raise ValueError(f"Invalid CDP endpoint URL: {ws_or_http_url!r}")

        await self._connect_ws(ws_url, start_screencast=start_screencast)
        return ws_url

    async def _wait_for_page_ws(self, port: int, *, timeout_s: float = 15.0) -> str:
        base = f"http://127.0.0.1:{port}"
        deadline = time.perf_counter() + timeout_s
        last_err: Exception | None = None
        async with httpx.AsyncClient(timeout=2.0, trust_env=False) as client:
            while time.perf_counter() < deadline:
                if self._proc is not None and self._proc.poll() is not None:
                    raise RuntimeError(
                        f"Browser process exited early with code {self._proc.returncode}"
                    )
                try:
                    resp = await client.get(f"{base}/json/list")
                    if resp.status_code == 200:
                        targets = resp.json()
                        page = next(
                            (
                                t
                                for t in targets
                                if t.get("type") == "page" and t.get("webSocketDebuggerUrl")
                            ),
                            None,
                        )
                        if page is not None:
                            return str(page["webSocketDebuggerUrl"])
                except Exception as exc:
                    last_err = exc
                await asyncio.sleep(0.05)
        raise TimeoutError(f"Timed out waiting for CDP endpoint on port {port}: {last_err}")

    async def _connect_ws(self, ws_url: str, *, start_screencast: bool = True) -> None:
        self._ws_url = ws_url
        self._ws = await websockets.connect(
            ws_url,
            max_size=64 * 1024 * 1024,
            ping_interval=None,
            open_timeout=10.0,
            proxy=None,
        )
        self._closed = False
        self._hot_frame = None
        self._pending.clear()
        self._reader_task = asyncio.create_task(self._reader_loop())

        # Enable core domains in parallel.
        await asyncio.gather(
            self.send("Page.enable"),
            self.send("Runtime.enable"),
            self.send("DOM.enable"),
        )
        # Enable observability domains safely (do not fail attach if unavailable).
        await asyncio.gather(
            self.send("Log.enable"),
            self.send("Network.enable"),
            return_exceptions=True,
        )
        try:
            await self.send(
                "Emulation.setDeviceMetricsOverride",
                {
                    "width": self._viewport[0],
                    "height": self._viewport[1],
                    "deviceScaleFactor": 1,
                    "mobile": False,
                },
            )
        except Exception:
            pass

        if start_screencast:
            await self.start_screencast()

    async def _reader_loop(self) -> None:
        ws = self._ws
        if ws is None:
            return
        try:
            async for raw in ws:
                try:
                    msg = json.loads(raw)
                except json.JSONDecodeError:
                    continue

                if "id" in msg:
                    fut = self._pending.pop(msg["id"], None)
                    if fut is not None and not fut.done():
                        if "error" in msg:
                            err = msg["error"]
                            fut.set_exception(
                                RuntimeError(
                                    f"CDP error {err.get('code')}: {err.get('message')}"
                                )
                            )
                        else:
                            fut.set_result(msg.get("result") or {})
                    continue

                method = msg.get("method")
                params = msg.get("params") or {}
                if method == "Page.screencastFrame":
                    self._handle_screencast_frame(params)
                elif method == "Page.loadEventFired":
                    self._load_event.set()
                elif method == "Page.frameNavigated":
                    frame = params.get("frame") or {}
                    if not frame.get("parentId"):
                        self._last_url = str(frame.get("url") or self._last_url)
                elif method == "Page.javascriptDialogOpening":
                    self._pending_dialog = {
                        "type": str(params.get("type") or "alert"),
                        "message": str(params.get("message") or ""),
                        "url": str(params.get("url") or ""),
                        "default_prompt": str(params.get("defaultPrompt") or ""),
                        "has_browser_handler": bool(params.get("hasBrowserHandler", False)),
                    }
                elif method == "Page.javascriptDialogClosed":
                    self._pending_dialog = None
                elif method == "Browser.downloadWillBegin":
                    guid = str(params.get("guid") or "")
                    if guid:
                        self._downloads[guid] = {
                            "guid": guid,
                            "url": str(params.get("url") or ""),
                            "suggested_filename": str(params.get("suggestedFilename") or ""),
                            "state": "inProgress",
                            "received_bytes": 0,
                            "total_bytes": 0,
                        }
                        self._last_download_guid = guid
                        self._download_events.setdefault(guid, asyncio.Event())
                elif method == "Browser.downloadProgress":
                    guid = str(params.get("guid") or "")
                    state = str(params.get("state") or "")
                    if guid in self._downloads:
                        self._downloads[guid]["state"] = state
                        self._downloads[guid]["received_bytes"] = int(params.get("receivedBytes") or 0)
                        self._downloads[guid]["total_bytes"] = int(params.get("totalBytes") or 0)
                        if state in ("completed", "canceled"):
                            ev = self._download_events.get(guid)
                            if ev is not None:
                                ev.set()
                elif method == "Runtime.consoleAPICalled":
                    self._handle_console_api_called(params)
                elif method == "Log.entryAdded":
                    self._handle_log_entry_added(params)
                elif method == "Network.requestWillBeSent":
                    self._handle_network_request(params)
                elif method == "Network.responseReceived":
                    self._handle_network_response(params)
                elif method == "Network.loadingFailed":
                    self._handle_network_failed(params)
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            logger.debug("CDP reader loop exited: %s", exc)
        finally:
            for fut in list(self._pending.values()):
                if not fut.done():
                    fut.set_exception(ConnectionError("CDP WebSocket closed"))
            self._pending.clear()

    def _handle_console_api_called(self, params: dict[str, Any]) -> None:
        raw_args = params.get("args") or []
        parts: list[str] = []
        for arg in raw_args:
            if not isinstance(arg, dict):
                parts.append(str(arg))
            elif "value" in arg:
                val = arg["value"]
                parts.append(val if isinstance(val, str) else json.dumps(val, ensure_ascii=False))
            elif "description" in arg:
                parts.append(str(arg["description"]))
            elif "unserializableValue" in arg:
                parts.append(str(arg["unserializableValue"]))
            else:
                parts.append(str(arg.get("type") or ""))
        frames = (params.get("stackTrace") or {}).get("callFrames") or []
        url = str(frames[0].get("url") or "") if frames else self._last_url
        self._console_logs.append(
            {
                "ts": time.time(),
                "source": "console",
                "level": str(params.get("type") or "log"),
                "text": " ".join(parts),
                "url": url,
            }
        )

    def _handle_log_entry_added(self, params: dict[str, Any]) -> None:
        entry = params.get("entry") or {}
        self._console_logs.append(
            {
                "ts": time.time(),
                "source": str(entry.get("source") or "browser"),
                "level": str(entry.get("level") or "info"),
                "text": str(entry.get("text") or ""),
                "url": str(entry.get("url") or ""),
            }
        )

    def _append_network_entry(self, entry: dict[str, Any]) -> None:
        if len(self._network_logs) == self._network_logs.maxlen:
            evicted = self._network_logs[0]
            ev_id = evicted.get("request_id")
            if ev_id and self._network_by_id.get(ev_id) is evicted:
                self._network_by_id.pop(ev_id, None)
        self._network_logs.append(entry)
        req_id = entry.get("request_id")
        if req_id:
            self._network_by_id[req_id] = entry

    def _handle_network_request(self, params: dict[str, Any]) -> None:
        req_id = str(params.get("requestId") or "")
        req = params.get("request") or {}
        entry: dict[str, Any] = {
            "ts": time.time(),
            "request_id": req_id,
            "url": str(req.get("url") or ""),
            "method": str(req.get("method") or ""),
            "status": None,
            "mime_type": "",
            "type": str(params.get("type") or ""),
            "error": None,
        }
        self._append_network_entry(entry)

    def _handle_network_response(self, params: dict[str, Any]) -> None:
        req_id = str(params.get("requestId") or "")
        resp = params.get("response") or {}
        status_raw = resp.get("status")
        status = int(status_raw) if status_raw is not None else None
        entry = self._network_by_id.get(req_id) if req_id else None
        if entry is None:
            entry = {
                "ts": time.time(),
                "request_id": req_id,
                "url": str(resp.get("url") or ""),
                "method": "",
                "status": status,
                "mime_type": str(resp.get("mimeType") or ""),
                "type": str(params.get("type") or ""),
                "error": None,
            }
            self._append_network_entry(entry)
        else:
            entry["status"] = status
            entry["mime_type"] = str(resp.get("mimeType") or entry["mime_type"])
            if params.get("type"):
                entry["type"] = str(params["type"])
            if not entry["url"] and resp.get("url"):
                entry["url"] = str(resp["url"])

    def _handle_network_failed(self, params: dict[str, Any]) -> None:
        req_id = str(params.get("requestId") or "")
        err = str(params.get("errorText") or ("canceled" if params.get("canceled") else "loadingFailed"))
        entry = self._network_by_id.get(req_id) if req_id else None
        if entry is None:
            entry = {
                "ts": time.time(),
                "request_id": req_id,
                "url": "",
                "method": "",
                "status": None,
                "mime_type": "",
                "type": str(params.get("type") or ""),
                "error": err,
            }
            self._append_network_entry(entry)
        else:
            entry["error"] = err

    def _handle_screencast_frame(self, params: dict[str, Any]) -> None:
        session_id = params.get("sessionId")
        data_b64 = params.get("data")
        meta = params.get("metadata") or {}
        if data_b64:
            try:
                raw = base64.b64decode(data_b64)
                w = int(meta.get("deviceWidth") or self._viewport[0])
                h = int(meta.get("deviceHeight") or self._viewport[1])
                self._frame_seq += 1
                self._hot_frame = HotFrame(
                    data=raw,
                    format=self._screencast_format,
                    width=w,
                    height=h,
                    frame_hash=_frame_hash(raw),
                    timestamp=time.perf_counter(),
                    source="screencast",
                )
            except Exception as exc:
                logger.debug("Failed to decode screencast frame: %s", exc)

        if session_id is not None and self._ws is not None and not self._closed:
            asyncio.create_task(self._ack_screencast(session_id))

    async def _ack_screencast(self, session_id: int) -> None:
        try:
            await self.send("Page.screencastFrameAck", {"sessionId": session_id}, timeout_s=2.0)
        except Exception:
            pass

    async def send(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout_s: float = 15.0,
    ) -> dict[str, Any]:
        """Send a raw CDP JSON-RPC command and await its result."""
        if self._ws is None or self._closed:
            raise ConnectionError("CDP browser session is not connected")
        self._msg_id += 1
        req_id = self._msg_id
        payload: dict[str, Any] = {"id": req_id, "method": method}
        if params:
            payload["params"] = params

        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._pending[req_id] = fut
        try:
            await self._ws.send(json.dumps(payload))
            return await asyncio.wait_for(fut, timeout=timeout_s)
        except Exception:
            self._pending.pop(req_id, None)
            raise

    async def start_screencast(
        self,
        *,
        image_format: str = "jpeg",
        quality: int = 75,
        max_width: int | None = None,
        max_height: int | None = None,
    ) -> None:
        """Start Page.startScreencast to keep a hot latest-frame buffer."""
        self._screencast_format = image_format
        self._screencast_quality = quality
        params: dict[str, Any] = {
            "format": image_format,
            "quality": quality,
            "everyNthFrame": 1,
        }
        if max_width:
            params["maxWidth"] = max_width
        if max_height:
            params["maxHeight"] = max_height
        try:
            await self.send("Page.startScreencast", params, timeout_s=5.0)
            self._screencast_active = True
        except Exception as exc:
            logger.debug("Page.startScreencast unavailable: %s", exc)
            self._screencast_active = False

    def get_hot_frame(self) -> HotFrame | None:
        """Return the latest buffered screencast/screenshot frame in sub-millisecond time."""
        return self._hot_frame

    async def capture_screenshot(
        self,
        *,
        image_format: str = "jpeg",
        quality: int = 80,
        prefer_hot: bool = True,
        max_age_ms: float | None = None,
    ) -> HotFrame:
        """Return a hot screencast frame when available, else captureScreenshot fallback."""
        if prefer_hot and self._hot_frame is not None:
            if max_age_ms is None:
                return self._hot_frame
            age_ms = (time.perf_counter() - self._hot_frame.timestamp) * 1000.0
            if age_ms <= max_age_ms:
                return self._hot_frame

        params: dict[str, Any] = {"format": image_format}
        if image_format == "jpeg":
            params["quality"] = quality
        res = await self.send("Page.captureScreenshot", params, timeout_s=10.0)
        raw = base64.b64decode(res["data"])
        frame = HotFrame(
            data=raw,
            format=image_format,
            width=self._viewport[0],
            height=self._viewport[1],
            frame_hash=_frame_hash(raw),
            timestamp=time.perf_counter(),
            source="screenshot",
        )
        self._hot_frame = frame
        return frame

    async def evaluate(
        self,
        expression: str,
        *,
        await_promise: bool = True,
        timeout_s: float = 10.0,
    ) -> Any:
        """Execute JavaScript inside the page and return its JSON-serialized value."""
        res = await self.send(
            "Runtime.evaluate",
            {
                "expression": expression,
                "returnByValue": True,
                "awaitPromise": await_promise,
            },
            timeout_s=timeout_s,
        )
        if "exceptionDetails" in res:
            details = res["exceptionDetails"]
            exc = details.get("exception") or {}
            msg = exc.get("description") or details.get("text") or "JS evaluation error"
            raise RuntimeError(f"CDP Runtime.evaluate exception: {msg}")
        return (res.get("result") or {}).get("value")

    async def navigate(
        self,
        url: str,
        *,
        wait_until: str = "load",
        timeout_s: float = 15.0,
    ) -> dict[str, Any]:
        """Navigate the isolated page to URL and wait for load + initial paint."""
        self._load_event.clear()
        res = await self.send("Page.navigate", {"url": url}, timeout_s=timeout_s)
        if res.get("errorText"):
            raise RuntimeError(f"Navigation failed for {url}: {res['errorText']}")

        if wait_until != "none":
            try:
                await asyncio.wait_for(self._load_event.wait(), timeout=timeout_s)
            except asyncio.TimeoutError:
                pass
            await self.wait_for_settle(timeout_ms=600, quiet_ms=40)

        meta = await self.evaluate("({url: location.href, title: document.title || ''})")
        if isinstance(meta, dict):
            self._last_url = str(meta.get("url") or url)
            self._last_title = str(meta.get("title") or "")
        return res

    async def wait_for_settle(
        self,
        *,
        timeout_ms: int = 800,
        quiet_ms: int = 10,
        poll_ms: int = 5,
        since_frame_seq: int | None = None,
    ) -> dict[str, Any]:
        """Adaptive fast DOM-mutation & screencast-frame settle wait."""
        t0 = time.perf_counter()
        deadline = t0 + (max(0, int(timeout_ms)) / 1000.0)
        quiet_target = max(0, int(quiet_ms))
        poll_s = max(1, int(poll_ms)) / 1000.0
        start_mutations: int | None = None
        last_seen = 0

        while time.perf_counter() < deadline:
            try:
                snap = await self.evaluate(
                    "(() => { const s = window.__shadowCuaState; "
                    "if (!s) return {mutations: 0, idleMs: 9999}; "
                    "return {mutations: s.mutations, idleMs: Date.now() - s.lastMutation}; })()",
                    timeout_s=2.0,
                )
            except Exception:
                break
            if not isinstance(snap, dict):
                break
            muts = int(snap.get("mutations") or 0)
            idle_ms = float(snap.get("idleMs") or 0.0)
            if start_mutations is None:
                start_mutations = muts
            last_seen = muts
            frame_changed = since_frame_seq is not None and self._frame_seq > since_frame_seq
            if idle_ms >= quiet_target:
                return {
                    "settled": True,
                    "changed": (muts != start_mutations) or frame_changed,
                    "frame_changed": frame_changed,
                    "mutations": muts - (start_mutations or 0),
                    "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                }
            remaining = deadline - time.perf_counter()
            if remaining <= 0:
                break
            await asyncio.sleep(min(poll_s, remaining))

        frame_changed = since_frame_seq is not None and self._frame_seq > since_frame_seq
        return {
            "settled": False,
            "changed": (last_seen != (start_mutations or 0)) or frame_changed,
            "frame_changed": frame_changed,
            "mutations": last_seen - (start_mutations or 0),
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
        }

    async def observe(
        self,
        *,
        max_elements: int = 300,
        include_image: bool | None = None,
        include_screenshot: bool = True,
        include_ax: bool = False,
        prefer_hot_frame: bool = True,
        max_width: int = 1280,
        image_format: str = "jpeg",
        quality: int = 75,
    ) -> Observation:
        """Collect visible interactive DOM elements and optional hot frame in <15ms."""
        want_image = include_screenshot if include_image is None else bool(include_image)
        before = snapshot_host_state()
        t0 = time.perf_counter()
        js = _OBSERVE_JS.replace("MAX_ELEMENTS_PLACEHOLDER", str(max(1, int(max_elements))))
        data = await self.evaluate(js, timeout_s=10.0)
        if not isinstance(data, dict):
            data = {"url": self._last_url, "title": self._last_title, "viewport": list(self._viewport), "elements": []}

        self._last_url = str(data.get("url") or self._last_url)
        self._last_title = str(data.get("title") or self._last_title)
        vp = data.get("viewport") or list(self._viewport)
        vw, vh = int(vp[0]), int(vp[1])

        raw_elements: list[dict[str, Any]] = data.get("elements") or []
        if include_ax:
            raw_elements = await self._enrich_with_ax_tree(raw_elements)

        elements = [
            UIElement(
                ref_id=str(item["ref_id"]),
                runtime_id=[],
                name=str(item.get("name") or ""),
                automation_id=str(item.get("automation_id") or ""),
                control_type=str(item.get("control_type") or ""),
                class_name=str(item.get("class_name") or ""),
                rect=tuple(int(v) for v in (item.get("rect") or (0, 0, 0, 0))),
                window_rel_rect=tuple(int(v) for v in (item.get("window_rel_rect") or (0, 0, 0, 0))),
                enabled=bool(item.get("enabled", True)),
                offscreen=bool(item.get("offscreen", False)),
                value=item.get("value"),
                toggle_state=item.get("toggle_state"),
                patterns=list(item.get("patterns") or []),
                depth=int(item.get("depth") or 0),
                som_id=item.get("som_id"),
                role=item.get("role"),
                selector=item.get("selector"),
                extra=dict(item.get("extra") or {}),
            )
            for item in raw_elements
        ]

        tree_ms = (time.perf_counter() - t0) * 1000.0

        image_b64: str | None = None
        frame_hash = ""
        capture_ms = 0.0
        capture_backend = "cdp_none"

        if want_image:
            tc0 = time.perf_counter()
            frame = await self.capture_screenshot(
                image_format=image_format,
                quality=quality,
                prefer_hot=prefer_hot_frame,
            )
            image_b64 = base64.b64encode(frame.data).decode("ascii")
            frame_hash = frame.frame_hash
            capture_ms = (time.perf_counter() - tc0) * 1000.0
            capture_backend = f"cdp_{frame.source}"

        after = snapshot_host_state()
        audit = build_interference_audit(before, after, own_pid=self._own_pid)

        return Observation(
            hwnd=0,
            backend="cdp",
            url=self._last_url,
            title=self._last_title,
            image_b64=image_b64,
            image_format=image_format,
            width=vw,
            height=vh,
            orig_width=vw,
            orig_height=vh,
            scale_x=1.0,
            scale_y=1.0,
            dpi=96,
            capture_backend=capture_backend,
            frame_hash=frame_hash,
            elements=elements,
            capture_ms=round(capture_ms, 2),
            tree_ms=round(tree_ms, 2),
            audit=audit,
            metadata={
                "capture_backend": capture_backend,
                "screencast_active": self._screencast_active,
                "element_count": len(elements),
                "browser_pid": self._own_pid,
                "max_width": max_width,
            },
        )

    async def _enrich_with_ax_tree(
        self, elements: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """Optionally enrich unnamed elements from Accessibility.getFullAXTree."""
        try:
            res = await self.send("Accessibility.getFullAXTree", timeout_s=3.0)
        except Exception:
            return elements
        nodes = res.get("nodes") or []
        by_name_missing = [e for e in elements if not e.get("name")]
        if not by_name_missing or not nodes:
            return elements
        # Build quick lookup from DOM id/label text exposed via AX properties.
        ax_by_dom_id: dict[str, str] = {}
        for node in nodes:
            if node.get("ignored"):
                continue
            name_val = ((node.get("name") or {}).get("value") or "").strip()
            if not name_val:
                continue
            for prop in node.get("properties") or []:
                if prop.get("name") == "id":
                    val = (prop.get("value") or {}).get("value")
                    if val:
                        ax_by_dom_id[str(val)] = name_val
        for el in by_name_missing:
            aid = el.get("automation_id") or ""
            if aid and aid in ax_by_dom_id:
                el["name"] = ax_by_dom_id[aid][:160]
        return elements

    async def _resolve_element_center(
        self,
        *,
        ref_id: str | None = None,
        selector: str | None = None,
        scroll_into_view: bool = True,
    ) -> dict[str, Any] | None:
        if ref_id:
            sel = f'[data-shadow-id={json.dumps(ref_id)}]'
        elif selector:
            sel = selector
        else:
            return None

        js = f"""
        (() => {{
          {_PIERCING_HELPER_JS}
          const el = __shadowCuaFind({json.dumps(ref_id or '')}, {json.dumps(sel)});
          if (!el) return null;
          let r = el.getBoundingClientRect();
          const elWin = (el.ownerDocument && el.ownerDocument.defaultView) || window;
          const evw = elWin.innerWidth || 1280;
          const evh = elWin.innerHeight || 800;
          const vw = window.innerWidth || 1280;
          const vh = window.innerHeight || 800;
          let [ox, oy] = __shadowCuaIframeOffset(el);
          if ({'true' if scroll_into_view else 'false'}) {{
            if (r.bottom < 0 || r.top > evh || r.right < 0 || r.left > evw) {{
              el.scrollIntoView({{block: 'center', inline: 'center'}});
              r = el.getBoundingClientRect();
            }}
            [ox, oy] = __shadowCuaIframeOffset(el);
            if (elWin !== window && (r.bottom + oy < 0 || r.top + oy > vh || r.right + ox < 0 || r.left + ox > vw)) {{
              let cw = elWin;
              while (cw && cw !== window) {{
                let fe = null;
                try {{ fe = cw.frameElement; }} catch (_) {{ break; }}
                if (!fe) break;
                fe.scrollIntoView({{block: 'center', inline: 'center'}});
                cw = fe.ownerDocument && fe.ownerDocument.defaultView;
              }}
              r = el.getBoundingClientRect();
              [ox, oy] = __shadowCuaIframeOffset(el);
            }}
          }}
          const tag = el.tagName.toLowerCase();
          const t = (el.getAttribute('type') || '').toLowerCase();
          return {{
            exists: true,
            tag: tag,
            type: t,
            x: ox + r.left + r.width / 2,
            y: oy + r.top + r.height / 2,
            w: r.width,
            h: r.height,
            checked: typeof el.checked === 'boolean' ? el.checked : null,
            value: el.value !== undefined ? String(el.value) : null,
            ariaExpanded: el.getAttribute('aria-expanded'),
            ariaChecked: el.getAttribute('aria-checked'),
            disabled: Boolean(el.disabled)
          }};
        }})()
        """
        res = await self.evaluate(js, timeout_s=5.0)
        return res if isinstance(res, dict) else None

    async def _dispatch_mouse(
        self,
        x: float,
        y: float,
        *,
        button: str = "left",
        click_count: int = 1,
        move_first: bool = True,
    ) -> None:
        btn_mask = 1 if button == "left" else (2 if button == "right" else 4)
        if move_first:
            await self.send(
                "Input.dispatchMouseEvent",
                {"type": "mouseMoved", "x": x, "y": y, "button": "none"},
            )
        for count in range(1, click_count + 1):
            await self.send(
                "Input.dispatchMouseEvent",
                {
                    "type": "mousePressed",
                    "x": x,
                    "y": y,
                    "button": button,
                    "buttons": btn_mask,
                    "clickCount": count,
                },
            )
            await self.send(
                "Input.dispatchMouseEvent",
                {
                    "type": "mouseReleased",
                    "x": x,
                    "y": y,
                    "button": button,
                    "buttons": 0,
                    "clickCount": count,
                },
            )

    async def _dispatch_drag(
        self,
        x0: float,
        y0: float,
        x1: float,
        y1: float,
        *,
        steps: int = 16,
        step_delay_ms: int = 0,
    ) -> int:
        n = max(2, min(int(steps), 500))
        pts = [
            (x0 + (x1 - x0) * (i / (n - 1)), y0 + (y1 - y0) * (i / (n - 1)))
            for i in range(n)
        ]
        return await self._dispatch_stroke(pts, step_delay_ms=step_delay_ms)

    async def _dispatch_stroke(
        self,
        points: list[tuple[float, float]],
        *,
        step_delay_ms: int = 0,
    ) -> int:
        sent = 0
        x0, y0 = points[0]
        await self.send(
            "Input.dispatchMouseEvent",
            {"type": "mouseMoved", "x": x0, "y": y0, "button": "none", "buttons": 0},
        )
        sent += 1
        await self.send(
            "Input.dispatchMouseEvent",
            {"type": "mousePressed", "x": x0, "y": y0, "button": "left", "buttons": 1, "clickCount": 1},
        )
        sent += 1
        for xi, yi in points[1:]:
            if step_delay_ms > 0:
                await asyncio.sleep(step_delay_ms / 1000.0)
            await self.send(
                "Input.dispatchMouseEvent",
                {"type": "mouseMoved", "x": xi, "y": yi, "button": "left", "buttons": 1},
            )
            sent += 1
        xe, ye = points[-1]
        await self.send(
            "Input.dispatchMouseEvent",
            {"type": "mouseReleased", "x": xe, "y": ye, "button": "left", "buttons": 0, "clickCount": 1},
        )
        sent += 1
        return sent

    async def _dispatch_key(self, key: str, *, modifiers: int = 0) -> None:
        code, vk, text = _parse_key_spec(key)
        base: dict[str, Any] = {
            "key": " " if key.lower() == "space" else key,
            "code": code,
            "windowsVirtualKeyCode": vk,
            "nativeVirtualKeyCode": vk,
            "modifiers": modifiers,
        }
        down = dict(base)
        down["type"] = "keyDown"
        if text and not (modifiers & (2 | 1 | 4)):
            down["text"] = text
            down["unmodifiedText"] = text
        await self.send("Input.dispatchKeyEvent", down)
        up = dict(base)
        up["type"] = "keyUp"
        await self.send("Input.dispatchKeyEvent", up)

    async def _dispatch_hotkey(self, combo: str) -> None:
        mods, main_key = _split_hotkey(combo)
        mod_flags = 0
        for m in mods:
            mod_flags |= _MODIFIER_FLAGS.get(m.lower(), 0)
            code, vk, _ = _parse_key_spec(m)
            await self.send(
                "Input.dispatchKeyEvent",
                {
                    "type": "rawKeyDown",
                    "key": m,
                    "code": code,
                    "windowsVirtualKeyCode": vk,
                    "nativeVirtualKeyCode": vk,
                    "modifiers": mod_flags,
                },
            )
        if main_key:
            await self._dispatch_key(main_key, modifiers=mod_flags)
        for m in reversed(mods):
            code, vk, _ = _parse_key_spec(m)
            mod_flags &= ~_MODIFIER_FLAGS.get(m.lower(), 0)
            await self.send(
                "Input.dispatchKeyEvent",
                {
                    "type": "keyUp",
                    "key": m,
                    "code": code,
                    "windowsVirtualKeyCode": vk,
                    "nativeVirtualKeyCode": vk,
                    "modifiers": mod_flags,
                },
            )

    async def _set_element_value_js(
        self,
        *,
        ref_id: str | None,
        selector: str | None,
        value: str,
        is_select: bool = False,
    ) -> dict[str, Any]:
        sel = f'[data-shadow-id={json.dumps(ref_id)}]' if ref_id else (selector or "")
        js = f"""
        (() => {{
          {_PIERCING_HELPER_JS}
          const el = __shadowCuaFind({json.dumps(ref_id or '')}, {json.dumps(sel)});
          if (!el) return {{ok: false, error: 'Element not found'}};
          const win = (el.ownerDocument && el.ownerDocument.defaultView) || window;
          const tag = el.tagName.toLowerCase();
          const val = {json.dumps(value)};
          if (tag === 'select' || {'true' if is_select else 'false'}) {{
            if (tag !== 'select') return {{ok: false, error: 'Target is not a <select> element'}};
            const opts = Array.from(el.options);
            const lower = val.toLowerCase();
            let idx = opts.findIndex(o => o.value === val);
            if (idx < 0) idx = opts.findIndex(o => (o.textContent || '').trim() === val);
            if (idx < 0) idx = opts.findIndex(o => o.value.toLowerCase() === lower || (o.textContent || '').trim().toLowerCase() === lower);
            if (idx < 0) idx = opts.findIndex(o => (o.textContent || '').toLowerCase().includes(lower));
            if (idx < 0) return {{ok: false, error: 'Option not found: ' + val}};
            el.selectedIndex = idx;
            el.dispatchEvent(new win.Event('input', {{bubbles: true, composed: true}}));
            el.dispatchEvent(new win.Event('change', {{bubbles: true, composed: true}}));
            return {{ok: true, value: el.value, label: (opts[idx].textContent || '').trim()}};
          }}
          if (el.isContentEditable) {{
            el.innerText = val;
            el.dispatchEvent(new win.Event('input', {{bubbles: true, composed: true}}));
            el.dispatchEvent(new win.Event('change', {{bubbles: true, composed: true}}));
            return {{ok: true, value: el.innerText}};
          }}
          const proto = tag === 'textarea' ? win.HTMLTextAreaElement.prototype : win.HTMLInputElement.prototype;
          const setter = Object.getOwnPropertyDescriptor(proto, 'value')?.set;
          if (setter) setter.call(el, val);
          else el.value = val;
          el.dispatchEvent(new win.Event('input', {{bubbles: true, composed: true}}));
          el.dispatchEvent(new win.Event('change', {{bubbles: true, composed: true}}));
          return {{ok: true, value: String(el.value)}};
        }})()
        """
        res = await self.evaluate(js, timeout_s=5.0)
        return res if isinstance(res, dict) else {"ok": False, "error": "Unexpected JS result"}

    async def act(
        self,
        action: ActionSpec | dict[str, Any],
        *,
        settle_timeout_ms: int | None = None,
    ) -> ActionResult:
        """Execute a single zero-interference CDP action with host InterferenceAudit."""
        spec = action if isinstance(action, ActionSpec) else ActionSpec.model_validate(action)
        before = snapshot_host_state()
        t0 = time.perf_counter()

        kind = spec.action
        ref_id = spec.ref_id
        x = spec.x
        y = spec.y
        text = spec.text
        value = spec.value if spec.value is not None else text
        key = spec.key
        url = spec.url
        meta = spec.metadata or {}
        selector = meta.get("selector")
        clear_first = bool(meta.get("clear_first", False))
        effective_settle_ms = (
            settle_timeout_ms
            if settle_timeout_ms is not None
            else (int(spec.settle_timeout_ms) if spec.verify else 0)
        )
        frame_seq_before = self._frame_seq

        async def _finish(
            ok: bool,
            *,
            error: str | None = None,
            error_code: str | None = None,
            message: str = "",
            pattern_used: str = "cdp",
            target_xy: tuple[int, int] | None = None,
            new_value: str | None = None,
            new_toggle_state: str | None = None,
            frame_hash: str | None = None,
            details: dict[str, Any] | None = None,
            after_settle: bool = False,
        ) -> ActionResult:
            settle_info: dict[str, Any] | None = None
            settled: bool | None = None
            visual_changed: bool | None = None
            verify_ms = 0.0
            if ok and after_settle and spec.verify and effective_settle_ms > 0:
                tv0 = time.perf_counter()
                settle_info = await self.wait_for_settle(
                    timeout_ms=effective_settle_ms,
                    quiet_ms=10,
                    poll_ms=5,
                    since_frame_seq=frame_seq_before,
                )
                settled = bool(settle_info.get("settled", False))
                visual_changed = bool(settle_info.get("changed", False))
                verify_ms = round((time.perf_counter() - tv0) * 1000.0, 2)

            after = snapshot_host_state()
            audit = build_interference_audit(before, after, own_pid=self._own_pid)
            merged_meta = dict(details or {})
            if message:
                merged_meta["message"] = message
            if settle_info is not None:
                merged_meta["settle"] = settle_info

            verified = ok
            if ok and spec.expect_value is not None and new_value is not None:
                if spec.expect_value not in new_value:
                    verified = False
                    ok = False
                    error = f"Expected value containing {spec.expect_value!r}, got {new_value!r}"
                    error_code = "ASSERT_VALUE_MISMATCH"
            if ok and spec.expect_toggle_state is not None and new_toggle_state is not None:
                if spec.expect_toggle_state.lower() != new_toggle_state.lower():
                    verified = False
                    ok = False
                    error = (
                        f"Expected toggle_state {spec.expect_toggle_state!r}, "
                        f"got {new_toggle_state!r}"
                    )
                    error_code = "ASSERT_TOGGLE_MISMATCH"

            return ActionResult(
                ok=ok,
                action=kind,
                backend_used="cdp",
                target_ref_id=ref_id,
                target_hwnd=0,
                client_xy=target_xy,
                pattern_used=pattern_used,
                new_value=new_value,
                new_toggle_state=new_toggle_state,
                verified=verified,
                visual_changed=visual_changed,
                settled=settled,
                frame_hash=frame_hash or (self._hot_frame.frame_hash if self._hot_frame else None),
                error=error,
                error_code=error_code,
                latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                verify_ms=verify_ms,
                audit=audit,
                metadata=merged_meta,
            )

        if not self.is_running:
            return await _finish(
                False,
                error="CDP_NOT_CONNECTED: Call launch_isolated() or attach() first.",
                error_code="CDP_NOT_CONNECTED",
            )

        try:
            async with self._lock:
                if kind == "navigate":
                    target_url = url or value or text or ""
                    if not target_url:
                        return await _finish(
                            False, error="navigate requires url", error_code="MISSING_URL"
                        )
                    await self.navigate(target_url)
                    return await _finish(
                        True,
                        message=f"Navigated to {self._last_url}",
                        pattern_used="Page.navigate",
                        details={"url": self._last_url, "title": self._last_title},
                    )

                if kind == "wait":
                    ms = int(spec.wait_ms if spec.wait_ms is not None else 250)
                    if spec.wait_ms is None and value and str(value).isdigit():
                        ms = int(value)
                    ms = max(0, min(ms, 30000))
                    await asyncio.sleep(ms / 1000.0)
                    settle = await self.wait_for_settle(timeout_ms=200, quiet_ms=40)
                    return await _finish(
                        True,
                        message=f"Waited {ms}ms",
                        pattern_used="wait_for_settle",
                        details={"waited_ms": ms, "settle": settle},
                    )

                if kind == "screenshot":
                    frame = await self.capture_screenshot(prefer_hot=True)
                    return await _finish(
                        True,
                        message=f"Captured {frame.source} frame ({len(frame.data)} bytes)",
                        pattern_used=f"cdp_{frame.source}",
                        frame_hash=frame.frame_hash,
                        details={
                            "source": frame.source,
                            "width": frame.width,
                            "height": frame.height,
                            "frame_hash": frame.frame_hash,
                            "bytes": len(frame.data),
                        },
                    )

                target_info: dict[str, Any] | None = None
                if ref_id or selector:
                    target_info = await self._resolve_element_center(
                        ref_id=ref_id, selector=selector
                    )
                    if target_info is None:
                        return await _finish(
                            False,
                            error=f"ELEMENT_NOT_FOUND: {ref_id or selector}",
                            error_code="ELEMENT_NOT_FOUND",
                        )
                    tx = float(target_info["x"])
                    ty = float(target_info["y"])
                elif x is not None and y is not None:
                    tx = float(x)
                    ty = float(y)
                else:
                    tx = self._viewport[0] / 2.0
                    ty = self._viewport[1] / 2.0

                target_xy = (round(tx), round(ty))

                if kind == "click":
                    await self._dispatch_mouse(tx, ty, button="left", click_count=1)
                    return await _finish(
                        True,
                        message=f"Clicked {target_xy}",
                        pattern_used="Input.dispatchMouseEvent",
                        target_xy=target_xy,
                        details={"xy": list(target_xy), "ref_id": ref_id},
                        after_settle=True,
                    )

                if kind == "double_click":
                    await self._dispatch_mouse(tx, ty, button="left", click_count=2)
                    return await _finish(
                        True,
                        message=f"Double-clicked {target_xy}",
                        pattern_used="Input.dispatchMouseEvent",
                        target_xy=target_xy,
                        details={"xy": list(target_xy), "ref_id": ref_id},
                        after_settle=True,
                    )

                if kind == "right_click":
                    await self._dispatch_mouse(tx, ty, button="right", click_count=1)
                    return await _finish(
                        True,
                        message=f"Right-clicked {target_xy}",
                        pattern_used="Input.dispatchMouseEvent",
                        target_xy=target_xy,
                        details={"xy": list(target_xy), "ref_id": ref_id},
                        after_settle=True,
                    )

                if kind == "mouse_down":
                    await self.send(
                        "Input.dispatchMouseEvent",
                        {"type": "mouseMoved", "x": tx, "y": ty, "button": "none", "buttons": 0},
                    )
                    await self.send(
                        "Input.dispatchMouseEvent",
                        {"type": "mousePressed", "x": tx, "y": ty, "button": "left", "buttons": 1, "clickCount": 1},
                    )
                    return await _finish(
                        True,
                        message=f"Mouse down at {target_xy}",
                        pattern_used="Input.dispatchMouseEvent",
                        target_xy=target_xy,
                        details={"xy": list(target_xy), "events": 2},
                    )

                if kind == "mouse_up":
                    await self.send(
                        "Input.dispatchMouseEvent",
                        {"type": "mouseReleased", "x": tx, "y": ty, "button": "left", "buttons": 0, "clickCount": 1},
                    )
                    return await _finish(
                        True,
                        message=f"Mouse up at {target_xy}",
                        pattern_used="Input.dispatchMouseEvent",
                        target_xy=target_xy,
                        details={"xy": list(target_xy), "events": 1},
                        after_settle=True,
                    )

                if kind == "drag":
                    if spec.to_x is None or spec.to_y is None:
                        return await _finish(
                            False,
                            error="drag requires to_x and to_y",
                            error_code="INVALID_PARAMS",
                        )
                    steps = int(spec.steps if spec.steps is not None else 16)
                    delay_ms = int(spec.step_delay_ms if spec.step_delay_ms is not None else 0)
                    events = await self._dispatch_drag(
                        tx, ty, float(spec.to_x), float(spec.to_y),
                        steps=steps, step_delay_ms=delay_ms,
                    )
                    end_xy = (round(float(spec.to_x)), round(float(spec.to_y)))
                    return await _finish(
                        True,
                        message=f"Dragged {target_xy} -> {end_xy} ({events} events)",
                        pattern_used="Input.dispatchMouseEvent",
                        target_xy=end_xy,
                        details={"from": list(target_xy), "to": list(end_xy), "events": events},
                        after_settle=True,
                    )

                if kind == "stroke":
                    if not spec.points or len(spec.points) < 2:
                        return await _finish(
                            False,
                            error="stroke requires at least 2 points",
                            error_code="INVALID_PARAMS",
                        )
                    delay_ms = int(spec.step_delay_ms if spec.step_delay_ms is not None else 0)
                    pts = [(float(p[0]), float(p[1])) for p in spec.points]
                    events = await self._dispatch_stroke(pts, step_delay_ms=delay_ms)
                    end_xy = (round(pts[-1][0]), round(pts[-1][1]))
                    return await _finish(
                        True,
                        message=f"Stroked {len(pts)} pts ({events} events)",
                        pattern_used="Input.dispatchMouseEvent",
                        target_xy=end_xy,
                        details={"points": len(pts), "events": events},
                        after_settle=True,
                    )

                if kind == "toggle":
                    desired: bool | None = None
                    if value is not None:
                        lv = str(value).strip().lower()
                        if lv in ("on", "true", "1", "checked", "yes"):
                            desired = True
                        elif lv in ("off", "false", "0", "unchecked", "no"):
                            desired = False

                    current: bool | None = None
                    if target_info is not None:
                        if target_info.get("checked") is not None:
                            current = bool(target_info["checked"])
                        elif target_info.get("ariaChecked") in ("true", "false"):
                            current = target_info["ariaChecked"] == "true"

                    toggled = False
                    if desired is None or current is None or current != desired:
                        await self._dispatch_mouse(tx, ty, button="left", click_count=1)
                        toggled = True

                    new_info = (
                        await self._resolve_element_center(
                            ref_id=ref_id, selector=selector, scroll_into_view=False
                        )
                        if (ref_id or selector)
                        else None
                    )
                    new_state = None
                    if new_info is not None:
                        if new_info.get("checked") is not None:
                            new_state = "on" if new_info["checked"] else "off"
                        elif new_info.get("ariaChecked") in ("true", "false"):
                            new_state = "on" if new_info["ariaChecked"] == "true" else "off"

                    return await _finish(
                        True,
                        message=f"Toggle {'executed' if toggled else 'already in desired state'}",
                        pattern_used="Input.dispatchMouseEvent",
                        target_xy=target_xy,
                        new_toggle_state=new_state,
                        details={"toggled": toggled, "new_toggle_state": new_state, "ref_id": ref_id},
                        after_settle=toggled,
                    )

                if kind == "select":
                    if (ref_id or selector) and target_info and target_info.get("tag") == "select":
                        if value is None:
                            return await _finish(
                                False,
                                error="select on <select> requires value",
                                error_code="MISSING_VALUE",
                            )
                        res = await self._set_element_value_js(
                            ref_id=ref_id, selector=selector, value=str(value), is_select=True
                        )
                        if not res.get("ok"):
                            return await _finish(
                                False,
                                error=str(res.get("error") or "Select failed"),
                                error_code="SELECT_FAILED",
                            )
                        return await _finish(
                            True,
                            message=f"Selected '{res.get('label')}' ({res.get('value')})",
                            pattern_used="DOM.selectOption",
                            target_xy=target_xy,
                            new_value=str(res.get("value")),
                            details=res,
                            after_settle=True,
                        )
                    await self._dispatch_mouse(tx, ty, button="left", click_count=1)
                    return await _finish(
                        True,
                        message=f"Selected element at {target_xy}",
                        pattern_used="Input.dispatchMouseEvent",
                        target_xy=target_xy,
                        details={"xy": list(target_xy), "ref_id": ref_id},
                        after_settle=True,
                    )

                if kind == "set_value":
                    if value is None:
                        return await _finish(
                            False,
                            error="set_value requires value/text",
                            error_code="MISSING_VALUE",
                        )
                    if ref_id or selector:
                        is_sel = bool(target_info and target_info.get("tag") == "select")
                        res = await self._set_element_value_js(
                            ref_id=ref_id,
                            selector=selector,
                            value=str(value),
                            is_select=is_sel,
                        )
                        if not res.get("ok"):
                            return await _finish(
                                False,
                                error=str(res.get("error") or "set_value failed"),
                                error_code="SET_VALUE_FAILED",
                            )
                        return await _finish(
                            True,
                            message=f"Set value to {res.get('value')!r}",
                            pattern_used="DOM.selectOption" if is_sel else "DOM.setValue",
                            target_xy=target_xy,
                            new_value=str(res.get("value")),
                            details=res,
                            after_settle=True,
                        )
                    await self._dispatch_mouse(tx, ty, button="left", click_count=1)
                    await self._dispatch_hotkey("Ctrl+a")
                    await self._dispatch_key("Backspace")
                    await self.send("Input.insertText", {"text": str(value)})
                    return await _finish(
                        True,
                        message="Typed replacement value",
                        pattern_used="Input.insertText",
                        target_xy=target_xy,
                        new_value=str(value),
                        details={"length": len(str(value))},
                        after_settle=True,
                    )

                if kind == "type_text":
                    to_type = text if text is not None else (value or "")
                    if ref_id or selector or (x is not None and y is not None):
                        await self._dispatch_mouse(tx, ty, button="left", click_count=1)
                    if clear_first:
                        await self._dispatch_hotkey("Ctrl+a")
                        await self._dispatch_key("Backspace")
                    if to_type:
                        type_mode = str(meta.get("mode") or "insert_text").lower()
                        lines = str(to_type).split("\n")
                        for idx, line in enumerate(lines):
                            if line:
                                if type_mode == "keystrokes":
                                    for ch in line:
                                        await self._dispatch_key(ch)
                                else:
                                    await self.send("Input.insertText", {"text": line})
                            if idx < len(lines) - 1:
                                await self._dispatch_key("Enter")
                    new_val: str | None = None
                    if ref_id or selector:
                        check = await self._resolve_element_center(
                            ref_id=ref_id, selector=selector, scroll_into_view=False
                        )
                        if check is not None:
                            new_val = check.get("value")
                    return await _finish(
                        True,
                        message=f"Typed {len(str(to_type))} chars",
                        pattern_used="Input.insertText",
                        target_xy=target_xy,
                        new_value=new_val,
                        details={"length": len(str(to_type)), "ref_id": ref_id},
                        after_settle=True,
                    )

                if kind == "key":
                    if not key:
                        return await _finish(
                            False, error="key action requires key", error_code="MISSING_KEY"
                        )
                    mod_flags = 0
                    for m in spec.modifiers or []:
                        mod_flags |= _MODIFIER_FLAGS.get(str(m).lower(), 0)
                    await self._dispatch_key(key, modifiers=mod_flags)
                    return await _finish(
                        True,
                        message=f"Pressed key {key}",
                        pattern_used="Input.dispatchKeyEvent",
                        details={"key": key, "modifiers": mod_flags},
                        after_settle=True,
                    )

                if kind == "hotkey":
                    combo = key or value or ""
                    if not combo:
                        mods = list(spec.modifiers or [])
                        if not mods:
                            return await _finish(
                                False,
                                error="hotkey action requires key",
                                error_code="MISSING_KEY",
                            )
                        combo = "+".join(mods)
                    elif spec.modifiers:
                        combo = "+".join(list(spec.modifiers) + [combo])
                    await self._dispatch_hotkey(combo)
                    return await _finish(
                        True,
                        message=f"Sent hotkey {combo}",
                        pattern_used="Input.dispatchKeyEvent",
                        details={"hotkey": combo},
                        after_settle=True,
                    )

                if kind == "scroll":
                    delta_raw = spec.delta
                    if delta_raw is None:
                        delta_raw = -360
                    # Match Win32 semantics where negative delta scrolls down -> positive deltaY.
                    delta_y = -float(delta_raw)
                    await self.send(
                        "Input.dispatchMouseEvent",
                        {
                            "type": "mouseWheel",
                            "x": tx,
                            "y": ty,
                            "deltaX": 0,
                            "deltaY": delta_y,
                        },
                    )
                    return await _finish(
                        True,
                        message=f"Scrolled deltaY={round(delta_y)} at {target_xy}",
                        pattern_used="Input.dispatchMouseEvent",
                        target_xy=target_xy,
                        details={"xy": list(target_xy), "delta_y": delta_y},
                        after_settle=True,
                    )

                if kind in ("expand", "collapse"):
                    want_open = kind == "expand"
                    current_exp = (
                        target_info.get("ariaExpanded") if target_info is not None else None
                    )
                    clicked = False
                    if (
                        current_exp is None
                        or (want_open and current_exp != "true")
                        or (not want_open and current_exp != "false")
                    ):
                        await self._dispatch_mouse(tx, ty, button="left", click_count=1)
                        clicked = True
                    return await _finish(
                        True,
                        message=f"{kind} {'executed' if clicked else 'already satisfied'}",
                        pattern_used="Input.dispatchMouseEvent",
                        target_xy=target_xy,
                        details={"clicked": clicked, "ref_id": ref_id},
                        after_settle=clicked,
                    )

                return await _finish(
                    False,
                    error=f"Unsupported CDP action: {kind}",
                    error_code="UNSUPPORTED_ACTION",
                )
        except Exception as exc:
            return await _finish(
                False,
                error=f"CDP_ACTION_ERROR: {exc}",
                error_code="CDP_ACTION_ERROR",
            )

    # --- v2 Browser Capabilities ---

    async def browser_prepare(
        self,
        *,
        strategy: str = "isolated",
        cdp_url: str | None = None,
        url: str | None = None,
        headless: bool = True,
        width: int | None = None,
        height: int | None = None,
    ) -> dict[str, Any]:
        """Prepare either an isolated headless CDP instance or attach to an existing browser endpoint."""
        strat = strategy.strip().lower()
        if strat == "existing_profile":
            if cdp_url:
                ws = await self.attach(cdp_url)
                if url:
                    await self.navigate(url)
                return {"ok": True, "strategy": strat, "ws_url": ws, "url": self._last_url}
            for port in (9222, 9229, 9333):
                try:
                    ws = await self.attach(f"http://127.0.0.1:{port}", timeout_s=2.0)
                    if url:
                        await self.navigate(url)
                    return {"ok": True, "strategy": strat, "ws_url": ws, "port": port, "url": self._last_url}
                except Exception:
                    continue
            return {
                "ok": False,
                "strategy": strat,
                "error_code": "CDP_EXISTING_ENDPOINT_NOT_FOUND",
                "error": "No existing browser CDP endpoint found on ports 9222/9229/9333; pass cdp_url or restart Chrome with --remote-debugging-port=9222",
            }
        ws = await self.launch_isolated(url=url, headless=headless, width=width, height=height)
        return {"ok": True, "strategy": "isolated", "ws_url": ws, "port": self._debug_port, "url": self._last_url}

    async def list_tabs(self) -> list[dict[str, Any]]:
        if not self._debug_port:
            return [{"id": "active", "url": self._last_url, "title": self._last_title, "active": True}]
        async with httpx.AsyncClient(timeout=3.0, trust_env=False) as client:
            resp = await client.get(f"http://127.0.0.1:{self._debug_port}/json/list")
            resp.raise_for_status()
            targets = resp.json()
        return [
            {
                "id": str(t.get("id") or ""),
                "title": str(t.get("title") or ""),
                "url": str(t.get("url") or ""),
                "ws_url": str(t.get("webSocketDebuggerUrl") or ""),
                "active": str(t.get("webSocketDebuggerUrl") or "") == (self._ws_url or ""),
            }
            for t in targets
            if t.get("type") == "page"
        ]

    async def new_tab(self, url: str = "about:blank") -> dict[str, Any]:
        res = await self.send("Target.createTarget", {"url": url})
        target_id = str(res.get("targetId") or "")
        await asyncio.sleep(0.1)
        return {"ok": bool(target_id), "tab_id": target_id, "url": url}

    async def switch_tab(self, tab_id: str) -> dict[str, Any]:
        tabs = await self.list_tabs()
        target = next((t for t in tabs if t["id"] == tab_id), None)
        if not target or not target.get("ws_url"):
            return {"ok": False, "error": f"Tab {tab_id!r} not found"}
        # Detach old websocket cleanly without terminating browser subprocess
        old_ws = self._ws
        old_task = self._reader_task
        self._closed = True
        if old_ws is not None:
            try:
                await asyncio.wait_for(old_ws.close(), timeout=1.0)
            except Exception:
                pass
        if old_task is not None:
            old_task.cancel()
            try:
                await asyncio.wait_for(old_task, timeout=0.5)
            except Exception:
                pass
        self._pending.clear()
        await self._connect_ws(target["ws_url"], start_screencast=True)
        self._last_url = target["url"]
        self._last_title = target["title"]
        return {"ok": True, "tab_id": tab_id, "url": target["url"], "title": target["title"]}

    async def close_tab(self, tab_id: str) -> dict[str, Any]:
        await self.send("Target.closeTarget", {"targetId": tab_id})
        return {"ok": True, "tab_id": tab_id}

    async def browser_dialog(
        self,
        action: str = "inspect",
        *,
        prompt_text: str | None = None,
    ) -> dict[str, Any]:
        act_low = action.strip().lower()
        if act_low == "inspect":
            return {
                "ok": True,
                "open": self._pending_dialog is not None,
                "dialog": self._pending_dialog,
            }
        if self._pending_dialog is None:
            return {"ok": False, "error_code": "NO_OPEN_DIALOG", "error": "No JavaScript dialog is currently open"}
        accept = act_low == "accept"
        params: dict[str, Any] = {"accept": accept}
        if accept and prompt_text is not None:
            params["promptText"] = prompt_text
        dialog_copy = dict(self._pending_dialog)
        await self.send("Page.handleJavaScriptDialog", params)
        self._pending_dialog = None
        return {"ok": True, "action": act_low, "dialog": dialog_copy}

    async def browser_set_input_files(
        self,
        ref_id: str,
        files: list[str],
    ) -> dict[str, Any]:
        if not files:
            return {"ok": False, "error_code": "INVALID_PARAMS", "error": "files must be non-empty"}
        resolved_files: list[str] = []
        for f in files:
            if not os.path.isabs(f):
                return {"ok": False, "error_code": "PATH_NOT_ABSOLUTE", "error": f"Path must be absolute: {f}"}
            if os.path.islink(f):
                return {"ok": False, "error_code": "SYMLINK_REJECTED", "error": f"Symlinks are rejected: {f}"}
            if not os.path.isfile(f):
                return {"ok": False, "error_code": "FILE_NOT_FOUND", "error": f"Not a regular file: {f}"}
            resolved_files.append(f)

        sel = f'[data-shadow-id="{ref_id}"]'
        doc = await self.send("DOM.getDocument", {"depth": 1})
        root_node_id = int(((doc.get("root") or {}).get("nodeId")) or 0)
        q = await self.send(
            "DOM.querySelector",
            {"nodeId": root_node_id, "selector": sel},
        )
        node_id = int(q.get("nodeId") or 0)
        if node_id == 0:
            # Pierce open Shadow DOM / same-origin iframes via Runtime.evaluate -> DOM.requestNode.
            eval_res = await self.send(
                "Runtime.evaluate",
                {
                    "expression": (
                        f"(() => {{ {_PIERCING_HELPER_JS} "
                        f"return __shadowCuaFind({json.dumps(ref_id)}, {json.dumps(sel)}); }})()"
                    ),
                    "returnByValue": False,
                },
            )
            obj_id = ((eval_res.get("result") or {}).get("objectId"))
            if obj_id:
                req_res = await self.send("DOM.requestNode", {"objectId": obj_id})
                node_id = int(req_res.get("nodeId") or 0)
        if node_id == 0:
            return {"ok": False, "error_code": "ELEMENT_NOT_FOUND", "error": f"Ref {ref_id!r} not found in DOM"}
        is_file_input = await self.evaluate(
            f"(() => {{ {_PIERCING_HELPER_JS} "
            f"const el = __shadowCuaFind({json.dumps(ref_id)}, {json.dumps(sel)}); "
            "return Boolean(el && el.tagName.toLowerCase()==='input' && (el.type||'').toLowerCase()==='file'); })()"
        )
        if not is_file_input:
            return {"ok": False, "error_code": "NOT_FILE_INPUT", "error": f"Ref {ref_id!r} is not <input type=file>"}
        await self.send("DOM.setFileInputFiles", {"nodeId": node_id, "files": resolved_files})
        return {"ok": True, "ref_id": ref_id, "files": resolved_files, "count": len(resolved_files)}

    async def browser_download(
        self,
        ref_id: str,
        destination_root: str,
        *,
        timeout_s: float = 15.0,
    ) -> dict[str, Any]:
        dest = os.path.abspath(destination_root)
        os.makedirs(dest, exist_ok=True)
        try:
            await self.send(
                "Browser.setDownloadBehavior",
                {"behavior": "allowAndName", "downloadPath": dest, "eventsEnabled": True},
            )
        except Exception:
            await self.send(
                "Page.setDownloadBehavior",
                {"behavior": "allow", "downloadPath": dest},
            )

        before_files = set(os.listdir(dest))
        prev_guid = self._last_download_guid
        click_res = await self.act(ActionSpec(action="click", backend="cdp", ref_id=ref_id, verify=False))
        if not click_res.ok:
            return {"ok": False, "error": click_res.error, "error_code": click_res.error_code}

        deadline = time.perf_counter() + timeout_s
        guid = None
        while time.perf_counter() < deadline:
            if self._last_download_guid and self._last_download_guid != prev_guid:
                guid = self._last_download_guid
                break
            # Fallback for builds that emit file directly without Browser.downloadWillBegin
            new_files = [f for f in set(os.listdir(dest)) - before_files if not f.endswith(".crdownload")]
            if new_files:
                fpath = os.path.join(dest, new_files[0])
                return {
                    "ok": True,
                    "path": fpath,
                    "filename": new_files[0],
                    "bytes": os.path.getsize(fpath),
                }
            await asyncio.sleep(0.05)

        if guid is None:
            return {"ok": False, "error_code": "DOWNLOAD_TIMEOUT", "error": "Download did not start in time"}

        ev = self._download_events.setdefault(guid, asyncio.Event())
        rem = max(0.5, deadline - time.perf_counter())
        try:
            await asyncio.wait_for(ev.wait(), timeout=rem)
        except asyncio.TimeoutError:
            return {"ok": False, "error_code": "DOWNLOAD_TIMEOUT", "error": "Download did not finish in time"}

        info = self._downloads.get(guid) or {}
        if info.get("state") != "completed":
            return {"ok": False, "error_code": "DOWNLOAD_CANCELED", "error": f"Download state: {info.get('state')}"}

        # `allowAndName` saves as `<guid>` inside dest; rename to suggested filename safely
        suggested = os.path.basename(info.get("suggested_filename") or f"{guid}.bin")
        raw_path = os.path.join(dest, guid)
        final_path = os.path.join(dest, suggested)
        if os.path.isfile(raw_path):
            if os.path.abspath(raw_path) != os.path.abspath(final_path):
                if os.path.exists(final_path):
                    os.remove(final_path)
                os.replace(raw_path, final_path)
        elif not os.path.isfile(final_path):
            new_files = [f for f in set(os.listdir(dest)) - before_files if not f.endswith(".crdownload")]
            if new_files:
                final_path = os.path.join(dest, new_files[0])
        size_bytes = os.path.getsize(final_path) if os.path.isfile(final_path) else info.get("received_bytes", 0)
        return {
            "ok": True,
            "guid": guid,
            "path": final_path,
            "filename": os.path.basename(final_path),
            "bytes": size_bytes,
            "url": info.get("url", ""),
        }

    async def browser_motion_policy(self, mode: str = "reduce") -> dict[str, Any]:
        m = mode.strip().lower()
        if m in ("clear", "none", "default"):
            await self.send("Emulation.setEmulatedMedia", {"features": []})
            return {"ok": True, "mode": "clear"}
        if m not in ("reduce", "no-preference"):
            return {"ok": False, "error_code": "INVALID_PARAMS", "error": "mode must be reduce | no-preference | clear"}
        await self.send(
            "Emulation.setEmulatedMedia",
            {"features": [{"name": "prefers-reduced-motion", "value": m}]},
        )
        return {"ok": True, "mode": m}

    # --- v3 Observability & Auth State Persistence ---

    async def get_console_logs(
        self,
        *,
        clear: bool = False,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """Return captured console/log entries from the bounded ring buffer."""
        items = list(self._console_logs)
        if clear:
            self._console_logs.clear()
        if limit <= 0:
            return []
        return [dict(e) for e in items[-limit:]]

    async def get_network_logs(
        self,
        *,
        clear: bool = False,
        limit: int = 50,
        url_contains: str | None = None,
    ) -> list[dict[str, Any]]:
        """Return captured correlated network request/response entries."""
        items = list(self._network_logs)
        if clear:
            self._network_logs.clear()
            self._network_by_id.clear()
        if url_contains is not None:
            items = [e for e in items if url_contains in e.get("url", "")]
        if limit <= 0:
            return []
        return [dict(e) for e in items[-limit:]]

    async def export_storage_state(self) -> dict[str, Any]:
        """Export cookies and current-origin localStorage into a portable state dict."""
        cookies_res = await self.send("Network.getAllCookies", timeout_s=10.0)
        cookies = list(cookies_res.get("cookies") or [])
        origin_entry = await self.evaluate(
            """(() => {
              const origin = location.origin;
              if (!origin || origin === 'null') return null;
              const items = [];
              try {
                for (let i = 0; i < localStorage.length; i++) {
                  const k = localStorage.key(i);
                  if (k !== null) items.push({name: k, value: localStorage.getItem(k) ?? ''});
                }
              } catch (_) {}
              return {origin, localStorage: items};
            })()""",
            timeout_s=5.0,
        )
        origins = [origin_entry] if isinstance(origin_entry, dict) else []
        return {"cookies": cookies, "origins": origins}

    async def import_storage_state(self, state: dict[str, Any]) -> dict[str, Any]:
        """Restore cookies and matching current-origin localStorage from a state dict."""
        allowed_cookie_keys = {
            "name",
            "value",
            "url",
            "domain",
            "path",
            "secure",
            "httpOnly",
            "sameSite",
            "expires",
            "priority",
            "sameParty",
            "sourceScheme",
            "sourcePort",
            "partitionKey",
        }
        sanitized_cookies: list[dict[str, Any]] = []
        for raw in state.get("cookies") or []:
            if not isinstance(raw, dict) or "name" not in raw or "value" not in raw:
                continue
            cookie: dict[str, Any] = {
                k: v for k, v in raw.items() if k in allowed_cookie_keys and v is not None
            }
            # CDP rejects non-positive sentinel expires values returned for session cookies.
            if "expires" in cookie and isinstance(cookie["expires"], (int, float)) and cookie["expires"] <= 0:
                cookie.pop("expires", None)
            sanitized_cookies.append(cookie)

        cookies_set = 0
        if sanitized_cookies:
            await self.send("Network.setCookies", {"cookies": sanitized_cookies}, timeout_s=10.0)
            cookies_set = len(sanitized_cookies)

        local_storage_set = 0
        origins = state.get("origins") or []
        if origins:
            current_origin = await self.evaluate("location.origin", timeout_s=5.0)
            for entry in origins:
                if not isinstance(entry, dict) or entry.get("origin") != current_origin:
                    continue
                items = [
                    {"name": str(it["name"]), "value": str(it.get("value", ""))}
                    for it in (entry.get("localStorage") or [])
                    if isinstance(it, dict) and "name" in it
                ]
                if not items:
                    continue
                count = await self.evaluate(
                    f"(() => {{ const items = {json.dumps(items)}; "
                    "for (const it of items) localStorage.setItem(it.name, it.value); "
                    "return items.length; })()",
                    timeout_s=5.0,
                )
                local_storage_set += int(count or 0)

        return {"cookies_set": cookies_set, "local_storage_set": local_storage_set}

    async def export_pdf(
        self,
        *,
        landscape: bool = False,
        print_background: bool = True,
    ) -> dict[str, Any]:
        """Render the current page to PDF via Page.printToPDF."""
        res = await self.send(
            "Page.printToPDF",
            {
                "landscape": bool(landscape),
                "printBackground": bool(print_background),
            },
            timeout_s=30.0,
        )
        pdf_b64 = str(res.get("data") or "")
        raw = base64.b64decode(pdf_b64) if pdf_b64 else b""
        return {"pdf_b64": pdf_b64, "bytes": len(raw)}

    async def close(self) -> None:
        """Cleanly close the CDP session, terminate our spawned browser, and delete temp profile."""
        self._closed = True
        self._screencast_active = False

        ws = self._ws
        self._ws = None
        if ws is not None:
            try:
                await asyncio.wait_for(
                    ws.send(json.dumps({"id": 999999, "method": "Page.stopScreencast"})),
                    timeout=0.5,
                )
            except Exception:
                pass
            try:
                await asyncio.wait_for(
                    ws.send(json.dumps({"id": 1000000, "method": "Browser.close"})),
                    timeout=0.5,
                )
            except Exception:
                pass
            try:
                await asyncio.wait_for(ws.close(), timeout=1.5)
            except Exception:
                pass

        task = self._reader_task
        self._reader_task = None
        if task is not None:
            task.cancel()
            try:
                await asyncio.wait_for(task, timeout=1.0)
            except (asyncio.CancelledError, asyncio.TimeoutError, Exception):
                pass

        for fut in list(self._pending.values()):
            if not fut.done():
                fut.cancel()
        self._pending.clear()

        proc = self._proc
        self._proc = None
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                if sys.platform == "win32":
                    subprocess.run(
                        ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        check=False,
                    )
                else:
                    proc.kill()
                try:
                    proc.wait(timeout=2.0)
                except Exception:
                    pass
            except Exception:
                pass
        elif proc is not None and sys.platform == "win32":
            # Ensure no lingering descendant GPU/renderer processes from our own PID tree.
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )

        self._own_pid = None
        self._hot_frame = None
        self._frame_seq = 0
        self._console_logs.clear()
        self._network_logs.clear()
        self._network_by_id.clear()

        user_dir = self._user_data_dir
        self._user_data_dir = None
        if user_dir and os.path.isdir(user_dir):
            for _ in range(5):
                try:
                    shutil.rmtree(user_dir, ignore_errors=False)
                    break
                except OSError:
                    await asyncio.sleep(0.15)
            else:
                shutil.rmtree(user_dir, ignore_errors=True)
