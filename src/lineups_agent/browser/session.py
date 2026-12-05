"""Guarded browser session over one account's dedicated Chrome profile.

Every request any page of the context makes goes through ``guard.decide``;
anything denied is aborted before it leaves the machine and reported to
``on_block(method, url, reason, alarming)``; ``alarming`` (``guard.is_alarming``)
marks the agent itself trying something forbidden, while routine blocks
(foreign scripts, ads, Yahoo telemetry) are only logged at debug level. Anything allowed is
reported, once handed on, to ``on_request(method, url)``: an observer, for a request log; it
can't change or stop a request. Traffic the route hook cannot see is shut off: every
connection is HTTP/1.1, as Chrome acts on a 103 Early Hints response only over HTTP/2
or HTTP/3, fetching its preloads and opening its preconnects from the browser process,
unseen by every guard (``HTTP1_ONLY_ARGS``); service workers are blocked at launch;
Worker, SharedWorker, WebSocketStream, WebTransport, WebRTC's RTCPeerConnection (and
webkitRTCPeerConnection, RTCDataChannel, RTCRtpSender) and every worklet entry point
(``Worklet.prototype.addModule``, ``audioWorklet``, the ``CSS`` worklets) are removed
from every frame by an init script (a SharedWorker's requests skip context routes; a
dedicated worker's WebSockets reach neither the route hook nor the hop guard, and
Playwright lets a worker run before the hop guard can hold it; the route hook's
WebSocket replacement doesn't cover WebSocketStream or WebTransport; WebRTC goes out
over UDP; Chrome won't let the hop guard hold a worklet, which would run anyway and be
reported as an alarming block), a frame's
WebSockets are closed, popups are closed, and Chrome is told not to restore old tabs
at startup (they would load before the route hook exists) and not to preload pages
(speculation-rules prefetch and prerender, ``<link rel=preconnect>`` and
dns-prefetch go from the browser process or a target of their own, unseen by any
guard). Chrome's own services that would send Google what the profile's pages hold
are turned off in the profile too (``GOOGLE_SERVICES_OFF``): Safe Browsing, which
fetches a key from www.gstatic.com at launch and then looks up the pages visited, and
Autofill and the password manager, which send each form's signature to Google as its
page loads. Nor does a session start from a variations seed (Google's field trials,
which can turn on what is off by default) stored in the profile: it deletes any before
Chrome starts (``forget_variations_seed``). The session does not start unless Chrome
reports the preloading setting off, asked before the session navigates anywhere (with
it on, Chrome would look up and preconnect to the first page's host, unseen), and
unless every API the init script removes, and Shared Storage's and Protected
Audience's entry points, is gone from its first page
(``_require_unguarded_apis_gone``): a Chrome update that brings one back is no
session. That page is answered by a route of its own, before the hop guard starts,
on an https origin that never resolves (an ``about:blank`` page is no secure context,
so most of those APIs are hidden from it whether removed or not); every other request
the route refuses, and with preloading off Chrome neither looks up nor connects to
its host. Each session also reports the Chrome version it started
(``on_chrome``), which ``tested_chrome`` compares with the one the browser tests last
passed on.

The Playwright page and context stay private. Nothing may use their
APIRequestContext (``page.request`` / ``context.request``: it sends requests with
the logged-in cookies and bypasses every route), add its own routes (they would
run before the guard), or navigate directly (that skips pacing, the page budget
and the redirect checks). All traffic goes through ``fetch``, ``fetch_add_page``,
``submit_lineup`` and ``submit_add_drop``.

Logging in happens outside Playwright, in a plain Chrome on the same profile
(``lineups login <profile>``); this session only reuses the saved cookies.

The ``bbm`` profile (#75) is the same session on Basketball Monster: every hook above
judges its requests by ``bbm_guard.decide`` instead (Basketball Monster's hosts only, never
Yahoo's; reads, and the projection pages' postbacks), its adds mode is always ``off``, its
pages count against a daily cap of their own (``daily_pages``), and ``postback`` is its one
way to post, setting only the fields ``post_settable_fields`` names. The Yahoo profiles'
guard never allows a Basketball Monster request, and the ``bbm`` profile's never a Yahoo one.

Redirect hops skip the route hook (Playwright lets them through unrouted), and so
does any request Playwright can't tie to a frame: one with no ``networkId`` (a
keepalive fetch or a beacon sent as its page goes away), or one from a frame
already gone. So a second guard holds them: a CDP ``Fetch`` session on the page
pauses every request and judges it, as Chrome built it, before Chrome sends it
(``_on_paused``). A first request must pass the same guard as the route hook,
which judges it again and logs it whenever Playwright routes it. A hop is a pause
with ``redirectedRequestId``, or one whose ``networkId`` paused before: a CORS-mode
request (fetch, XHR, fonts, module scripts) that a redirect takes to another
origin is restarted without ``redirectedRequestId``. A hop that would send a body
again (a 307 / 308 after the lineup or add/drop POST), or any request with no ``networkId``
but a read, is always denied; a read must pass the guard. Every navigation's
chain is still walked once it
finishes, as a second line of defence. A page ``request`` listener sees every hop
too (it can only observe), so a redirect to a login page raises NeedsLogin even
when that hop itself fails.

A cross-process frame (an s.yimg.com frame, and any frame nested in one) is a CDP
target of its own, whose requests never pause in the page's session. Chrome
attaches the hop guard to each such target (and to any worker or worklet, though no
frame can start one) and holds it before it runs until the guard pauses its requests too
(``_on_attached``, ``_on_held``). A target can still go before its session
answers (a frame the page removes, its keepalive fetches and beacons), and a frame
can leave its target (an s.yimg.com frame sent to a fantasy page moves back into
the page's process, where only a browser-wide session pauses its requests). So a browser-wide
``Fetch`` session pauses every request of every target too and judges each with
the full guard, without memory (``_on_browser_paused``). Its deny is final; a
target's own deny is lost if the target goes before Chrome takes it (a frame
removed while it sends), which is why the browser-wide session judges every
request itself.

Its limits:

- Holding a worker or a worklet doesn't stop it: it runs whether or not the hop
  guard releases it, and a worklet's target can't be held at all. That no frame can
  start either, or open a WebSocketStream, WebTransport or WebRTC connection, rests
  on the init script running in every frame before its scripts, as Playwright runs
  every init script. The session checks its top frame at startup only; the tests
  show Worker gone from the page, an s.yimg.com frame, a fresh blank frame and a
  popup; the two stream APIs from the page and an s.yimg.com frame; and the worklet
  entry points and WebRTC from the page, an s.yimg.com frame and a fresh blank frame,
  on the Chrome ``tested_chrome`` names.
- Preconnect and dns-prefetch from the page (markup, script or its ``Link``
  header) rest on the same profile setting as preloading, which the session checks
  at startup. The tests show none of them reaching anything; Chrome could tie them
  to another setting in a later version.
- That a 103 Early Hints response starts nothing rests on Chrome's switches that turn
  HTTP/2 and QUIC off, and on Chrome ignoring a 103 over HTTP/1.1, which the session
  pins by turning ``EnableEarlyHintsOnHttp11`` off (``DISABLED_FEATURES``) over any
  variations seed. The tests show a 103 over HTTP/1.1 starting no request or
  connection, with or without a seed that turns that feature on, and no QUIC even
  where Chrome is told to use it, on the Chrome ``tested_chrome`` names. Only Yahoo's
  server can send a 103, for a top-frame navigation; no page script can.
- Chrome's own traffic: on the Chrome ``tested_chrome`` names, a session's net log
  shows no lookup or connection but its pages', from launch through a page read and
  three idle minutes (the browser tests show a launch and a read). That rests on the
  profile settings above and on Playwright's launch flags
  (``--disable-background-networking``, ``--disable-component-update``, the features
  it disables), which an update of either may change. The session does not check the
  settings at startup: Chrome reports none of them, and what they stop carries no
  cookie and can't reach Yahoo. With Safe Browsing off, a session's Chrome shows no
  malware or phishing warning, on pages that are only Yahoo's, through the guard.
- ``lineups login``'s plain Chrome runs no guard and, of Playwright's flags, only
  ``--disable-component-update``. It keeps Safe Browsing on, as the owner types the
  Yahoo password there (Autofill and password saving stay off), and its background
  networking on, so Safe Browsing's lists stay current. Measured on the tested Chrome,
  it asks Google, unseen: at launch the network time (clients2.google.com),
  ListAccounts (accounts.google.com), a variations seed
  (clientservices.googleapis.com), extension updates (clients2.google.com), folae
  (www.google.com) and Safe Browsing's key (www.gstatic.com); after ten seconds the
  optimization guide's models (optimizationguide-pa.googleapis.com); after about two
  minutes Safe Browsing's lists; and the login pages' own Safe Browsing lookups. None
  of it reaches a session: the seed it stores is deleted before every session's Chrome
  starts (``forget_variations_seed``), the session turns Safe Browsing off again, and
  Playwright's flags stop the rest there.
- A popup is a page of its own, not a target under this one: before it is closed,
  only the browser-wide session holds its hops.
- The browser-wide session has no hop memory: a CORS restart is judged there as a
  first request (the page's session still judges it as a hop), and it grants the
  armed add page and the armed add/drop POST (in ``live`` only) for as long as
  their load runs, as the top frame's own request only; the page's session and the
  route hook still let each out once.
- An allowed read from a frame already gone is sent but never logged: the route
  hook never sees it, and the hop guard leaves logging first requests to it; nor
  is one the browser-wide session lets out. Every block is still logged, and one
  that both a target's session and the browser-wide one deny may be logged twice.
- A cross-process frame Chrome won't let the hop guard hold (pause its requests,
  attach its children) never runs: it stays held, and is reported as a block. So
  does one whose attach the guard can't read, or that it can't resume once held,
  but silently (logged at debug level only).
- A restart is recognised only by a ``networkId`` among the last HOP_MEMORY
  paused, which a restart, coming right after its own request, always is in
  practice.
"""

from __future__ import annotations

import base64
import fcntl
import json
import logging
import os
import random
import re
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from itertools import pairwise
from pathlib import Path
from typing import Any, Protocol, Self
from urllib.parse import unquote, urlsplit

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import sync_playwright
from selectolax.lexbor import LexborHTMLParser

