"""Flow (Google Labs / FX) image generation via the modern flow.google.com protocol.

Port of the "flow-chrome / BX" engine used by AI Video Studio (Tool 42):
  * Chrome (for Testing) runs with a DEDICATED profile per account -> keeps the login session.
  * Every API call runs INSIDE the flow.google.com page (same-origin fetch) so it carries
    the session cookies by itself -> no Bearer token needed.
  * reCAPTCHA Enterprise token is minted in-page (single use).
  * RPC `ogiZ0b` returns the image link (https://flow-content.google/image/<mediaId>) -> download.

Reference implementation: D:/AI Video Studio/nova/flow-chrome/gen-bx.js
"""
from __future__ import annotations

import json
import logging
import os
import random
import socket
import subprocess
import threading
import time
import urllib.request
from urllib.parse import urlsplit
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger("inew.flow_browser")

FLOW_ORIGIN = "https://flow.google.com"
BATCHEXECUTE_PATH = "/_/AiSandboxAngularFrontend/data/batchexecute"
SITE_KEY = "6LdsFiUsAAAAAIjVDZcuLhaHiDn5nnHVXVRQGeMV"
RPC_IMAGE = "ogiZ0b"
RPC_CREDITS = "nzlxg"

# ---------------------------------------------------------------------------
# Schema captured LIVE from the Flow UI on 2026-11-21 (see _fresh_payload_ogiZ0b.json).
#
# f.req = [[["ogiZ0b", "<json scene list>", null, "generic"]]]
# inner = [ null, [scene, ...], 1, ctx, [client_uuid] ]
# scene = [ null, null, null, seed, aspect_slot, model, null, ctx,
#           [[[prompt]]], null, null, null, uuid_a, uuid_b, 4 ]
# ctx   = [ null, 22, null, null, null, project_id, null, null, null, null,
#           [recaptcha_token, 1] ]
# ---------------------------------------------------------------------------

# Model key used by the current Flow UI chip ("Nano Banana 2.1" / banana).
MODEL_BELUGA = "BELUGA"
MODELS_IMAGE = (MODEL_BELUGA, "BELUGA_THINKING_LOW", "BELUGA_THINKING_MED",
                "BELUGA_THINKING_HIGH", "BELUGA_VERTEX", "NARWHAL", "HARBOR_SEAL")

# Aspect-ratio slot numbers (slot -> w/h).  Taken from the Flow chunk's own
# table:  kza = Map([[1,1],[2,.5625],[3,16/9],[4,.75],[5,4/3],[14,8],[12,4],
#                    [10,21/9],[7,1.5],[9,1.25],[8,.8],[6,2/3],[11,.25],[13,.125]])
ASPECT_SLOT_BY_RATIO = {
    "1:1": 1, "9:16": 2, "16:9": 3, "3:4": 4, "4:3": 5, "2:3": 6, "3:2": 7,
    "4:5": 8, "5:4": 9, "21:9": 10, "1:4": 11, "4:1": 12, "1:8": 13, "8:1": 14,
}
ASPECT_RATIO_BY_SLOT = {v: k for k, v in ASPECT_SLOT_BY_RATIO.items()}

# Trailing flag on every scene in the live capture.
SCENE_TAIL_FLAG = 4
# Context slot 1 - entity type (22 = media generation context).
CTX_ENTITY_TYPE = 22