from lineups_agent import paths
from lineups_agent.browser import bbm_guard
from lineups_agent.browser.bbm_guard import BbmRules
from lineups_agent.browser.guard import (
    ADD_DROP_POST_PATH,
    PLAYER_ID,
    READ_METHODS,
    AddDrop,
    GuardRules,
    RequestInfo,
    Verdict,
    decide,
    il_swap_problem,
    is_alarming,
    normalize_host,
)
from lineups_agent.config import AddsMode, Limits
from lineups_agent.models import AddForm
from lineups_agent.paths import BBM, Profile
from lineups_agent.yahoo import urls
from lineups_agent.yahoo.parsers import ParseError, parse_add_form, roster_ids

log = logging.getLogger(__name__)

LOCK_FILE = ".lineups.lock"
CHROME_BIN = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
CHROME_ENV = "LINEUPS_AGENT_CHROME"
RETRY_DELAY_S = 30.0
RETRY_STATUSES = frozenset({403, 429})
# A redirect hop after a load that the guard never saw, found only afterwards.
UNSAFE_REDIRECT = "unsafe redirect"
# A load the guard stopped: one of its requests (the first, or a redirect hop) was denied.
BLOCKED_BY_GUARD = "navigation blocked by guard"
UNREAD = "?"  # a guard hook's method or URL before it could read the request
# Chrome's own error page, committed after a load the guard failed, and how long to
# wait for it before the next load.
CHROME_ERROR_PAGE = "chrome-error://"
SETTLE_TIMEOUT_MS = 5000
CAPTCHA_MARKERS = ("captcha", "verify you are human")
LOGIN_REASON = "redirected to login"
CAPTCHA_REASON = "captcha"
# What a Basketball Monster page says where its numbers would be, logged out.
BBM_LOGGED_OUT_MARKER = "available with a membership"
BBM_LOGGED_OUT_REASON = "logged out of Basketball Monster"
IL_SLOTS = frozenset({"IL", "IL+"})
LINEUP_FORM = "form#roster-edit-form"
# Playwright passes this by default; it makes Chrome encrypt cookies with a fake
# key, so cookies the plain-Chrome login saved (real macOS keychain) would not decrypt.
MOCK_KEYCHAIN_ARG = "--use-mock-keychain"
# Test seam only (``ignore_https_errors``): a local TLS server stands in for Yahoo.
IGNORE_CERTIFICATE_ERRORS_ARG = "--ignore-certificate-errors"
# Every connection over HTTP/1.1: no HTTP/2, no HTTP/3 (QUIC). Chrome acts on a 103 Early
# Hints response to a top-frame navigation over either, fetching its preloads and opening
# its preconnects from the browser process, unseen by the route hook and every Fetch
# session; over HTTP/1.1 it ignores one while EnableEarlyHintsOnHttp11 is off
# (DISABLED_FEATURES) (#49).
HTTP1_ONLY_ARGS = ("--disable-http2", "--disable-quic")
# Playwright's own --disable-features list (playwright 1.65.2, chromiumSwitches.ts), in its
# order: Chrome reads only the last --disable-features, so the session hands Playwright's
# argument back with its own features added (``disable_features_args``). A test checks it
# against what the installed Playwright passes.
PLAYWRIGHT_DISABLED_FEATURES = (
    "AvoidUnnecessaryBeforeUnloadCheckSync",
    "DestroyProfileOnBrowserClose",
    "HttpsUpgrades",
    "HttpsFirstBalancedModeAutoEnable",
    "LensOverlay",
    "MediaRouter",
    "PaintHolding",
    "ThirdPartyStoragePartitioning",
    "AvoidCorsURLLoaderRestartOnRedirect",
    "TcpPortRandomizationWin",
    "OptimizationHints",
    "NetworkTimeServiceQuerying",
    "AimEnabled",
    "PreconnectToSearch",
    "msForceBrowserSignIn",
    "msEdgeUpdateLaunchServicesPreferredVersion",
)
# Chrome features the session turns off, whatever a variations seed stored in the profile
# (the login window's plain Chrome may fetch one) says: EnableEarlyHintsOnHttp11 would
# make Chrome act on a 103 over HTTP/1.1 too (#49).
DISABLED_FEATURES = ("EnableEarlyHintsOnHttp11",)
# Chrome's "open the New Tab page" startup setting: never restore previous tabs.
RESTORE_NEW_TAB_PAGE = 5
# Chrome's "Preload pages" setting, off: no speculation-rules prefetch or prerender,
# and no <link rel=preconnect> (markup, script or the page's Link header) or
# dns-prefetch; a 103 Early Hints preconnect ignores it (HTTP1_ONLY_ARGS stop those).
# Those go from the browser process or a target of their own, unseen by the route hook
# and by the hop guard.
NO_PRELOADING = 2
# Chrome's own services that send Google what the profile's pages hold, from the
# browser process, unseen by every guard; each off in the profile, as Chrome's
# Preferences name it. Safe Browsing fetches its lookup key from www.gstatic.com at
# launch, then would send a hash prefix of each page visited. Autofill sends each form's
# signature to content-autofill.googleapis.com as a page with a form loads, while any
# of address, payment or password autofill is on.
GOOGLE_SERVICES_OFF = (
    ("safebrowsing.enabled", False),
    ("autofill.profile_enabled", False),
    ("autofill.credit_card_enabled", False),
    ("credentials_enable_service", False),
)
# What Chrome keeps of a variations seed (Google's server-side field trials, which can
# turn on a feature that is off by default) in the user-data dir, by their literal
# names: the seed, the safe seed and the variations it last ran with, as files, and the
# rest in Local State's keys under this prefix. ``lineups login``'s plain Chrome
# fetches one into the profile.
VARIATIONS_SEED_FILES = ("VariationsSeedV2", "VariationsSafeSeedV2", "Variations")
VARIATIONS_STATE_PREFIX = "variations_"
LOCAL_STATE = "Local State"
# Removed from every frame before any page script runs: what opens a connection
# no guard sees. A SharedWorker's requests never reach context.route; a dedicated
# worker's WebSockets reach neither Fetch nor route_web_socket, and Playwright lets
# a worker run before the hop guard can hold it; route_web_socket only replaces
# WebSocket, so a WebSocketStream (or WebTransport) goes out unseen. WebRTC's
# STUN / TURN and data channels go out over UDP, past every guard.
UNGUARDED_APIS = (
    "Worker",
    "SharedWorker",
    "WebSocketStream",
    "WebTransport",
    "RTCPeerConnection",
    "webkitRTCPeerConnection",
    "RTCDataChannel",
    "RTCRtpSender",
    "AudioWorklet",
)
# Removed too, as (holder, name): every way a frame starts a worklet. Chrome won't let
# the hop guard hold a worklet's target, which then runs anyway and would be reported
# as an alarming block. ``addModule`` is how every worklet this Chrome offers loads
# code; Shared Storage's and Protected Audience's worklets, which load theirs another
# way, are absent from it (ABSENT_APIS, ABSENT_PROPERTIES).
UNGUARDED_PROPERTIES = (
    ("Worklet.prototype", "addModule"),
    ("BaseAudioContext.prototype", "audioWorklet"),
    ("CSS", "paintWorklet"),
    ("CSS", "animationWorklet"),
    ("CSS", "layoutWorklet"),
)
# Each removal on its own: one that throws (its holder missing, say) never stops the
# rest.
NO_UNGUARDED_APIS_JS = (
    "(() => { const gone = {value: undefined, configurable: false, writable: false};"
    " const holders = ["
    + ", ".join(
        f"[globalThis.{holder.replace('.', '?.')}, {name!r}]"
        for holder, name in UNGUARDED_PROPERTIES
    )
    + f", ...{list(UNGUARDED_APIS)!r}.map((name) => [globalThis, name])];"
    " for (const [holder, name] of holders) {"
    " try { Object.defineProperty(holder, name, gone); } catch (e) {} } })();"
)
# Never removed, only checked: Shared Storage's and Protected Audience's entry points,
# whose worklets load code without ``addModule``. This Chrome has none of them, and the
# session does not start where one appears.
ABSENT_APIS = ("sharedStorage",)
ABSENT_PROPERTIES = (("navigator", "runAdAuction"), ("navigator", "joinAdInterestGroup"))
# The startup check's page: https, so a secure context, whose every API a Yahoo page
# gets; on a reserved name that never resolves, answered locally (``_answer_check``).
STARTUP_CHECK_URL = "https://lineups-agent.invalid/"
STARTUP_CHECK_HTML = "<!doctype html><title>startup check</title>"
# The startup check: the name of each API above that a page script still reaches, [] when
# none. A getter left on its prototype throws as it is read there: it is still reachable.
# A page that is no secure context hides most of them whether removed or not: it fails.
NO_SECURE_CONTEXT = "(the check page is no secure context)"
NO_ANSWER = "(the check page gave no list)"
PRESENT_APIS_JS = (
    "(() => { if (globalThis.isSecureContext !== true) return ["
    + json.dumps(NO_SECURE_CONTEXT)
    + "]; const present = [];"
    " for (const [label, path, name] of "
    + json.dumps(
        [[name, [], name] for name in (*UNGUARDED_APIS, *ABSENT_APIS)]
        + [
            [f"{holder}.{name}", holder.split("."), name]
            for holder, name in (*UNGUARDED_PROPERTIES, *ABSENT_PROPERTIES)
        ]
    )
    + ") { try { const holder = path.reduce((o, key) => o?.[key], globalThis);"
    " if (typeof holder?.[name] !== 'undefined') present.push(label); }"
    " catch (e) { present.push(label); } } return present; })()"
)
# Sets one <select> of the lineup form by name without dispatching any events, so
# no change handler can start a page load or rewrite the form of its own. The
# lookup is scoped to the form: a same-named element elsewhere is never touched.
SET_FIELD_JS = """([selector, name, value]) => {
  const form = document.querySelector(selector);
  if (!form) throw new Error("no form " + selector);
  const el = form.elements.namedItem(name);
  if (!(el instanceof HTMLSelectElement)) throw new Error("no single select named " + name);
  el.value = value;
  if (el.value !== value) throw new Error("value " + value + " not accepted by " + name);
}"""
# Exactly what form.submit() would send: [name, value] in order (disabled left out).
FORM_DATA_JS = """(selector) => {
  const form = document.querySelector(selector);
  if (!form) return null;
  return Array.from(new FormData(form).entries()).map(([k, v]) => [k, String(v)]);
}"""
# The lineup form's submittable controls: [name, tagName, type, value].
FORM_CONTROLS_JS = """(selector) => {
  const form = document.querySelector(selector);
  if (!form) return null;
  return Array.from(form.elements)
    .filter((el) => el.name && !el.disabled)
    .map((el) => [el.name, el.tagName.toLowerCase(), (el.type || "").toLowerCase(), el.value]);
}"""
# Disabled controls are left out of a form submission.
DISABLE_FIELDS_JS = """([selector, names]) => {
  const form = document.querySelector(selector);
  for (const el of Array.from(form.elements)) {
    if (names.includes(el.name)) el.disabled = true;
  }
}"""
SUBMIT_JS = "(selector) => document.querySelector(selector).submit()"
# Sets one Basketball Monster form field by name without dispatching any events, so an
# AutoPostBack control can't start a page load of its own (h2h-advisor's).
SET_POSTBACK_FIELD_JS = """([name, value]) => {
  const el = document.getElementsByName(name)[0];
  if (!el) throw new Error("no form field named " + name);
  el.value = value;
  if (el.value !== value) throw new Error("value " + value + " not accepted by " + name);
}"""
# WebForms' own postback: the event target, an empty argument (the guard refuses any other).
POSTBACK_JS = "(target) => __doPostBack(target, '')"
DIGITS = re.compile(r"[0-9]+", re.ASCII)
ADD_FORM = "form#add-drop-players-form"
# The add/drop form's hidden fields, as recorded (docs/discovery.md): the guard's
# [add_drop_post] lets out exactly these plus the registered dpid.
ADD_FORM_HIDDEN = ("stage", "crumb", "stat1", "stat2", "apid")
# The add page's heading for an instant free-agent add (docs/discovery.md). Any other
# heading (a waiver claim's page, never recorded) is refused: the agent never claims.
FREE_AGENT_ADD = "Add Free Agent"
# A rejected add/drop is sent once more at most: two POSTs per registration.
MAX_ADD_DROP_POSTS = 2
# Unticks every drop box of the add form, ticks the one for ``drop`` (none when
# null), fires no event, and returns exactly what form.submit() would send.
SET_DROP_JS = """([selector, field, drop]) => {
  const form = document.querySelector(selector);
  if (!form) throw new Error("no form " + selector);
  const boxes = Array.from(form.elements).filter(
    (el) => el.name === field && el.type === "checkbox");
  for (const box of boxes) box.checked = false;
  if (drop !== null) {
    const box = boxes.find((el) => el.value === drop);
    if (!box || box.disabled) throw new Error("no enabled drop box for " + drop);
    box.checked = true;
  }
  return Array.from(new FormData(form).entries()).map(([k, v]) => [k, String(v)]);
}"""
# Every request of the page pauses here first and is judged; a first request the
# guard allows goes on to the route hook. Request stage only, so nothing is ever
# held at the response.
HOP_GUARD_PATTERNS = [{"urlPattern": "*", "requestStage": "Request"}]
# How many recent requests the hop guard remembers by networkId. A restarted hop
# comes right after its request, so the oldest can go.
HOP_MEMORY = 4096
# Chrome attaches the hop guard to each target under the page and holds it before
# it runs, so the guard pauses its requests too. The hold works for cross-process
# frames only: a worker or a worklet runs whether or not it is released (no frame
# can start either: the init script removes Worker and every worklet entry point).
# Not flattened: Playwright's CDP session drops a flattened child's messages, so they
# come wrapped in Target.receivedMessageFromTarget instead.
CHILD_TARGETS = {"autoAttach": True, "waitForDebuggerOnStart": True, "flatten": False}
# A dedicated worker's target has no Fetch domain: its requests pause in its frame's.
WORKER_TARGET = "worker"


class BrowserBusy(Exception):
    def __init__(self) -> None:
        super().__init__("browser busy in another session")


class NeedsLogin(Exception):
    def __init__(self, account: Profile, reason: str) -> None:
        super().__init__(f"{account} needs login: {reason}")
        self.account = account
        self.reason = reason


class FetchFailed(Exception):
    def __init__(self, account: Profile, status_or_reason: int | str) -> None:
        super().__init__(f"{account} fetch failed: {status_or_reason}")
        self.account = account
        self.status_or_reason = status_or_reason


class PageBudgetExceeded(Exception):
    def __init__(self, account: Profile) -> None:
        super().__init__(f"{account}: daily page budget spent")
        self.account = account


@dataclass(frozen=True)
class PageResult:
    url: str
    final_url: str
    html: str
    fetched_at: datetime


class PageCounter(Protocol):
    """Count one more page load for ``account`` today; return today's total."""

    def __call__(self, account: Profile) -> int: ...


class InMemoryPageCounter:
    """Per account and local day; forgotten on restart (the StateStore replaces it)."""

    def __init__(self, today: Callable[[], object] = date.today) -> None:
        self._today = today
        self._counts: dict[tuple[str, object], int] = {}

    def __call__(self, account: Profile) -> int:
        key = (account, self._today())
        self._counts[key] = self._counts.get(key, 0) + 1
        return self._counts[key]


class ProfileLock:
    """Exclusive, non-blocking advisory lock on the profile directory.

    Release closes the descriptor without ``flock(LOCK_UN)``: the lock belongs to
    the open file description, so unlocking would also drop it for a child that
    inherited the fd (``fileno``). It is freed once no process holds the file open.
    The lock file is left in place.
    """

    def __init__(self, profile_dir: Path) -> None:
        self._path = Path(profile_dir) / LOCK_FILE
        self._fd: int | None = None

    def __enter__(self) -> Self:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self._path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            raise BrowserBusy() from None
        except BaseException:
            os.close(fd)
            raise
        self._fd = fd
        return self

    def fileno(self) -> int:
        """The locked descriptor. A child given it (``pass_fds``) shares the lock,
        which then lasts until both this holder and the child are gone."""
        if self._fd is None:
            raise RuntimeError("profile lock is not held")
        return self._fd

    def __exit__(self, *exc: object) -> None:
        if self._fd is not None:
            fd, self._fd = self._fd, None
            os.close(fd)


class _ThreadPlaywright(threading.local):
    """The thread's running sync Playwright and how many sessions use it."""

    playwright: Any = None
    users = 0


_THREAD_PLAYWRIGHT = _ThreadPlaywright()


@contextmanager
def _thread_playwright() -> Iterator[Any]:
    """The thread's running Playwright, started only when the thread has none and
    stopped when its last session closes. A second sync Playwright on a thread whose
    first still runs fails ("using Playwright Sync API inside the asyncio loop"), and
    a watch pass opens the bbm session inside the roto one. Each session still
    launches its own Chrome on its own profile, with its own routes and guard."""
    shared = _THREAD_PLAYWRIGHT
    if shared.playwright is None:
        shared.playwright = sync_playwright().start()
    shared.users += 1
    try:
        yield shared.playwright
    finally:
        shared.users -= 1
        if shared.users == 0:
            playwright, shared.playwright = shared.playwright, None
            playwright.stop()


def chrome_binary() -> Path:
    return Path(os.environ.get(CHROME_ENV) or CHROME_BIN)


def disable_features_args(features: Iterable[str]) -> tuple[str, str]:
    """Playwright's own ``--disable-features`` argument, to leave out (``ignore_default_args``),
    and the one to pass instead: Playwright's features, then each of ``features`` not among
    them. Chrome reads only the last ``--disable-features``, so a second one would turn
    Playwright's features back on."""
    own = ",".join(PLAYWRIGHT_DISABLED_FEATURES)
    merged = ",".join(dict.fromkeys([*PLAYWRIGHT_DISABLED_FEATURES, *features]))
    return f"--disable-features={own}", f"--disable-features={merged}"


class MissingRoster(ValueError):
    """The page has no ``table#statTable0`` or no ``form#roster-edit-form``."""


def _is_add_drop_action(url: str) -> bool:
    """``url`` is the add form's action, an add/drop POST's target, however its path is
    spelled (any host; percent-encoding decoded)."""
    try:
        path = unquote(urlsplit(url).path)
    except ValueError:
        return True  # unreadable: judged as the add/drop POST, the safe side
    return ADD_DROP_POST_PATH.fullmatch(path) is not None


def roster_key(pair: AddDrop, verify_date: date, outcome: str) -> str:
    """The ``roster:`` alert key of one add/drop save's outcome: one per save and outcome,
    so the alert throttle (one per key in six hours) holds back only the same alert
    repeated, never another save's."""
    drop = pair.drop_id or "none"
    return f"roster:{pair.league}:{verify_date}:{pair.add_id}:{drop}:{outcome}"


class AddDropUnconfirmed(Exception):
    """An add/drop POST left, and then something failed before the team page re-read
    could say whether Yahoo kept it: the owner has to look. ``pages`` are the pages read
    on the way (the add page, the POST's response, a re-read), for the record."""

    def __init__(
        self,
        league: str,
        pair: AddDrop,
        posts: int,
        reason: str,
        pages: tuple[tuple[str, PageResult], ...] = (),
    ) -> None:
        drop = f", drop {pair.drop_id}" if pair.drop_id is not None else ""
        super().__init__(
            f"league {league}: add {pair.add_id}{drop} sent (POSTs: {posts}) "
            f"but not confirmed: {reason}"
        )
        self.league, self.pair, self.posts, self.reason = league, pair, posts, reason
        self.pages = pages


class _NotSent(Exception):
    """The add/drop POST never left the machine (refused before it, or by the guard)."""


@dataclass(frozen=True)
class AddDropResult:
    """What ``submit_add_drop`` did. ``posts`` counts the POSTs that may have
    reached Yahoo; ``problem`` says why nothing was saved; ``pages`` holds every
    page read or answered on the way, labelled ``add_page``, ``response`` or
    ``team``, for the record."""

    saved: bool
    posts: int
    problem: str | None
    pages: tuple[tuple[str, PageResult], ...]


def add_form_problem(form: AddForm, league: str, team: str, pair: AddDrop) -> str | None:
    """Why the add page just read must not be submitted for ``pair``, or None.

    The page is an instant free-agent add (its heading, never a waiver claim), the
    form posts to the own team's ``addplayer``, adds the registered player, has
    exactly the recorded hidden fields, and offers the registered drop as droppable
    (``DropOption.droppable``); the player to add is not on the drop list already.
    """
    if form.heading != FREE_AGENT_ADD:
        return f"the add page is not a free-agent add ({form.heading!r}): never a claim"
    if form.action != f"/nba/{league}/{team}/addplayer":
        return f"the add page's form posts to {form.action}, not team {league}/{team}"
    if form.add_id != pair.add_id:
        return f"the add page is for player {form.add_id}, not {pair.add_id}"
    names = sorted(name for name, _ in form.hidden)
    if names != sorted(ADD_FORM_HIDDEN):
        return f"the add page's form has unexpected fields {names}"
    if any(d.yahoo_id == pair.add_id for d in form.drop_options):
        return f"{form.add_name} is already on the roster"
    if pair.drop_id is None:
        return None
    option = next((d for d in form.drop_options if d.yahoo_id == pair.drop_id), None)
    if option is None:
        return f"drop {pair.drop_id} is not offered on Yahoo's add page"
    if not option.droppable:
        return f"Yahoo won't let {option.name} ({pair.drop_id}) be dropped now"
    return None