CHROME_CANDIDATES = [
    Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
    Path(os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe")),
    Path(r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"),
    Path(os.path.expandvars(r"%APPDATA%\AI Video Studio Independent\cft\chrome-win64\chrome.exe")),
]

# Chrome flags that hide automation traces and ensure generation NEVER steals user focus or tabs.
STEALTH_FLAGS = [
    "--no-first-run",
    "--no-default-browser-check",
    "--no-service-autorun",
    "--disable-sync",
    "--hide-crash-restore-bubble",
    "--disable-session-crashed-bubble",
    "--no-restore-session-state",
    "--disable-features=Translate,OptimizationHints",
    "--disable-background-timer-throttling",
    "--disable-renderer-backgrounding",
    "--disable-backgrounding-occluded-windows",
    "--mute-audio",
    "--disable-gpu",
    "--disable-software-rasterizer",
    "--disable-accelerated-video-decode",
    "--disable-blink-features=AutomationControlled",
    "--disable-infobars",
]

def clean_profile_locks(profile_dir: Path) -> None:
    for f in ("SingletonLock", "SingletonSocket", "SingletonCookie", "DevToolsActivePort"):
        try:
            p = profile_dir / f
            if p.exists():
                p.unlink()
        except Exception:
            pass

def wipe_sessions(profile_dir: Path) -> None:
    for rel in ("Default/Current Session", "Default/Current Tabs", "Default/Last Session", "Default/Last Tabs",
                "Current Session", "Current Tabs", "Last Session", "Last Tabs"):
        try:
            p = profile_dir / rel
            if p.exists():
                p.unlink()
        except Exception:
            pass
    for sdir in ("Default/Sessions", "Sessions"):
        try:
            import shutil
            sp = profile_dir / sdir
            if sp.exists():
                shutil.rmtree(sp, ignore_errors=True)
        except Exception:
            pass

def mark_clean_exit(profile_dir: Path) -> None:
    for rel in ("Default/Preferences", "Preferences"):
        pref = profile_dir / rel
        if pref.exists():
            try:
                data = json.loads(pref.read_text(encoding="utf-8"))
                if "profile" not in data or not isinstance(data["profile"], dict):
                    data["profile"] = {}
                data["profile"]["exit_type"] = "Normal"
                data["profile"]["exited_cleanly"] = True
                if "session" not in data or not isinstance(data["session"], dict):
                    data["session"] = {}
                data["session"]["restore_on_startup"] = 5
                data["session"]["startup_urls"] = []
                pref.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            except Exception:
                pass


class FlowBrowserError(RuntimeError):
    """Error with an explicit code while working with Flow (tool 42)."""


class FlowRequestCancelled(FlowBrowserError):
    pass


class FlowRequestTimeout(FlowBrowserError):
    pass


class FlowRequestBudget:
    """One monotonic deadline shared by async callers and their blocking worker."""

    def __init__(self, timeout: float = 300.0):
        self.started = time.monotonic()
        self.deadline = self.started + max(0.0, float(timeout))
        self.cancel_event = threading.Event()
        self.phase = "queued"
        self.request_id = "%x" % id(self)

    def check(self, phase: Optional[str] = None) -> float:
        remaining = self.deadline - time.monotonic()
        active = phase or self.phase
        if remaining <= 0:
            raise FlowRequestTimeout("FLOW_DEADLINE phase=%s: hết thời gian xử lý Flow" % active)
        if self.cancel_event.is_set():
            raise FlowRequestCancelled("FLOW_CANCELLED phase=%s: yêu cầu Flow đã dừng" % active)
        if phase and phase != self.phase:
            self.phase = phase
            logger.info("Flow request=%s phase=%s elapsed=%.2fs remaining=%.2fs",
                        self.request_id, phase, time.monotonic() - self.started, remaining)
        return remaining

    def limit(self, seconds: float, phase: Optional[str] = None) -> float:
        return min(float(seconds), self.check(phase))

    def pause(self, seconds: float) -> None:
        self.cancel_event.wait(self.limit(seconds))
        self.check()


def find_chrome() -> Optional[Path]:
    for c in CHROME_CANDIDATES:
        if c.exists():
            return c
    return None


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _uuid_upper() -> str:
    import uuid as _uuid
    return str(_uuid.uuid4()).upper()


def build_image_payload(prompt: str, project_id: str, captcha_token: str, seed: int,
                        aspect_ratio: str = "1:1", model: str = MODEL_BELUGA,
                        count: int = 1) -> List[Any]:
    """Build the `ogiZ0b` f.req payload.

    Mirrors the live Flow UI request byte-for-byte in shape (captured
    2026-11-21 from the running UI, see `_fresh_payload_ogiZ0b.json`):

        inner  = [null, [scene, ...], 1, ctx, [client_uuid]]
        scene  = [null, null, null, seed, aspect_slot, model, null, ctx,
                  [[[prompt]]], null, null, null, uuid_a, uuid_b, 4]
        ctx    = [null, 22, null, null, null, project_id, null, null, null,
                  null, [recaptcha_token, 1]]

    `count` scenes are emitted because the Flow UI sends one scene per output
    image (the UI was set to "x2" during the capture -> two scenes).
    """
    slot = ASPECT_SLOT_BY_RATIO.get(aspect_ratio, 1)
    ctx: List[Any] = [None, CTX_ENTITY_TYPE, None, None, None, project_id,
                      None, None, None, None, None]
    if captcha_token:
        ctx[10] = [captcha_token, 1]

    scenes: List[Any] = []
    for i in range(max(1, int(count or 1))):
        scenes.append([
            None, None, None,
            int(seed) + i,
            slot,
            model,
            None,
            list(ctx),
            [[[str(prompt)]]],
            None, None, None,
            _uuid_upper(), _uuid_upper(),
            SCENE_TAIL_FLAG,
        ])
    return [None, scenes, 1, list(ctx), [_uuid_upper()]]



def parse_bx_response(text: str) -> List[Dict[str, Any]]:
    """Split the `wrb.fr` entries out of a batchexecute response (rt=c).

    Wire format (observed live):
        )]}'\\n
        \\n
        <byte-length>\\n
        [["wrb.fr","<rpcid>","<payload>",...],["di",...],["af.httprm",...]]

    The blank line after the anti-XSSI prefix is part of the real response, so
    it must be skipped instead of aborting the parse.
    """
    rest = (text or "").lstrip()
    if rest.startswith(")]}'"):
        rest = rest[3:]
    out: List[Dict[str, Any]] = []
    # Iterate over lines, tolerating blank lines anywhere.
    lines = rest.split("\n")
    i = 0
    while i < len(lines):
        line = lines[i]
        i += 1
        if not line.strip():
            continue
        if not line.strip().isdigit():
            # Length header expected here; skip anything unexpected.
            continue
        # Next non-empty line is the JSON chunk.
        while i < len(lines) and not lines[i].strip():
            i += 1
        if i >= len(lines):
            break
        chunk = lines[i]
        i += 1
        try:
            arr = json.loads(chunk)
        except Exception:
            continue
        if not isinstance(arr, list):
            continue
        entries = arr
        # Some responses wrap the entry list one level deeper.
        if (entries and isinstance(entries[0], list) and entries[0]
                and isinstance(entries[0][0], list)):
            entries = entries[0]
        for entry in entries:
            if isinstance(entry, list) and entry and entry[0] == "wrb.fr":
                out.append({
                    "rpcid": entry[1] if len(entry) > 1 else None,
                    "payload": entry[2] if len(entry) > 2 else None,
                    "code": entry[4] if len(entry) > 4 else None,
                    "kind": (entry[5] if len(entry) > 5 else None) or (entry[3] if len(entry) > 3 else None),
                })
    return out


def _deep_find(node: Any, pred, depth: int = 0):
    if depth > 16 or node is None:
        return None
    if pred(node):
        return node
    if isinstance(node, list):
        for child in node:
            found = _deep_find(child, pred, depth + 1)
            if found is not None:
                return found
    elif isinstance(node, dict):
        for child in node.values():
            found = _deep_find(child, pred, depth + 1)
            if found is not None:
                return found
    return None


def _is_image_url(v: Any) -> bool:
    return isinstance(v, str) and v.startswith("http") and (
        "flow-content.google" in v or "googleusercontent.com" in v
        or "fife.usercontent.google" in v)


def _all_lists(node: Any, acc: List[Any]) -> None:
    if isinstance(node, list):
        acc.append(node)
        for c in node:
            _all_lists(c, acc)
    elif isinstance(node, dict):
        for v in node.values():
            _all_lists(v, acc)


def parse_image_payload(payload: str) -> Optional[Dict[str, Any]]:
    """Extract mediaId + image URL from an `ogiZ0b` payload.

    The payload is a JSON array (protobuf encoded as JSON).  Flow has changed
    the nesting between versions (JS reference uses `inner[0][0]` and reads the
    URL from `item[6][0][13]`), so instead of hard-coding indices we locate
    the media record by searching for the CDN image URL.
    """
    try:
        inner = json.loads(payload)
    except Exception:
        return None
    if not isinstance(inner, (list, dict)):
        return None

    url = _deep_find(inner, _is_image_url, 0)
    if not url:
        return None

    # The media record is the smallest list that (a) has a string id at [0] and
    # an asset id at [2], and (b) contains the image URL somewhere inside.
    lists: List[Any] = []
    _all_lists(inner, lists)
    best = None
    for node in lists:
        if len(node) < 3 or not isinstance(node[0], str) or not isinstance(node[2], str):
            continue
        if not node[0] or node[0].startswith("http"):
            continue
        if _deep_find(node, lambda v: v == url, 0) is None:
            continue
        if best is None or len(node) < len(best):
            best = node
    item = best

    media_id = None
    asset_id = None
    if item:
        media_id = item[0]
        asset_id = item[2]

    dims = None
    if item:
        dims = _deep_find(
            item,
            lambda v: (isinstance(v, list) and len(v) == 2
                       and all(isinstance(x, (int, float)) and not isinstance(x, bool) for x in v)
                       and v[0] > 0 and v[1] > 0),
            0,
        )
    if dims is None:
        dims = _deep_find(
            inner,
            lambda v: (isinstance(v, list) and len(v) == 2
                       and all(isinstance(x, (int, float)) and not isinstance(x, bool) for x in v)
                       and v[0] > 0 and v[1] > 0),
            0,
        )
    return {
        "media_id": media_id,
        "asset_id": asset_id,
        "url": url,
        "width": dims[0] if dims else None,
        "height": dims[1] if dims else None,
    }

# -- CDP client ----------------------------------------------------------------

class _CDP:
    """Minimal CDP client (WebSocket) - enough for Flow: eval JS + set cookies.

    A background reader thread owns the socket: command replies are matched by id
    and protocol events are buffered, so an event is never lost while we are
    waiting for a command reply (the old inline-recv loop silently dropped them).
    """

    def __init__(self, ws_url: str, request_budget: Optional[FlowRequestBudget] = None):
        import threading
        from websockets.sync.client import connect

        self.request_budget = request_budget
        self._ws = connect(ws_url, max_size=None,
                           open_timeout=request_budget.limit(30, "cdp_connect") if request_budget else 30)
        self._id = 0
        self._lock = threading.Lock()
        self._replies: Dict[int, Dict[str, Any]] = {}
        self._events: List[Dict[str, Any]] = []
        self._event_cv = threading.Condition(self._lock)
        self._closed = False
        self._reader = threading.Thread(target=self._read_loop, daemon=True)
        self._reader.start()

    def _read_loop(self) -> None:
        while True:
            try:
                raw = self._ws.recv(timeout=1.0)
            except TimeoutError:
                with self._event_cv:
                    if self._closed:
                        return
                continue
            except Exception:
                with self._event_cv:
                    self._closed = True
                    self._event_cv.notify_all()
                return
            try:
                msg = json.loads(raw)
            except Exception:
                continue
            with self._event_cv:
                if "id" in msg:
                    self._replies[int(msg["id"])] = msg
                    self._event_cv.notify_all()
                else:
                    self._events.append(msg)
                    self._event_cv.notify_all()

    def send(self, method: str, params: Optional[Dict[str, Any]] = None, timeout: float = 60.0) -> Dict[str, Any]:
        if self.request_budget:
            timeout = self.request_budget.limit(timeout)
        with self._lock:
            if self._closed:
                raise FlowBrowserError("FLOW_CDP_CLOSED: kết nối Flow đã đóng")
            self._id += 1
            mid = self._id
        try:
            self._ws.send(json.dumps({"id": mid, "method": method, "params": params or {}}))
        except Exception as e:
            raise FlowBrowserError("%s: send failed (%s)" % (method, e))
        deadline = time.monotonic() + timeout
        with self._event_cv:
            while mid not in self._replies:
                if self.request_budget:
                    self.request_budget.check()
                if self._closed:
                    raise FlowBrowserError("FLOW_CDP_CLOSED: kết nối Flow đã đóng")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise FlowBrowserError("%s: timeout" % method)
                self._event_cv.wait(min(remaining, .2))
            msg = self._replies.pop(mid)
        if "error" in msg:
            raise FlowBrowserError("%s: %s" % (method, msg["error"]))
        return msg.get("result", {}) or {}

    def drain_events(self) -> List[Dict[str, Any]]:
        """Return and clear the buffered protocol events."""
        with self._lock:
            out = self._events
            self._events = []
        return out

    def wait_for_event(self, method: str, timeout: float = 30.0,
                       predicate=None) -> Optional[Dict[str, Any]]:
        """Wait until an event with `method` arrives (optionally matching `predicate`)."""
        deadline = time.time() + timeout
        with self._event_cv:
            while True:
                for ev in self._events:
                    if ev.get("method") == method and (predicate is None or predicate(ev)):
                        self._events.remove(ev)
                        return ev
                remaining = deadline - time.time()
                if remaining <= 0:
                    return None
                self._event_cv.wait(min(remaining, 0.5))

    def eval(self, expression: str, await_promise: bool = True, timeout: float = 120.0) -> Any:
        res = self.send("Runtime.evaluate", {
            "expression": expression,
            "awaitPromise": await_promise,
            "returnByValue": True,
        }, timeout=timeout)
        if res.get("exceptionDetails"):
            raise FlowBrowserError("JS error: " + json.dumps(res["exceptionDetails"], ensure_ascii=False)[:300])
        return (res.get("result") or {}).get("value")

    def close(self) -> None:
        with self._event_cv:
            self._closed = True
            self._event_cv.notify_all()
        try:
            self._ws.close()
        except Exception:
            pass


class FlowBrowser:
    """One Chrome session for a Flow account (own persistent profile)."""

    def __init__(self, profile_dir: Path, cookies: Optional[List[Dict[str, Any]]] = None,
                 chrome_path: Optional[Path] = None, timeout: float = 90.0,
                 request_budget: Optional[FlowRequestBudget] = None):
        self.profile_dir = Path(profile_dir)
        self.cookies = cookies or []
        self.chrome_path = chrome_path or find_chrome()
        self.timeout = timeout
        self.request_budget = request_budget
        self._proc: Optional[subprocess.Popen] = None
        self._cdp: Optional[_CDP] = None
        self.port = 0

    def set_request_budget(self, request_budget: FlowRequestBudget) -> None:
        self.request_budget = request_budget
        if self._cdp:
            self._cdp.request_budget = request_budget

    def _check_request(self, phase: Optional[str] = None) -> None:
        if self.request_budget:
            self.request_budget.check(phase)

    def _request_timeout(self, seconds: float) -> float:
        return self.request_budget.limit(seconds) if self.request_budget else seconds

    def _pause(self, seconds: float) -> None:
        if self.request_budget:
            self.request_budget.pause(seconds)
        else:
            time.sleep(seconds)

    def start(self) -> None:
        self._check_request("browser_start")
        if not self.chrome_path or not self.chrome_path.exists():
            raise FlowBrowserError("Khong tim thay Chrome de chay Flow (can Chrome hoac Chrome for Testing).")
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        self._check_request()
        # Clear locks and session files to avoid tab stacking and ensure clean background launch
        clean_profile_locks(self.profile_dir)
        self._check_request()
        wipe_sessions(self.profile_dir)
        self._check_request()
        mark_clean_exit(self.profile_dir)
        self._check_request()
        # A leftover Chrome on the same profile would swallow our launch and
        # never open the debugging port -> clear it first.
        self._kill_orphans()
        self._check_request()
        self.port = _free_port()
        args = [
            str(self.chrome_path),
            "--remote-debugging-port=%d" % self.port,
            "--user-data-dir=%s" % self.profile_dir,
            *STEALTH_FLAGS,
            "--window-size=200,200",
            "--window-position=9999,9999",
            "about:blank",
        ]
        self._check_request()
        self._proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        target = self._wait_target()
        self._cdp = _CDP(target["webSocketDebuggerUrl"], request_budget=self.request_budget)
        self._cdp.send("Network.enable", {})
        self._cdp.send("Page.enable", {})
        self._cdp.send("Runtime.enable", {})
        # Minimize window immediately so it stays quietly in the background without stealing user focus
        try:
            w = self._cdp.send("Browser.getWindowForTarget", {}, timeout=5)
            if w and w.get("windowId"):
                self._cdp.send("Browser.setWindowBounds", {"windowId": w["windowId"], "bounds": {"windowState": "minimized"}}, timeout=5)
        except (FlowRequestCancelled, FlowRequestTimeout):
            raise
        except Exception:
            pass
        if self.cookies:
            self.inject_cookies(self.cookies)

    def _wait_target(self) -> Dict[str, Any]:
        self._check_request("cdp_start")
        deadline = time.monotonic() + self._request_timeout(30)
        last: Optional[Exception] = None
        while time.monotonic() < deadline:
            self._check_request()
            try:
                raw = urllib.request.urlopen("http://127.0.0.1:%d/json/list" % self.port,
                                             timeout=self._request_timeout(min(3, max(.01, deadline-time.monotonic())))).read()
                for t in json.loads(raw):
                    if t.get("type") == "page" and t.get("webSocketDebuggerUrl"):
                        return t
            except (FlowRequestCancelled, FlowRequestTimeout):
                raise
            except Exception as e:
                last = e
            self._pause(.4)
        raise FlowBrowserError("Khong ket noi duoc Chrome (CDP): %s" % last)

    def _profile_lock_owners(self) -> List[int]:
        """PIDs of Chrome processes currently using THIS profile directory.

        Chrome allows only one process per `--user-data-dir`.  If an orphan is
        still alive, a new launch silently hands the command line to it and
        exits, so our remote-debugging port never opens (CDP connect fails with
        WinError 10061).  We find those orphans by their command line.
        """
        pids: List[int] = []
        marker = str(self.profile_dir).lower()

        # 1. Try psutil (fast, reliable, cross-platform)
        try:
            import psutil
            for p in psutil.process_iter(['pid', 'name', 'cmdline']):
                try:
                    p_name = p.info.get('name') or ''
                    if 'chrome' in p_name.lower():
                        cmdline_parts = p.info.get('cmdline') or []
                        cmdline = " ".join(cmdline_parts).lower()
                        if marker in cmdline and p.info['pid'] not in pids:
                            pids.append(p.info['pid'])
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    pass
            if pids:
                return pids
        except Exception:
            pass

        # 2. Fallback to PowerShell (Win32_Process works on modern Windows 11 where wmic is removed)
        try:
            cmd = [
                "powershell", "-NoProfile", "-NonInteractive", "-Command",
                "Get-CimInstance Win32_Process -Filter \"name='chrome.exe'\" | Select-Object ProcessId, CommandLine | ConvertTo-Csv -NoTypeInformation"
            ]
            out = subprocess.run(
                cmd,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                timeout=15, check=False,
            ).stdout.decode("utf-8", "ignore")
            for line in out.splitlines():
                if marker in line.lower():
                    parts = line.split(",")
                    for part in parts:
                        part = part.strip().strip('"')
                        if part.isdigit():
                            pid_int = int(part)
                            if pid_int not in pids:
                                pids.append(pid_int)
                            break
            if pids:
                return pids
        except Exception:
            pass

        # 3. Final legacy fallback (wmic for older systems if available)
        try:
            out = subprocess.run(
                ["wmic", "process", "where", "name='chrome.exe'", "get",
                 "ProcessId,CommandLine", "/format:csv"],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                timeout=10, check=False,
            ).stdout.decode("utf-8", "ignore")
            for line in out.splitlines():
                line = line.strip()
                if not line or "chrome.exe" not in line.lower() or marker not in line.lower():
                    continue
                parts = line.split(",")
                for part in reversed(parts):
                    part = part.strip().strip('"')
                    if part.isdigit():
                        pid_int = int(part)
                        if pid_int not in pids:
                            pids.append(pid_int)
                        break
        except Exception:
            pass

        return pids

    def _kill_orphans(self) -> None:
        for pid in self._profile_lock_owners():
            try:
                subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
            except Exception:
                pass
        # Give Chrome a moment to release the profile lock.
        time.sleep(0.8)

    def stop(self) -> None:
        if self._cdp:
            self._cdp.close()
            self._cdp = None
        if self._proc:
            pid = self._proc.pid
            # taskkill /T by PID: kills only this session process tree
            # (NEVER taskkill by image name - that would kill the user's Chrome too).
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
            try:
                self._proc.wait(timeout=8)
            except Exception:
                try:
                    self._proc.kill()
                except Exception:
                    pass
            self._proc = None
        # Chrome may have re-parented its children (the launcher PID we spawned
        # is not the real browser PID), so also clear every process that still
        # holds our profile directory.
        self._kill_orphans()
        mark_clean_exit(self.profile_dir)
        wipe_sessions(self.profile_dir)

    def __enter__(self) -> "FlowBrowser":
        self.start()
        return self

    def __exit__(self, *exc) -> None:
        self.stop()

    # -- cookies --
    def inject_cookies(self, cookies: List[Dict[str, Any]]) -> int:
        """Load Google cookies into the Chrome session (empty profile + imported cookies)."""
        self._check_request("session_setup")
        if not self._cdp:
            return 0
        n = 0
        for c in cookies:
            self._check_request()
            name = c.get("name")
            value = c.get("value")
            if not name or value is None:
                continue
            host = (c.get("domain") or ".google.com").lstrip(".")
            domain = host if host.startswith(".") else "." + host
            try:
                self._cdp.send("Network.setCookie", {
                    "name": name, "value": str(value), "domain": domain,
                    "path": c.get("path") or "/", "secure": True,
                    "httpOnly": bool(c.get("httpOnly")),
                    "sameSite": "None",
                }, timeout=self._request_timeout(15))
                n += 1
            except (FlowRequestCancelled, FlowRequestTimeout):
                raise
            except Exception as e:
                logger.debug("Flow session setup failed: %s", type(e).__name__)
        return n

    def _focus_page(self) -> None:
        """Keep page active for background execution WITHOUT stealing tab/window control from user.

        Emulation.setFocusEmulationEnabled and Page.setWebLifecycleState
        enable web APIs and reCAPTCHA execution seamlessly in the background.
        """
        if not self._cdp:
            return
        self._check_request()
        for method, params in (
            ("Emulation.setFocusEmulationEnabled", {"enabled": True}),
            ("Page.setWebLifecycleState", {"state": "active"}),
        ):
            try:
                self._cdp.send(method, params, timeout=self._request_timeout(10))
            except (FlowRequestCancelled, FlowRequestTimeout):
                raise
            except Exception as e:
                logger.debug("%s failed: %s", method, e)
        try:
            state = self._cdp.eval(
                "JSON.stringify({v:document.visibilityState,f:document.hasFocus()})",
                timeout=self._request_timeout(5))
            logger.debug("page focus state: %s", state)
        except (FlowRequestCancelled, FlowRequestTimeout):
            raise
        except Exception:
            pass

    # -- navigation --
    def open_project(self, project_id: str) -> None:
        self._check_request("project_ready")
        if not self._cdp:
            raise FlowBrowserError("CDP chua san sang")
        target = "%s/project/%s" % (FLOW_ORIGIN, project_id)
        deadline = time.monotonic() + self._request_timeout(self.timeout)

        def poll_timeout(seconds: float) -> float:
            self._check_request()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise FlowRequestTimeout("FLOW_PROJECT_TIMEOUT: trang dự án Flow chưa sẵn sàng")
            return self._request_timeout(min(seconds, remaining))

        def check_login_redirect(href: str) -> None:
            location = urlsplit(str(href))
            host, path = (location.hostname or "").lower(), location.path.lower()
            if host == "accounts.google.com" or (
                host.endswith(".google.com") and ("/signin" in path or "/servicelogin" in path)
            ):
                raise FlowBrowserError("FLOW_AUTH_REQUIRED: phiên Flow cần đăng nhập lại trong Cài đặt AI trước khi tạo ảnh")

        reloaded = False
        while time.monotonic() < deadline:
            self._check_request()
            try:
                href = self._cdp.eval("location.href", timeout=poll_timeout(5)) or ""
            except (FlowRequestCancelled, FlowRequestTimeout):
                raise
            except Exception:
                href = ""
            check_login_redirect(href)
            if "/project/" + project_id not in href:
                try:
                    self._cdp.send("Page.navigate", {"url": target}, timeout=poll_timeout(15))
                except (FlowRequestCancelled, FlowRequestTimeout):
                    raise
                except Exception:
                    try:
                        self._cdp.eval("window.location.href = %s; 'nav'" % json.dumps(target),
                                       await_promise=False, timeout=poll_timeout(5))
                    except (FlowRequestCancelled, FlowRequestTimeout):
                        raise
                    except Exception:
                        pass
            elif not reloaded:
                # Trang da khoi phuc tu cache (bfcache) -> WIZ_global_data (at / f.sid) cu,
                # server Flow tu choi. Ep tai lai MOT lan de lay token moi.
                reloaded = True
                try:
                    self._cdp.send("Page.reload", {"ignoreCache": True}, timeout=poll_timeout(15))
                except (FlowRequestCancelled, FlowRequestTimeout):
                    raise
                except Exception:
                    try:
                        self._cdp.eval("location.reload()", await_promise=False, timeout=poll_timeout(5))
                    except (FlowRequestCancelled, FlowRequestTimeout):
                        raise
                    except Exception:
                        pass
            self._pause(min(2, max(.01, deadline-time.monotonic())))
            try:
                href = self._cdp.eval("location.href", timeout=poll_timeout(5)) or ""
                check_login_redirect(href)
                ready = self._cdp.eval("!!(window.WIZ_global_data && window.WIZ_global_data.SNlM0e)",
                                       timeout=poll_timeout(5))
            except (FlowRequestCancelled, FlowRequestTimeout):
                raise
            except FlowBrowserError as error:
                if str(error).startswith("FLOW_AUTH_REQUIRED"):
                    raise
                continue
            except Exception:
                continue
            if "/project/" + project_id in href and ready:
                # Bat buoc: tab phai visible+focus truoc khi tao anh (offscreen tab
                # bi Chrome bo qua Input.* va khong gui request).
                self._focus_page()
                logger.info("Flow project page ready host=flow.google.com")
                return
        raise FlowRequestTimeout("FLOW_PROJECT_TIMEOUT: trang dự án Flow chưa sẵn sàng; hãy kiểm tra phiên đăng nhập trong Cài đặt AI")

    # -- reCAPTCHA --
    def mint_captcha(self, action: str = "IMAGE_GENERATION") -> str:
        self._check_request("captcha")
        js = """
(async (args) => {
  const s = Date.now();
  while (!(window.grecaptcha && window.grecaptcha.enterprise && window.grecaptcha.enterprise.execute)) {
    if (Date.now() - s > 20000) return '';
    await new Promise(r => setTimeout(r, 200));
  }
  await new Promise(res => { try { window.grecaptcha.enterprise.ready(res); } catch (e) { res(); } });
  try {
    return await Promise.race([
      window.grecaptcha.enterprise.execute(args.siteKey, { action: args.action }),
      new Promise((_, rej) => setTimeout(() => rej(new Error('CAPTCHA_TIMEOUT')), 25000)),
    ]);
  } catch (e) { return ''; }
})(%s)
""" % json.dumps({"siteKey": SITE_KEY, "action": action})
        token = self._cdp.eval(js, timeout=self._request_timeout(60))
        self._check_request()
        token = str(token or "")
        if len(token) < 100:
            raise FlowBrowserError(
                "Khong mint duoc token reCAPTCHA trong trang Flow (Google chan bot hoac phien chua san sang).")
        return token
    # -- batchexecute --
    def batchexecute(self, rpcid: str, freq: str, source_path: str, timeout: float = 180.0) -> Dict[str, Any]:
        self._check_request("generation_rpc" if rpcid == RPC_IMAGE else "flow_rpc")
        timeout = self._request_timeout(timeout)
        js = """
(async (args) => {
  const W = window.WIZ_global_data || {};
  const at = W.SNlM0e || null;
  const sid = W.FdrFJe || null;
  let bl = W.cfb2h || null;
  if (!bl) {
    const m = document.documentElement.outerHTML.match(/boq_labs-ai-sandbox-frontend_([0-9.]+)_p0/);
    bl = m ? 'boq_labs-ai-sandbox-frontend_' + m[1] + '_p0' : null;
  }
  if (!bl) return JSON.stringify({ error: 'BX_NO_BL' });
  if (!at) return JSON.stringify({ error: 'BX_NO_AT' });
  window.__novaBxReqid = ((window.__novaBxReqid || 0) + 100001) %% 1000000;
  const url = '%s?rpcids=' + encodeURIComponent(args.rpcid) +
    '&source-path=' + encodeURIComponent(args.sourcePath) +
    '&bl=' + encodeURIComponent(bl) + '&f.sid=' + encodeURIComponent(sid || '') +
    '&hl=en&_reqid=' + window.__novaBxReqid + '&rt=c';
  const body = 'f.req=' + encodeURIComponent(args.freq) + '&at=' + encodeURIComponent(at);
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), args.timeoutMs);
  try {
    const r = await fetch(url, { method: 'POST', headers: { 'content-type': 'application/x-www-form-urlencoded;charset=utf-8', 'x-same-domain': '1' }, body, credentials: 'include', signal: controller.signal });
    const text = await r.text();
    return JSON.stringify({ ok: r.ok, status: r.status, text: text.slice(0, 2000000) });
  } catch (e) { return JSON.stringify({ error: 'BX_FETCH: ' + ((e && e.message) || e) }); }
  finally { clearTimeout(timer); }
})(%s)
""" % (BATCHEXECUTE_PATH, json.dumps({"rpcid": rpcid, "freq": freq, "sourcePath": source_path,
                                       "timeoutMs": max(1, int(timeout * 1000))}))
        raw = self._cdp.eval(js, timeout=timeout)
        self._check_request()
        try:
            data = json.loads(raw)
        except Exception:
            raise FlowBrowserError("Phan hoi batchexecute khong doc duoc")
        if data.get("error"):
            raise FlowBrowserError("Flow: %s" % data["error"])
        if not data.get("ok"):
            raise FlowBrowserError("Flow tra HTTP %s" % data.get("status"))
        return data

    # -- business --
    def credits(self, project_id: str) -> Optional[int]:
        try:
            freq = json.dumps([[[RPC_CREDITS, "[]", None, "generic"]]])
            res = self.batchexecute(RPC_CREDITS, freq, "/project/%s" % project_id)
            entries = parse_bx_response(res.get("text", ""))
            own = next((e for e in entries if e.get("rpcid") == RPC_CREDITS), None)
            if not own:
                return None
            inner = json.loads(own["payload"])
            return inner[0] if isinstance(inner, list) and inner else None
        except Exception as e:
            logger.debug("credits failed: %s", e)
            return None

    def generate_image(self, prompt: str, project_id: str, seed: Optional[int] = None,
                      aspect_ratio: str = "1:1", model: str = MODEL_BELUGA,
                      count: int = 1) -> Dict[str, Any]:
        self._check_request("generation")
        if not self._cdp:
            raise FlowBrowserError("CDP chua san sang")
        captcha = self.mint_captcha()
        self._check_request("generation_rpc")
        seed = seed if seed is not None else random.randint(1, 2000000000)
        payload = build_image_payload(prompt, project_id, captcha, seed,
                                      aspect_ratio=aspect_ratio, model=model,
                                      count=count)
        freq = json.dumps([[[RPC_IMAGE, json.dumps(payload), None, "generic"]]])
        res = self.batchexecute(RPC_IMAGE, freq, "/project/%s" % project_id)
        entries = parse_bx_response(res.get("text", ""))
        own = next((e for e in entries if e.get("rpcid") == RPC_IMAGE), None)
        if not own:
            head = (res.get("text") or "")[:300]
            raise FlowBrowserError("Flow khong tra ve ket qua anh. Phan hoi: %s" % head)
        parsed = parse_image_payload(own.get("payload") or "")
        if not parsed or not parsed.get("url"):
            raise FlowBrowserError("Flow tu choi yeu cau tao anh: %s" % str(own.get("payload"))[:200])
        parsed["raw"] = own.get("payload")
        return parsed

    def download(self, url: str) -> bytes:
        self._check_request("download")
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=self._request_timeout(90)) as resp:
            chunks = []
            while True:
                self._check_request()
                chunk = resp.read(64 * 1024)
                if not chunk:
                    break
                chunks.append(chunk)
            data = b"".join(chunks)
        self._check_request()
        if len(data) < 1000:
            raise FlowBrowserError("Anh tai ve qua nho - co the link da het han.")
        return data