def _describe(form: AddForm, pair: AddDrop) -> str:
    drop = next((d.name for d in form.drop_options if d.yahoo_id == pair.drop_id), None)
    text = f"add {form.add_name} ({pair.add_id})"
    return text + (f", drop {drop} ({pair.drop_id})" if pair.drop_id is not None else "")


def il_player_slots(html: str, *, strict: bool = False) -> dict[str, str]:
    """Yahoo ids of the players in IL / IL+ slots of the roster table, each
    mapped to that slot (``IL`` or ``IL+``).

    The id is the name of the row's editable control (``<select name="<id>">``).
    With ``strict`` (a page about to be saved) a missing roster table or lineup
    form raises MissingRoster instead of reading as "no IL players".
    """
    tree = LexborHTMLParser(html)
    if strict:
        for selector in ("table#statTable0", LINEUP_FORM):
            if tree.css_first(selector) is None:
                raise MissingRoster(f"page has no {selector}")
    slots: dict[str, str] = {}
    for tr in tree.css("table#statTable0 tr"):
        label = tr.css_first("td.pos span.pos-label[data-pos]")
        slot = label.attributes.get("data-pos") if label is not None else None
        if slot not in IL_SLOTS:
            continue
        for control in tr.css("[name]"):
            name = control.attributes.get("name") or ""
            if DIGITS.fullmatch(name):
                slots[name] = slot
    return slots


def is_login_url(url: str, rules: GuardRules) -> bool:
    try:
        host = normalize_host(urlsplit(url).hostname)
    except ValueError:
        return False
    return host in rules.hosts.login


def detect_auth_problem(final_url: str, html: str, rules: GuardRules | None = None) -> str | None:
    """Why this page shows we are not (usably) logged in, or None if it looks fine."""
    rules = rules or GuardRules.load()
    if is_login_url(final_url, rules):
        return LOGIN_REASON
    text = html.lower()
    if any(marker in text for marker in CAPTCHA_MARKERS):
        return CAPTCHA_REASON
    return None


def disable_session_restore(profile_dir: Path, *, safe_browsing: bool = False) -> None:
    """Write the profile's settings before Chrome starts: a New Tab page at startup
    instead of the old tabs, preloading off, and the Google services of
    ``GOOGLE_SERVICES_OFF`` off, but for Safe Browsing when ``safe_browsing`` (the login
    window, where the owner types the Yahoo password; the next session turns it off).

    Merges into ``Default/Preferences`` (created if missing), keeping every other key.
    """
    prefs_path = Path(profile_dir) / "Default" / "Preferences"
    prefs: dict[str, Any] = {}
    if prefs_path.exists():
        try:
            loaded = json.loads(prefs_path.read_text(encoding="utf-8"))
        except ValueError:
            loaded = {}  # Chrome would discard an unreadable file too
        if isinstance(loaded, dict):
            prefs = loaded
    settings: list[tuple[str, object]] = [
        ("session.restore_on_startup", RESTORE_NEW_TAB_PAGE),
        ("session.startup_urls", []),
        ("net.network_prediction_options", NO_PRELOADING),
        *GOOGLE_SERVICES_OFF,
    ]
    if safe_browsing:
        settings.append(("safebrowsing.enabled", True))
    for name, value in settings:
        *parents, leaf = name.split(".")
        node = prefs
        for key in parents:
            if not isinstance(node.get(key), dict):
                node[key] = {}
            node = node[key]
        node[leaf] = value
    prefs_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = prefs_path.with_name(prefs_path.name + ".lineups-tmp")
    tmp.write_text(json.dumps(prefs), encoding="utf-8")
    tmp.replace(prefs_path)


def forget_variations_seed(profile_dir: Path) -> None:
    """Delete the variations seed Chrome stored in ``profile_dir`` (a user-data dir), so
    a session starts with Chrome's own defaults and no field trial: the files of
    ``VARIATIONS_SEED_FILES``, and Local State's ``variations_`` keys, keeping every other
    key. A Local State Chrome can't read is left alone: Chrome discards it, seed and all."""
    profile = Path(profile_dir)
    for name in VARIATIONS_SEED_FILES:
        path = profile / name
        if not path.is_dir():  # Chrome reads no seed from a directory, nor is one removed
            path.unlink(missing_ok=True)
    local_state = profile / LOCAL_STATE
    try:
        loaded = json.loads(local_state.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if not isinstance(loaded, dict):
        return
    kept = {k: v for k, v in loaded.items() if not k.startswith(VARIATIONS_STATE_PREFIX)}
    tmp = local_state.with_name(LOCAL_STATE + ".lineups-tmp")
    tmp.write_text(json.dumps(kept), encoding="utf-8")
    tmp.replace(local_state)


class PreloadingOn(RuntimeError):
    def __init__(self, account: Profile) -> None:
        super().__init__(
            "Chrome does not report its 'Preload pages' setting"
            f" (net.network_prediction_options) off in the {account} profile, so no"
            " browser session starts and lineups are not being set. Report this, or"
            " update the agent: Chrome may have renamed the setting."
        )
        self.account = account


def _require_no_preloading(cdp: Any, account: Profile) -> None:
    """Raise PreloadingOn unless Chrome, asked on ``cdp``, says the profile's setting
    turned preloading off (``disable_session_restore`` writes it). Chrome reports
    the state as the Preload domain is enabled; a renamed setting or a missing
    report is no session, never preloading nothing judges."""
    states: list[dict[str, Any]] = []
    cdp.on("Preload.preloadEnabledStateUpdated", lambda state: states.append(state))
    cdp.send("Preload.enable")
    cdp.send("Preload.disable")
    if not states or states[-1].get("disabledByPreference") is not True:
        raise PreloadingOn(account)


class UnguardedApisPresent(RuntimeError):
    def __init__(self, account: Profile, present: list[str]) -> None:
        super().__init__(
            f"Page scripts in the {account} profile's Chrome can reach {', '.join(present)},"
            " which send what no guard sees, so no browser session starts and lineups are"
            " not being set. Report this, or update the agent: a Chrome update may have"
            " brought them back."
        )
        self.account = account
        self.present = present


def _answer_check(route: Any) -> None:
    """The startup check's only route: its page answered here, every other request
    refused. With preloading off (checked first), nothing the check page causes leaves
    the machine."""
    if route.request.url == STARTUP_CHECK_URL:
        route.fulfill(status=200, content_type="text/html", body=STARTUP_CHECK_HTML)
    else:
        route.abort("blockedbyclient")


def _require_unguarded_apis_gone(context: Any, page: Any, account: Profile) -> None:
    """Raise UnguardedApisPresent unless every API the init script removes, and every
    one that must stay absent, is gone from the first page after the init script: one
    evaluate, on a page ``_answer_check`` answers, run before the hop guard starts and
    after ``_require_no_preloading``."""
    context.route("**/*", _answer_check)
    page.goto(STARTUP_CHECK_URL)
    present = page.evaluate(PRESENT_APIS_JS)
    if not isinstance(present, list):
        raise UnguardedApisPresent(account, [NO_ANSWER])
    if present:
        raise UnguardedApisPresent(account, present)
    context.unroute("**/*", _answer_check)


def _same_get(before: Any, hop: Any, url: str | None) -> bool:
    """``hop`` sends ``before`` again: both a GET of ``url``."""
    return (
        url is not None
        and before.url == hop.url == url
        and before.method.upper() == hop.method.upper() == "GET"
    )


def _strip_fragment(url: str) -> str:
    return url.split("#", 1)[0]


def _first_line(exc: BaseException) -> str:
    return (str(exc).strip().splitlines() or [type(exc).__name__])[0]


def _retryable(status: int) -> bool:
    return status in RETRY_STATUSES or status >= 500


def _is_preflight(request: dict[str, Any]) -> bool:
    """Chrome's own CORS preflight: an OPTIONS carrying ``Access-Control-Request-Method``,
    a header no page script may set."""
    headers = request.get("headers") or {}
    return request["method"].upper() == "OPTIONS" and any(
        name.lower() == "access-control-request-method" for name in headers
    )


def _kind_without_memory(event: dict[str, Any]) -> str:
    """``_pause_kind`` for the browser-wide session, which keeps no memory:
    ``redirect`` with ``redirectedRequestId``, ``unrouted`` without ``networkId``,
    else ``first``."""
    if "redirectedRequestId" in event:
        return "redirect"
    return "unrouted" if event.get("networkId") is None else "first"


def _post_data(request: dict[str, Any]) -> str | None:
    """The body of a paused request as Playwright reads it: its entries, decoded."""
    entries = request.get("postDataEntries")
    if entries:
        body = b"".join(base64.b64decode(entry.get("bytes", "")) for entry in entries)
        return body.decode("utf-8", errors="replace")
    return request.get("postData")


class _ChildTarget:
    """A target attached under the page, reached through its parent's session:
    each command goes out wrapped in ``Target.sendMessageToTarget``, and its answer
    comes back in a ``Target.receivedMessageFromTarget`` message."""

    def __init__(self, parent: Any, session_id: str, kind: str) -> None:
        if not isinstance(session_id, str):
            raise TypeError("session id")
        self._parent = parent
        self.session_id = session_id
        self.kind = kind
        self._last_id = 0
        # The commands that hold it, by id, until Chrome answers each: it runs once
        # none is left and none was refused.
        self.awaiting: dict[int, str] = {}
        self.refused = False

    def send(self, method: str, params: dict[str, Any] | None = None) -> None:
        self._last_id += 1
        message = {"id": self._last_id, "method": method, "params": params or {}}
        self._parent.send(
            "Target.sendMessageToTarget",
            {"sessionId": self.session_id, "message": json.dumps(message)},
        )

    def hold(self) -> None:
        """Pause its requests in the hop guard and attach its own children the same
        way. Both ids are known before either goes out: an answer can arrive before
        the send returns."""
        first = self._last_id + 1
        self.awaiting = {first: "Fetch.enable", first + 1: "Target.setAutoAttach"}
        self.send("Fetch.enable", {"patterns": HOP_GUARD_PATTERNS})
        self.send("Target.setAutoAttach", CHILD_TARGETS)

    def resume(self) -> None:
        """Let the target run. Never raises (it may be gone)."""
        try:
            self.send("Runtime.runIfWaitingForDebugger")
        except Exception:  # noqa: BLE001 - the target is gone
            log.debug("hop guard could not resume a child target", exc_info=True)


class BrowserSession:
    """Headless Chrome on ``paths.profile_dir(account)``, every request guarded.

    ``before_guard``, ``proxy`` and ``ignore_https_errors`` are test seams (the last
    lets a test's local TLS server stand in for Yahoo): ``before_guard(context)`` runs
    before the guard's route is registered, so routes it adds only ever see
    requests the guard allowed (Playwright runs the newest route first and the
    guard hands allowed requests on with ``route.fallback()``).
    """

    def __init__(
        self,
        account: Profile,
        own_teams: frozenset[tuple[str, str]],
        limits: Limits,
        on_block: Callable[[str, str, str, bool], None] | None = None,
        *,
        rules: GuardRules | None = None,
        page_counter: PageCounter | None = None,
        sleep: Callable[[float], None] = time.sleep,
        rng: random.Random | None = None,
        proxy: dict[str, str] | None = None,
        before_guard: Callable[[Any], None] | None = None,
        adds_mode: AddsMode = "off",
        on_request: Callable[[str, str], None] | None = None,
        ignore_https_errors: bool = False,
        on_chrome: Callable[[str], None] | None = None,
        daily_pages: int | None = None,
    ) -> None:
        """``adds_mode`` is handed to the guard with every request: the add/drop
        POST leaves only while it is ``live`` (``[add_drop_post]``). ``on_chrome`` is
        told the version of each Chrome the session starts: an observer, whose
        failure never stops the session. ``daily_pages`` is the profile's daily page
        cap, ``[limits] yahoo_daily_pages`` unless given; the ``bbm`` profile must be
        given its own (``[adds] bbm_daily_pages``), and its adds mode is ``off``."""
        if account == BBM and (daily_pages is None or adds_mode != "off"):
            raise ValueError("the bbm profile needs its own daily_pages and adds mode off")
        self._account: Profile = account
        self._own_teams = own_teams
        self._limits = limits
        self._daily_pages = limits.yahoo_daily_pages if daily_pages is None else daily_pages
        # Basketball Monster's rules: the bbm profile's guard. None on a Yahoo profile.
        self._bbm_rules = BbmRules.load() if account == BBM else None
        self._on_block = on_block
        self._on_request = on_request
        self._on_chrome = on_chrome
        self._rules = rules or GuardRules.load()
        self._page_counter: PageCounter = page_counter or InMemoryPageCounter()
        self._sleep = sleep
        self._rng = rng or random.Random()
        self._proxy = proxy
        self._before_guard = before_guard
        self._ignore_https_errors = ignore_https_errors
        self._stack: ExitStack | None = None
        self._context: Any = None
        self._page: Any = None
        self._last_load: float | None = None
        # A main-frame navigation of the current load went to a login page.
        self._saw_login_navigation = False
        # IL / IL+ ids of the page currently loaded: any POST carrying one is denied.
        self._il_players: dict[str, str] = {}
        # The add/drop page URL fetch_add_page is loading: the guard lets out that
        # one top-frame request, then it is cleared.
        self._armed_add_page: str | None = None
        self._adds_mode = adds_mode
        # The add/drop expect_add_drop registered, for the next submit_add_drop only.
        self._registered: AddDrop | None = None
        # That add/drop while submit_add_drop is posting it: the guard lets out one
        # POST of exactly it, then it is cleared.
        self._armed_add_drop: AddDrop | None = None
        # POSTs the route hook has let out, so a failed submit knows whether one left.
        self._posts_out = 0
        # POSTs the page's hop guard let on (it judges each first, the route hook
        # next): a POST counts as gone when either let it on (``_posts_left``).
        self._posts_let_on = 0
        # The add/drop POST sent again and refused while its load ran: a 307 / 308
        # hop of it, or another POST to the add form's action (``_note_refused``),
        # whatever error the load then ends with. That save is never resent. Any
        # other refused request (Yahoo's widget POSTs, a beacon) is no resend.
        self._refused_post_in_load = False
        # The same URL for as long as that load runs: the browser-wide session's
        # grant, which it never clears (only the route hook disarms).
        self._loading_add_page: str | None = None
        # The armed add/drop for as long as its POST's load runs: the browser-wide
        # session's grant, which it never clears (only the route hook disarms).
        self._loading_add_drop: AddDrop | None = None
        # The networkId of the armed add page's first request, once the page's session
        # let it on: Chrome may restart that load once (Critical-CH) under the same id.
        self._add_page_network: Any = None
        # The page's session let that restart on: the load's chain shows it as a hop.
        self._add_page_restarted = False
        # networkIds the hop guard has paused, oldest first (at most HOP_MEMORY).
        self._paused_ids: OrderedDict[Any, None] = OrderedDict()
        # Targets attached under the page, by their session id.
        self._child_targets: dict[str, _ChildTarget] = {}

    # -- lifecycle -------------------------------------------------------------

    def __enter__(self) -> Self:
        stack = ExitStack()
        profile = paths.profile_dir(self._account)
        try:
            # The lock comes first so a second instance never starts Chrome.
            stack.enter_context(ProfileLock(profile))
            disable_session_restore(profile)
            forget_variations_seed(profile)
            playwright = stack.enter_context(_thread_playwright())
            playwrights_features, features = disable_features_args(DISABLED_FEATURES)
            options: dict[str, Any] = {
                "executable_path": str(chrome_binary()),
                "headless": True,
                "service_workers": "block",  # route() cannot see SW traffic
                "ignore_default_args": [MOCK_KEYCHAIN_ARG, playwrights_features],
            }
            args = [*HTTP1_ONLY_ARGS, features]
            if self._proxy is not None:
                options["proxy"] = self._proxy
            if self._ignore_https_errors:
                options["ignore_https_errors"] = True
                # Playwright's setting misses a cross-site frame's own network
                # partition: there only Chrome's flag accepts the test certificate.
                args.append(IGNORE_CERTIFICATE_ERRORS_ARG)
            options["args"] = args
            context = playwright.chromium.launch_persistent_context(str(profile), **options)
            stack.callback(context.close)
            self._report_chrome(context)
            # Before any navigation, so it applies to every document from here on.
            context.add_init_script(NO_UNGUARDED_APIS_JS)
            if self._before_guard is not None:
                self._before_guard(context)
            context.route("**/*", self._on_route)
            context.route_web_socket("**/*", self._on_web_socket)
            pages = list(context.pages)
            page = pages[0] if pages else context.new_page()
            for extra in pages[1:]:
                extra.close()
            # Asked before the session navigates anywhere: with preloading on, even the
            # check page below would make Chrome look up and preconnect to its host.
            cdp = context.new_cdp_session(page)
            _require_no_preloading(cdp, self._account)
            # Only a page answered locally comes next; nothing it causes leaves.
            _require_unguarded_apis_gone(context, page, self._account)
            # Before the first request that can leave; if it can't be enabled, no session.
            self._guard_hops(context, cdp)
            # Anything the first page loaded before the hook existed is dropped.
            page.goto("about:blank")
            self._page = page
            page.on("request", self._on_page_request)
            context.on("page", self._on_new_page)
        except BaseException:
            self._page = None
            stack.close()
            raise
        self._stack, self._context, self._page = stack, context, page
        return self

    def __exit__(self, *exc: object) -> None:
        stack, self._stack = self._stack, None
        self._context = self._page = None
        if stack is not None:
            stack.close()

    # -- narrow test seams (the raw page and context are never handed out) ------

    def _run_script(self, script: str) -> Any:
        return self._page.evaluate(script)

    def _wait(self, ms: float) -> None:
        self._page.wait_for_timeout(ms)

    def _page_count(self) -> int:
        return len(self._context.pages)

    def set_own_teams(self, teams: frozenset[tuple[str, str]]) -> None:
        self._own_teams = teams

    # -- the profile's guard ----------------------------------------------------

    def _verdict(self, info: RequestInfo, *, top_frame: bool = False, **grants: Any) -> Verdict:
        """The profile's guard on ``info``: ``bbm_guard.decide`` for the ``bbm`` profile
        (which takes no grant: it never adds, drops or saves a lineup), else
        ``guard.decide`` with the own teams and ``grants`` (the IL slots, the account and
        the armed add page and add/drop, as each hook hands them)."""
        if self._bbm_rules is not None:
            return bbm_guard.decide(info, self._bbm_rules, top_frame=top_frame)
        return decide(info, self._rules, self._own_teams, top_frame=top_frame, **grants)

    def _alarming(self, info: RequestInfo, top_frame: bool) -> bool:
        if self._bbm_rules is not None:
            return bbm_guard.is_alarming(info, self._bbm_rules, top_frame=top_frame)
        return is_alarming(info, self._rules, top_frame=top_frame)

    def _is_login(self, url: str) -> bool:
        if self._bbm_rules is not None:
            return bbm_guard.is_login_url(url, self._bbm_rules)
        return is_login_url(url, self._rules)

    def _auth_problem(self, final_url: str, html: str) -> str | None:
        """Why this page shows the profile is not (usably) logged in, or None."""
        if self._bbm_rules is None:
            return detect_auth_problem(final_url, html, self._rules)
        if self._is_login(final_url):
            return LOGIN_REASON
        text = html.lower()
        if any(marker in text for marker in CAPTCHA_MARKERS):
            return CAPTCHA_REASON
        return BBM_LOGGED_OUT_REASON if BBM_LOGGED_OUT_MARKER in text else None

    # -- guard hooks -----------------------------------------------------------

    def _on_route(self, route: Any, request: Any) -> None:
        """Never raises: any failure here denies the request."""
        method, url = UNREAD, UNREAD
        alarming = False
        try:
            method, url = request.method, request.url
            is_navigation = request.is_navigation_request()
            top_frame = is_navigation and request.frame.parent_frame is None
            info = RequestInfo(
                method=method,
                url=url,
                resource_type=request.resource_type,
                is_navigation=is_navigation,
                post_data=request.post_data,
                headers=request.headers,
            )
            verdict = self._verdict(
                info,
                top_frame=top_frame,
                il_players=self._il_players,
                account=self._account,
                armed_add_page=self._armed_add_page,
                adds_mode=self._adds_mode,
                armed_add_drop=self._armed_add_drop,
            )
            allowed, reason = verdict.allowed, verdict.reason
            if allowed and url == self._armed_add_page:
                self._armed_add_page = None  # one request per arming
            if allowed and method.upper() == "POST":
                self._posts_out += 1
                self._armed_add_drop = None  # one POST per registration
            if not allowed:
                alarming = self._alarming(info, top_frame)
            if not allowed and top_frame and self._is_login(url):
                self._saw_login_navigation = True
        except Exception as exc:  # noqa: BLE001 - fail closed
            allowed = False
            reason = f"route handler error ({type(exc).__name__})"
        if allowed:
            try:
                route.fallback()  # no other route in production: goes to the network
            except Exception:  # noqa: BLE001 - the page is gone; nothing was sent
                log.debug("route.fallback failed for %s %s", method, url)
                return
            self._report_sent(method, url)
            return
        with suppress(Exception):  # already handled, or the page is gone
            route.abort("blockedbyclient")
        self._note_refused(method, url, hop=False)
        self._report_block(method, url, reason, alarming)

    def _guard_hops(self, context: Any, cdp: Any) -> None:
        """Pause every request of the page ``cdp`` is a session on, in that session, so
        ``_on_paused`` sees each redirect hop before Chrome sends it; the same in every
        target attached under it (``_on_attached``); and, browser-wide, each request
        that outlives its target (``_on_browser_paused``)."""
        main_frame = cdp.send("Page.getFrameTree")["frameTree"]["frame"]["id"]
        cdp.on("Fetch.requestPaused", lambda event: self._on_paused(cdp, main_frame, event))
        cdp.on("Target.attachedToTarget", lambda event: self._on_attached(cdp, main_frame, event))
        cdp.on(
            "Target.receivedMessageFromTarget",
            lambda event: self._on_child_message(main_frame, event),
        )
        cdp.on("Target.detachedFromTarget", self._on_detached)
        cdp.send("Fetch.enable", {"patterns": HOP_GUARD_PATTERNS})
        cdp.send("Target.setAutoAttach", CHILD_TARGETS)
        browser = context.browser.new_browser_cdp_session()
        browser.on(
            "Fetch.requestPaused",
            lambda event: self._on_browser_paused(browser, main_frame, event),
        )
        browser.send("Fetch.enable", {"patterns": HOP_GUARD_PATTERNS})

    def _on_browser_paused(self, cdp: Any, main_frame: str, event: dict[str, Any]) -> None:
        """A request paused browser-wide: every request of every target, judged here
        too, whatever a target's own session decides, since a target can go before
        its answer counts and a frame can leave its target. Judged without the hop
        memory and never logged as sent here. Never raises and never leaves it paused."""
        self._on_paused(cdp, main_frame, event, browser_wide=True)

    def _on_attached(self, parent: Any, main_frame: str, event: dict[str, Any]) -> None:
        """A target Chrome attached under ``parent``: pause its requests too and attach
        its own children the same way. A cross-process frame is held until Chrome
        answers (``_on_held``); a worker or worklet runs regardless. Never raises."""
        try:
            child = _ChildTarget(parent, event["sessionId"], event["targetInfo"]["type"])
        except Exception:  # noqa: BLE001 - nothing to talk to
            log.debug("hop guard got a target it cannot reach", exc_info=True)
            return
        self._child_targets[child.session_id] = child
        try:
            child.hold()
        except Exception as exc:  # noqa: BLE001 - it runs nothing: never resumed
            child.refused = True
            self._report_block("TARGET", child.kind, f"hop guard could not hold it: {exc}")

    def _on_held(self, child: _ChildTarget, answer: dict[str, Any]) -> None:
        """Chrome answered a command that holds ``child``. It runs once both are
        answered: its requests pause here (a worker has no Fetch domain: its
        requests pause in its frame's session) and its own children are held the
        same way. One refused is a block and leaves a cross-process frame held, never
        running; a worker or worklet runs regardless of the release."""
        command = child.awaiting.pop(answer["id"])
        worker_fetch = command == "Fetch.enable" and child.kind == WORKER_TARGET
        if "error" in answer and not worker_fetch:
            child.refused = True
            self._report_block(
                "TARGET",
                child.kind,
                f"hop guard cannot hold it: {command}: {answer['error']}",
                True,
            )
        if not child.awaiting and not child.refused:
            child.resume()

    def _on_child_message(self, main_frame: str, event: dict[str, Any]) -> None:
        """A message from a child target, for the child it came from. Never raises."""
        try:
            child = self._child_targets.get(event["sessionId"])
            message = json.loads(event["message"])
            method, params = message.get("method"), message.get("params") or {}
        except Exception:  # noqa: BLE001 - not a message the guard reads
            log.debug("hop guard could not read a child message", exc_info=True)
            return
        if child is None:
            return
        if message.get("id") in child.awaiting:
            self._on_held(child, message)
        elif method == "Fetch.requestPaused":
            self._on_paused(child, main_frame, params)
        elif method == "Target.attachedToTarget":
            self._on_attached(child, main_frame, params)
        elif method == "Target.receivedMessageFromTarget":
            self._on_child_message(main_frame, params)
        elif method == "Target.detachedFromTarget":
            self._on_detached(params)

    def _on_detached(self, event: dict[str, Any]) -> None:
        """A child target is gone: forget it."""
        self._child_targets.pop(event.get("sessionId"), None)

    def _on_paused(
        self, cdp: Any, main_frame: str, event: dict[str, Any], *, browser_wide: bool = False
    ) -> None:
        """A request paused in the hop guard. Never raises and never leaves it paused.

        Every pause is judged here, on what Chrome built (``_pause_kind``):

        - a first request, by the same guard as the route hook, which judges it
          again and logs it: Playwright continues one it can't tie to a frame (a
          frame going away) without routing it. Chrome's own CORS preflight, which
          Playwright answers itself, is judged as the read it asks about;
        - a redirect hop, or an unrouted request (no ``networkId``: a keepalive
          fetch or a beacon sent as its page goes away, which Playwright continues
          unrouted): a method other than GET / HEAD is always denied (a 307 / 308
          sending the POST again, or an unrouted POST); a read must pass the guard,
          as ``_check_redirects`` asks, and is logged here.

        A first request gets the route hook's grants: the armed add page, and the
        session's adds mode with the armed add/drop, so the registered add/drop POST
        (a top-frame navigation, ``[add_drop_post]``) goes on to the route hook, which
        alone disarms either once it lets one out.

        ``browser_wide``: the browser-wide session's pause. Judged the same way, but
        on ``_kind_without_memory`` (the hop memory is the target sessions'), with the
        add page and the add/drop granted for their whole load (``_loading_add_page``,
        ``_loading_add_drop``) and nothing logged as sent. Its grant is never wider
        than the route hook's: the same top-frame request of the same pair, only in
        ``live``, and every request of the page pauses in the page's own session too,
        where the armed pair is gone once the route hook let one POST out.

        Any failure while judging denies the request.
        """
        request_id = event.get("requestId")
        try:
            kind_of = _kind_without_memory(event) if browser_wide else self._pause_kind(event)
        except Exception:  # noqa: BLE001 - fail closed: judge it as a hop
            kind_of = "redirect"
        armed = self._loading_add_page if browser_wide else self._armed_add_page
        pair = self._loading_add_drop if browser_wide else self._armed_add_drop
        method, url = UNREAD, UNREAD
        alarming = False
        try:
            request = event["request"]
            method, url = request["method"], request["url"]
            kind = event.get("resourceType", "")
            top_frame = kind == "Document" and event.get("frameId") == main_frame
            info = RequestInfo(
                method,
                url,
                kind.lower(),
                kind == "Document",
                post_data=_post_data(request),
                headers=request.get("headers") or {},
            )
            if kind_of == "first" and _is_preflight(request):
                # Playwright answers it itself; judged as the read it asks about.
                verdict = self._verdict(replace(info, method="GET"))
                allowed, reason = verdict.allowed, f"preflight: {verdict.reason}"
            elif kind_of == "first":
                verdict = self._verdict(
                    info,
                    top_frame=top_frame,
                    il_players=self._il_players,
                    account=self._account,
                    armed_add_page=armed,  # only the route hook disarms either
                    adds_mode=self._adds_mode,
                    armed_add_drop=pair,
                )
                allowed, reason = verdict.allowed, verdict.reason
                if allowed and not browser_wide and armed is not None and url == armed:
                    self._add_page_network = event.get("networkId")
                if allowed and not browser_wide and method.upper() == "POST":
                    self._posts_let_on += 1  # counted as gone; the route hook disarms
            elif self._is_add_page_restart(event, method, url, top_frame, browser_wide):
                # Chrome sending the armed add page's own load again, with the client
                # hints Yahoo's answer asked for (Critical-CH): once per load.
                self._add_page_network = None
                self._add_page_restarted = True
                verdict = self._verdict(
                    info,
                    top_frame=top_frame,
                    account=self._account,
                    armed_add_page=self._loading_add_page,
                )
                allowed, reason = verdict.allowed, f"restart: {verdict.reason}"
            elif method.upper() in READ_METHODS:
                # No armed page: neither a hop nor an unrouted request is the add/drop
                # page's own load, and only a POST would need the IL slots. No adds
                # mode or armed add/drop either: neither is ever the add/drop POST.
                verdict = self._verdict(info)
                allowed, reason = verdict.allowed, f"{kind_of}: {verdict.reason}"
            elif kind_of == "redirect":
                allowed, reason = False, f"redirect would send the {method} again"
            else:
                allowed, reason = False, f"unrouted {method} (a keepalive fetch or beacon)"
            if not allowed:
                if top_frame and self._is_login(url):
                    self._saw_login_navigation = True
                alarming = self._alarming(info, top_frame)
        except Exception as exc:  # noqa: BLE001 - fail closed
            allowed, alarming = False, True
            reason = f"hop guard error ({type(exc).__name__})"
        if not allowed:
            self._resolve(cdp, request_id, allow=False)
            self._note_refused(method, url, hop=kind_of == "redirect")
            self._report_block(method, url, reason, alarming)
        elif self._resolve(cdp, request_id, allow=True) and kind_of != "first" and not browser_wide:
            self._report_sent(method, url)  # a first request is the route hook's to log

    def _is_add_page_restart(
        self, event: dict[str, Any], method: str, url: str, top_frame: bool, browser_wide: bool
    ) -> bool:
        """The page's session pausing the armed add page's GET a second time under the
        networkId its first request had, with no ``redirectedRequestId``: Chrome's
        restart of that navigation (a Critical-CH answer), not a redirect hop. The
        browser-wide session needs no such case: it grants the page for its whole load."""
        return (
            not browser_wide
            and "redirectedRequestId" not in event
            and self._add_page_network is not None
            and event.get("networkId") == self._add_page_network
            and method.upper() == "GET"
            and top_frame
            and url == self._loading_add_page
        )

    def _pause_kind(self, event: dict[str, Any]) -> str:
        """``redirect``: a hop, as ``redirectedRequestId`` says or as its ``networkId``
        (the same for every hop of one request) paused before; ``unrouted``: no
        ``networkId``, which Playwright continues without its routes; ``first``:
        any other, which the route hook judges too. Remembers the networkId."""
        network_id = event.get("networkId")
        if network_id is None:
            return "redirect" if "redirectedRequestId" in event else "unrouted"
        seen = network_id in self._paused_ids
        self._paused_ids[network_id] = None
        self._paused_ids.move_to_end(network_id)
        while len(self._paused_ids) > HOP_MEMORY:
            self._paused_ids.popitem(last=False)
        return "redirect" if seen or "redirectedRequestId" in event else "first"

    @staticmethod
    def _resolve(cdp: Any, request_id: Any, *, allow: bool) -> bool:
        """Let a paused request go on, or fail it; one that can't go on is failed.
        True when it went on. Never raises (the page may be gone)."""
        if allow:
            try:
                cdp.send("Fetch.continueRequest", {"requestId": request_id})
                return True
            except Exception:  # noqa: BLE001 - fail it instead
                log.debug("hop guard could not continue a request", exc_info=True)
        try:
            cdp.send(
                "Fetch.failRequest", {"requestId": request_id, "errorReason": "BlockedByClient"}
            )
        except Exception:  # noqa: BLE001 - the page is gone; the request went nowhere
            log.debug("hop guard could not fail a request", exc_info=True)
        return False

    def _on_page_request(self, request: Any) -> None:
        """Sees every request of the page, redirect hops included (the route hook
        does not), so a redirect to a login page is recognised even if that hop fails.
        It cannot stop a request; it only observes."""
        try:
            if (
                request.is_navigation_request()
                and request.frame.parent_frame is None
                and self._is_login(request.url)
            ):
                self._saw_login_navigation = True
        except Exception:
            log.debug("request observer failed", exc_info=True)

    def _on_web_socket(self, ws: Any) -> None:
        url = "?"
        try:
            url = ws.url
            ws.close()
        except Exception:
            log.debug("websocket close failed", exc_info=True)
        finally:
            self._report_block("WEBSOCKET", url, "websockets are never allowed")

    def _on_new_page(self, page: Any) -> None:
        if page is self._page:
            return
        url = "?"
        try:
            url = page.url
            page.close()
        except Exception:
            log.debug("popup close failed", exc_info=True)
        finally:
            self._report_block("GET", url, "popup closed")

    def _report_chrome(self, context: Any) -> None:
        """Tell ``on_chrome`` the version of the Chrome just started. Never raises."""
        if self._on_chrome is None:
            return
        try:
            self._on_chrome(context.browser.version)
        except Exception:
            log.exception("on_chrome callback failed")

    def _report_sent(self, method: str, url: str) -> None:
        """Runs inside the route callback, after the request was handed on."""
        if self._on_request is None:
            return
        try:
            self._on_request(method, url)
        except Exception:
            log.exception("on_request callback failed")

    def _note_refused(self, method: str, url: str, *, hop: bool) -> None:
        """A request the guard refused while the add/drop POST loads: the save is
        marked as sent again (never resent, a ``guard:`` alert) only when it is that
        POST again: a redirect hop that is no read (a 307 / 308), or a POST to the add
        form's action. A request the guard could not read (``?``) counts as that POST,
        the safe side. Anything else refused then is no resend: it is only reported.
        A child target the hop guard could not hold (``TARGET``) is not noted: it is
        never resumed, so it sends nothing, the add/drop POST included."""
        if self._loading_add_drop is None or method.upper() in READ_METHODS:
            return
        if hop or UNREAD in (method, url) or _is_add_drop_action(url):
            self._refused_post_in_load = True

    def _report_block(self, method: str, url: str, reason: str, alarming: bool = False) -> None:
        """Runs inside Playwright callbacks: no I/O beyond the log line here."""
        level = logging.WARNING if alarming else logging.DEBUG
        log.log(level, "blocked %s %s (%s): %s", method, url, self._account, reason)
        if self._on_block is None:
            return
        try:
            self._on_block(method, url, reason, alarming)
        except Exception:
            log.exception("on_block callback failed")

    # -- navigation ------------------------------------------------------------

    def _pace(self) -> None:
        """Spend one page of today's budget, then wait out the random gap."""
        if self._page_counter(self._account) > self._daily_pages:
            raise PageBudgetExceeded(self._account)
        if self._last_load is None:
            return
        gap = self._rng.uniform(self._limits.delay_min_s, self._limits.delay_max_s)
        remaining = gap - (time.monotonic() - self._last_load)
        if remaining > 0:
            self._sleep(remaining)

    @contextmanager
    def _navigation(self) -> Iterator[None]:
        """Turn Playwright navigation errors into NeedsLogin / FetchFailed."""
        self._saw_login_navigation = False
        try:
            yield
        except PlaywrightError as exc:
            if self._saw_login_navigation:
                raise NeedsLogin(self._account, LOGIN_REASON) from exc
            if "ERR_BLOCKED_BY_CLIENT" in str(exc):
                self._settle()
                raise FetchFailed(self._account, BLOCKED_BY_GUARD) from exc
            raise FetchFailed(self._account, f"navigation error: {_first_line(exc)}") from exc

    def _settle(self) -> None:
        """Wait for the error page Chrome commits for a load the guard failed: it comes
        after Playwright reports the failure and would interrupt the next load (the
        re-read after a stopped add/drop redirect). A few seconds at most."""
        with suppress(PlaywrightError):
            self._page.wait_for_url(
                lambda url: url.startswith(CHROME_ERROR_PAGE), timeout=SETTLE_TIMEOUT_MS
            )

    def _check_redirects(self, response: Any) -> None:
        hops = []
        request = response.request
        while request is not None:
            hops.append(request)
            request = request.redirected_from
        hops.reverse()  # original request first
        if any(self._is_login(hop.url) for hop in hops):
            raise NeedsLogin(self._account, LOGIN_REASON)
        # The original request went through the route hook, later hops through the
        # hop guard; checked again here in case either let one through. The one
        # restart of the armed add page the hop guard let on reads as a hop of the
        # same GET: it passes once.
        restart = self._add_page_restarted
        for before, hop in pairwise(hops):
            if restart and _same_get(before, hop, self._loading_add_page):
                restart = False
                continue
            if hop.method.upper() not in READ_METHODS:
                raise FetchFailed(self._account, UNSAFE_REDIRECT)
            as_get = RequestInfo("GET", hop.url, "document", True)
            # No account: a redirect never lands on the add/drop page.
            if not self._verdict(as_get).allowed:
                raise FetchFailed(self._account, UNSAFE_REDIRECT)

    def _load(self, url: str, navigate: Callable[[], Any]) -> tuple[int, PageResult]:
        """One paced page load: navigate, then run every safety check."""
        self._pace()
        try:
            with self._navigation():
                response = navigate()
        finally:
            # The gap counts from the attempt: Yahoo may have seen it even if it failed.
            self._last_load = time.monotonic()
        if response is None:
            raise FetchFailed(self._account, "no response")
        self._check_redirects(response)
        self._page.wait_for_load_state("domcontentloaded")
        final_url = self._page.url
        if _strip_fragment(final_url) != _strip_fragment(response.url):
            # Meta refresh / script navigation: not paced, not checked.
            raise FetchFailed(self._account, "unexpected navigation")
        html = self._page.content()
        self._il_players = il_player_slots(html)
        reason = self._auth_problem(final_url, html)
        if reason is not None:
            raise NeedsLogin(self._account, reason)
        return response.status, PageResult(url, final_url, html, datetime.now(UTC))

    def fetch(self, url: str) -> PageResult:
        def navigate() -> Any:
            return self._page.goto(url, wait_until="domcontentloaded")

        status, result = self._load(url, navigate)
        if _retryable(status):
            self._sleep(RETRY_DELAY_S)
            status, result = self._load(url, navigate)
        if status >= 400:
            raise FetchFailed(self._account, status)
        return result

    def postback(
        self, url: str, event_target: str, select: Mapping[str, str] | None = None
    ) -> PageResult:
        """A Basketball Monster WebForms postback on the page at ``url`` (the ``bbm``
        profile only): set each field of ``select`` to its value, then post the form back
        with ``event_target`` as the event, once, as an ordinary paced load.

        The guard sees field names only, so values are constrained here, before any page
        interaction: only an approved event target (``post_event_targets``) and only
        settable fields (``post_settable_fields``). Values are assigned without firing
        ``change``, so the only page load is the single ``__doPostBack``, which passes the
        route hook and every check of a load. The page is loaded first unless the browser
        is on ``url`` already."""
        rules = self._bbm_rules
        if rules is None:
            raise ValueError(f"the {self._account} profile never posts back to Basketball Monster")
        if event_target not in rules.post_event_targets:
            raise FetchFailed(self._account, f"postback event target {event_target!r} not allowed")
        fields = dict(select or {})
        for name in fields:
            if name.casefold() not in rules.post_settable_fields:
                raise FetchFailed(self._account, f"postback field {name!r} may not be set")
        if self._page.url != url:
            self.fetch(url)
        try:
            for name, value in fields.items():
                self._page.evaluate(SET_POSTBACK_FIELD_JS, [name, value])
        except PlaywrightError as exc:
            raise FetchFailed(self._account, f"postback field: {_first_line(exc)}") from exc

        def navigate() -> Any:
            with self._page.expect_navigation(wait_until="domcontentloaded") as nav:
                self._page.evaluate(POSTBACK_JS, event_target)
            return nav.value

        status, result = self._load(url, navigate)
        if status >= 400:
            raise FetchFailed(self._account, status)
        return result

    def fetch_add_page(self, league: str, yahoo_id: str) -> PageResult:
        """Load the add/drop confirmation page for ``yahoo_id`` in ``league``.

        Arms exactly ``urls.add_player(league, yahoo_id)`` just before the
        navigation (after pacing, so the page still shown can't use it) and clears it
        afterwards, whatever happens: the guard allows that URL once, as this page's
        top-frame navigation, and nothing else under ``addplayer``. Chrome may send
        that same GET once more, under its first request's networkId, when Yahoo's
        answer asks for client hints (Critical-CH): the hop guard lets that one
        restart on, and the redirect check lets it pass. No retry. Which player may be
        loaded (a free agent, never a claim) is the caller's check.
        """
        url = urls.add_player(league, yahoo_id)

        def navigate() -> Any:
            self._armed_add_page = self._loading_add_page = url
            return self._page.goto(url, wait_until="domcontentloaded")

        try:
            status, result = self._load(url, navigate)
        finally:
            self._armed_add_page = self._loading_add_page = None
            self._add_page_network, self._add_page_restarted = None, False
        if status >= 400:
            raise FetchFailed(self._account, status)
        return result

    def submit_lineup(self, page_url: str, fields: list[tuple[str, str]]) -> PageResult:
        """Load ``page_url``, set the slot selects, and POST ``form#roster-edit-form``.

        Selects are set without firing events. Every non-select pair in ``fields``
        must equal the form's hidden fields exactly (a stale date or crumb means the
        page changed under us). IL / IL+ players are part of the save only as
        balanced swaps (``il_swap_problem``: an out player in for each one leaving
        that slot); any other IL field raises ValueError. The controls of IL players
        not in ``fields`` are disabled so the browser leaves them out of the POST,
        and the guard checks the POST against the IL slots just read. A page without
        the roster table or the lineup form fails closed.
        Selects are looked up inside the form only, and just before ``form.submit()``
        the form's serialized data must equal ``fields`` exactly (every select
        requested, nothing more), or nothing is sent. The POST is an ordinary
        navigation, so it passes the route hook.
        """
        loaded = self.fetch(page_url)
        try:
            il_players = il_player_slots(loaded.html, strict=True)
        except MissingRoster as exc:
            raise FetchFailed(self._account, str(exc)) from exc
        problem = il_swap_problem(((n, v) for n, v in fields if DIGITS.fullmatch(n)), il_players)
        if problem is not None:
            raise ValueError(f"lineup fields: {problem}")
        named = {name for name, _ in fields}
        frozen = sorted(set(il_players) - named)  # IL players not in a swap
        controls = self._page.evaluate(FORM_CONTROLS_JS, LINEUP_FORM)
        if controls is None:
            raise FetchFailed(self._account, "no lineup form on the page")
        selects = {name for name, tag, _, _ in controls if tag == "select"}
        page_hidden = sorted(
            (name, value)
            for name, tag, kind, value in controls
            if tag == "input" and kind == "hidden" and name not in frozen
        )
        given_hidden = sorted((n, v) for n, v in fields if n not in selects)
        if page_hidden != given_hidden:
            raise FetchFailed(self._account, "lineup form hidden fields differ")
        try:
            self._page.evaluate(DISABLE_FIELDS_JS, [LINEUP_FORM, frozen])
            for name, value in fields:
                if name in selects:
                    self._page.evaluate(SET_FIELD_JS, [LINEUP_FORM, name, value])
            outgoing = self._page.evaluate(FORM_DATA_JS, LINEUP_FORM)
        except PlaywrightError as exc:
            raise FetchFailed(self._account, f"lineup field: {_first_line(exc)}") from exc
        # What the browser would send must be exactly what was asked for: every
        # select requested, nothing else, no duplicates.
        if outgoing is None or sorted(map(tuple, outgoing)) != sorted(fields):
            raise FetchFailed(self._account, "lineup form does not match the request")

        def navigate() -> Any:
            with self._page.expect_navigation(wait_until="domcontentloaded") as nav:
                self._page.evaluate(SUBMIT_JS, LINEUP_FORM)
            return nav.value

        # The guard checks the POST against self._il_players: the ids just read.
        status, result = self._load(page_url, navigate)
        if status >= 400:
            raise FetchFailed(self._account, status)
        return result

    def expect_add_drop(self, league: str, add_id: str, drop_id: str | None) -> None:
        """Register the one add/drop ``validate_add`` passed, for the next
        ``submit_add_drop`` in ``league`` only: the guard lets out a POST of exactly
        this add and drop (``drop_id`` None: no drop), once per attempt, and
        nothing else under ``addplayer``. Which add and drop are allowed (a free
        agent, a player on the droppable list) is the caller's check."""
        ids = [league, add_id] + ([drop_id] if drop_id is not None else [])
        if not all(PLAYER_ID.fullmatch(i) for i in ids):
            raise ValueError(f"add/drop ids must be Yahoo ids: {ids}")
        if add_id == drop_id:
            raise ValueError(f"player {add_id} can't be both the add and the drop")
        if self._account not in self._rules.add_drop_accounts:
            raise ValueError(f"the {self._account} account never adds or drops")
        self._registered = AddDrop(league, add_id, drop_id)

    def submit_add_drop(
        self,
        league: str,
        team: str,
        verify_date: date | None,
        *,
        alert: Callable[[str, str, str], None],
    ) -> AddDropResult:
        """Save the registered add/drop on own team ``league``/``team``, and check it.

        Uses up the registration (``expect_add_drop``). Each attempt reads the add
        page fresh (``fetch_add_page``), refuses it unless ``add_form_problem`` finds
        nothing (the drop offered and droppable there), ticks the drop, checks the
        form would send exactly the recorded fields, and posts it with the guard
        armed for that one POST. Then the team page for ``verify_date`` (the day the
        add takes effect) is read again: the save holds only if it shows the add and
        not the drop. A save Yahoo did not keep is sent once more at most, unless
        Yahoo's answer to its POST led somewhere the guard stopped (a 307 / 308 that
        would send it again, a hop to a page it denies: ``BLOCKED_BY_GUARD``) or a hop
        found only afterwards (``UNSAFE_REDIRECT``): that one raises a ``guard:``
        alert, keeps the reason as the problem, and is never resent.

        ``alert(key, title, body)`` gets a ``roster:`` alert for every outcome after a
        POST: saved, not kept twice, or unconfirmed: any error once a POST has left
        (the retry's reads, a login or budget stop, the re-read) raises
        ``AddDropUnconfirmed`` after the alert. A refusal before any POST alerts
        nothing: the reason is in the result, and an error then is raised as it is.
        Pacing and the page budget hold for every load.
        """
        pair, self._registered = self._registered, None
        if pair is None or pair.league != league:
            raise ValueError(f"no add/drop registered for league {league}")
        if (league, team) not in self._own_teams:
            raise ValueError(f"{league}/{team} is not an own team")
        pages: list[tuple[str, PageResult]] = []
        posts = 0
        what = f"add {pair.add_id}"
        problem = "not sent"
        left = self._posts_left()  # POSTs let out before this save
        redirected = False

        def done(saved: bool, why: str | None) -> AddDropResult:
            return AddDropResult(saved, posts, why, tuple(pages))

        def key(outcome: str) -> str:
            return roster_key(pair, verify_date, outcome)

        def tell(key: str, title: str, body: str) -> None:
            """A failing alert sink must not hide the outcome from the caller."""
            try:
                alert(key, title, body)
            except Exception:
                log.exception("roster alert failed: %s", key)

        try:
            while posts < MAX_ADD_DROP_POSTS:
                page = self.fetch_add_page(league, pair.add_id)
                pages.append(("add_page", page))
                try:
                    form = parse_add_form(page.html)
                except ParseError as exc:
                    problem = f"could not read the add page: {exc}"
                    break
                refused = add_form_problem(form, league, team, pair)
                if refused is not None:
                    problem = refused
                    break
                what = _describe(form, pair)
                try:
                    response = self._post_add_drop(form, pair)
                except _NotSent as exc:
                    problem = str(exc)
                    break
                except FetchFailed as exc:  # it left: only the re-read can tell
                    response, problem = None, f"the add/drop POST failed: {exc}"
                    if self._refused_post_in_load or exc.status_or_reason in (
                        UNSAFE_REDIRECT,
                        BLOCKED_BY_GUARD,
                    ):
                        # Yahoo's answer led where the guard stopped it, or past it: say
                        # so now, and never send again.
                        redirected = True
                        tell(
                            f"guard:{self._account}",
                            "Add/drop POST redirected",
                            f"League {league}: Yahoo answered the add/drop POST ({what}) "
                            f"with a redirect the guard refused ({exc.status_or_reason}); "
                            "not sent again.",
                        )
                posts += 1
                if response is not None:
                    pages.append(("response", response))
                after = self.fetch(urls.team(league, team, verify_date))
                pages.append(("team", after))
                ids = roster_ids(after.html)
                if pair.add_id in ids and (pair.drop_id is None or pair.drop_id not in ids):
                    tell(
                        key("saved"),
                        "Roster changed",
                        f"League {league}: {what}.",
                    )
                    return done(True, None)
                if redirected:
                    break  # the redirect is the reason: no retry
                problem = f"Yahoo did not keep the add/drop ({what}) after {posts} tries"
        except Exception as exc:
            sent = self._posts_left() - left
            if not sent:
                raise  # nothing left the machine: an ordinary failure
            tell(
                key("unconfirmed"),
                "Add/drop not confirmed",
                f"League {league}: {what} was sent, but the save could not be checked "
                f"({exc}). Check the roster on Yahoo.",
            )
            raise AddDropUnconfirmed(league, pair, sent, str(exc), tuple(pages)) from exc
        if posts:
            tell(key("not-saved"), "Add/drop not saved", f"League {league}: {problem}.")
        return done(False, problem)

    def _posts_left(self) -> int:
        """POSTs that may have left: each is judged by the page's hop guard, then by the
        route hook, so one POST either let on is one gone."""
        return max(self._posts_out, self._posts_let_on)

    def _post_add_drop(self, form: AddForm, pair: AddDrop) -> PageResult:
        """Tick the drop and POST the add form, armed for exactly ``pair``.

        Raises ``_NotSent`` when nothing left the machine: the form in the page
        differs from the one parsed, or the guard refused the POST."""
        expected = sorted(
            [*form.hidden, *([(form.drop_field, pair.drop_id)] if pair.drop_id else [])]
        )
        try:
            outgoing = self._page.evaluate(SET_DROP_JS, [ADD_FORM, form.drop_field, pair.drop_id])
        except PlaywrightError as exc:
            raise _NotSent(f"add form: {_first_line(exc)}") from exc
        if outgoing is None or sorted(map(tuple, outgoing)) != expected:
            raise _NotSent("the add form in the page does not match the one read")

        def navigate() -> Any:
            with self._page.expect_navigation(wait_until="domcontentloaded") as nav:
                # After pacing: armed for this submit only.
                self._refused_post_in_load = False
                self._armed_add_drop = self._loading_add_drop = pair
                self._page.evaluate(SUBMIT_JS, ADD_FORM)
            return nav.value

        before = self._posts_left()
        try:
            _, result = self._load(urls.BASE + form.action, navigate)
        except FetchFailed as exc:
            if self._posts_left() == before:
                raise _NotSent(f"the guard refused the add/drop POST ({exc})") from exc
            raise
        finally:
            self._armed_add_drop = self._loading_add_drop = None
        return result
