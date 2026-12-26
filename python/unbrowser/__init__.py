"""unbrowser — Python client for the unbrowser binary.

`pip install pyunbrowser` ships the native binary inside the wheel for your
platform — there's nothing else to install. (PyPI distribution name is
`pyunbrowser` because PyPI's name moderation blocked `unbrowser`; the
import name is still `unbrowser` — same convention as `python-dateutil`.)

    from unbrowser import Client

    with Client() as ub:
        r = ub.navigate("https://news.ycombinator.com")
        for s in ub.query(".titleline > a")[:3]:
            print(s["text"], s["attrs"]["href"])

For the `extract` / auto-strategy command, watchdog-bounded `exec_scripts`,
the cookie handoff for bot-walled sites, and the BlockMap shape: see the
project README at https://github.com/protostatis/unbrowser.

Smart wrapper (minimal 3-tool progressive discovery): `SmartClient` adds
`search(query)` (Brave → DDG fallback), `navigate_auto(url, goal=)`
(open + bounded discover/cards + `escalation`/`micro_hint`/`next_tools`),
and `help(topic)` (grouped catalog). Runs as an MCP server via the
`unbrowser-smart` console script or `python -m unbrowser.smart_mcp`.
"""

from __future__ import annotations

import atexit
from collections import deque
import json
import os
import shutil
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus, urljoin, urlparse

__version__ = "0.0.21"

__all__ = ["Client", "UnbrowserError", "find_binary", "navigate", "__version__"]


class UnbrowserError(Exception):
    """Raised when the binary returns a JSON-RPC error or can't be spawned."""


def _validate_ca_bundle(ca_bundle: str | os.PathLike[str] | None) -> str | None:
    if ca_bundle is None:
        return None
    path = os.fspath(ca_bundle)
    if not isinstance(path, str) or not path.strip():
        raise ValueError("ca_bundle must be a non-empty file path")
    if not os.path.isfile(path):
        raise UnbrowserError(f"ca_bundle does not exist or is not a file: {path!r}")
    return path


def _validate_shim_mode(shim_mode: str | None) -> str | None:
    if shim_mode is None:
        return None
    normalized = shim_mode.lower()
    if normalized not in {"stable", "enhanced", "experimental"}:
        raise ValueError("shim_mode must be one of: stable, enhanced, experimental")
    return normalized


def find_binary() -> str:
    """Resolve the unbrowser binary path.

    Resolution order, most-explicit first:

      1. ``UNBROWSER_BIN`` env var (overrides everything; right escape hatch
         for testing a one-off build or vendored copy).
      2. Newest by mtime among: the bundled binary inside this package and
         local dev builds (``target/release`` / ``target/debug`` relative to
         a source checkout). End users with a wheel install only have the
         bundled binary; developers with a fresh ``cargo build`` get that
         instead of a months-old bundled one.
      3. ``unbrowser`` on ``$PATH`` (covers ``cargo install`` / ``brew install``
         users who didn't install the wheel).

    Raises UnbrowserError with a helpful message if none of the above resolve.
    """
    env = os.environ.get("UNBROWSER_BIN")
    if env:
        return _checked_binary(Path(env), "UNBROWSER_BIN")

    # Dev fallback before PATH: source checkouts commonly have the Python
    # package importable without an installed wheel, while PATH may contain the
    # pip-generated `unbrowser` console wrapper. Prefer the real local binary.
    # (python/unbrowser/__init__.py -> python/unbrowser -> python -> repo root).
    name = _binary_name()
    candidates: list[tuple[float, str, Path]] = []
    for source, path in (
        ("bundled binary", Path(__file__).parent / "_bin" / name),
        ("target/release/" + name, Path(__file__).resolve().parents[2] / "target" / "release" / name),
        ("target/debug/" + name, Path(__file__).resolve().parents[2] / "target" / "debug" / name),
    ):
        try:
            candidates.append((path.stat().st_mtime, source, path))
        except OSError:
            continue  # not present; single stat avoids is_file/stat TOCTOU
    if candidates:
        _, source, path = max(candidates, key=lambda c: c[0])
        return _checked_binary(path, source)

    on_path = shutil.which("unbrowser")
    if on_path:
        path_binary = Path(on_path)
        if not _looks_like_python_wrapper(path_binary):
            return _checked_binary(path_binary, "$PATH unbrowser")

    raise UnbrowserError(
        "Could not locate the unbrowser binary. Tried: $UNBROWSER_BIN, "
        "package-bundled binary, target/release|debug/unbrowser, $PATH. "
        "Install via `pip install pyunbrowser` (PyPI distribution; ships the binary), "
        "`cargo install unbrowser`, or `brew install unbrowser`."
    )


def _binary_name() -> str:
    return "unbrowser.exe" if sys.platform == "win32" else "unbrowser"


def _checked_binary(path: Path, source: str) -> str:
    if not path.is_file():
        raise UnbrowserError(f"{source} points to {str(path)!r}, which doesn't exist")
    if os.name != "nt" and not os.access(path, os.X_OK):
        raise UnbrowserError(
            f"{source} points to {str(path)!r}, which is not executable"
        )
    return str(path)


def _looks_like_python_wrapper(path: Path) -> bool:
    try:
        head = path.read_bytes()[:4096]
    except OSError:
        return False
    if b"unbrowser._cli" in head:
        return True
    first = head.splitlines()[0] if head else b""
    return first.startswith(b"#!") and b"python" in first.lower() and b"unbrowser" in head


class Client:
    """Synchronous JSON-RPC client for the unbrowser binary.

    One subprocess per Client. The session (cookies, last_url, last_body)
    persists across calls until close().
    """

    def __init__(
        self,
        binary: str | None = None,
        shim_mode: str | None = None,
        ca_bundle: str | os.PathLike[str] | None = None,
    ):
        shim_mode = _validate_shim_mode(shim_mode)
        ca_bundle_path = _validate_ca_bundle(ca_bundle)
        binary_path = binary or find_binary()
        self._ca_bundle = ca_bundle_path
        argv = [binary_path]
        if shim_mode is not None:
            argv.extend(["--shims", shim_mode])
        if ca_bundle_path is not None:
            argv.extend(["--ca-bundle", ca_bundle_path])
        try:
            self._proc = subprocess.Popen(
                argv,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
            )
        except OSError as e:
            raise UnbrowserError(
                f"failed to spawn unbrowser binary {binary_path!r}: {e}"
            ) from e
        self._stderr_tail: deque[str] = deque(maxlen=32)
        self._stderr_lock = threading.Lock()
        self._stderr_thread = threading.Thread(
            target=self._drain_stderr,
            name="unbrowser-stderr-drain",
            daemon=True,
        )
        self._stderr_thread.start()
        self._next_id = 0
        self._closed = False
        # Track the last successful navigate URL Python-side so make_absolute_url
        # can resolve relative hrefs without round-tripping to the binary. Updated
        # after every successful navigate / submit / click-with-follow.
        self._last_url: str | None = None
        # Belt-and-braces orphan prevention: if the interpreter exits before
        # __exit__ runs (unhandled exception, sys.exit, heredoc-wrapped
        # invocation killed mid-flight), atexit reaps the subprocess. The
        # binary's own watchdog bounds JS execution; this covers the
        # subprocess-lifecycle layer.
        atexit.register(self._reap)

    def _drain_stderr(self) -> None:
        pipe = self._proc.stderr
        if pipe is None:
            return
        try:
            for raw_line in pipe:
                line = raw_line.strip()
                if not line:
                    continue
                with self._stderr_lock:
                    self._stderr_tail.append(line)
        except (OSError, ValueError):
            pass
        finally:
            try:
                pipe.close()
            except (OSError, ValueError):
                pass

    def _format_exit_detail(self) -> str:
        try:
            self._proc.wait(timeout=0.5)
        except subprocess.TimeoutExpired:
            pass
        self._stderr_thread.join(timeout=0.5)
        with self._stderr_lock:
            lines = list(self._stderr_tail)
        # Prefer non-NDJSON error lines when present; otherwise include the last few lines.
        non_json = [ln for ln in lines if not (ln.startswith("{") and ln.endswith("}"))]
        snippet = "\n".join((non_json or lines)[-5:])
        rc = self._proc.poll()
        parts: list[str] = []
        if rc is not None:
            parts.append(f"exit status {rc}")
        if snippet:
            parts.append(snippet)
        return ": ".join(parts)

    # ---- core RPC --------------------------------------------------------

    def call(self, method: str, **params) -> Any:
        """Send one JSON-RPC request, return the result. Raises UnbrowserError on RPC error."""
        self._next_id += 1
        req = {"id": self._next_id, "method": method, "params": params}
        assert self._proc.stdin is not None and self._proc.stdout is not None
        try:
            self._proc.stdin.write(json.dumps(req) + "\n")
            self._proc.stdin.flush()
            line = self._proc.stdout.readline()
        except (BrokenPipeError, OSError) as e:
            detail = self._format_exit_detail()
            msg = f"binary closed pipe while calling {method}"
            if detail:
                msg = f"{msg} ({detail})"
            raise UnbrowserError(msg) from e
        if not line:
            detail = self._format_exit_detail()
            msg = f"binary closed stdout while waiting for {method}"
            if detail:
                msg = f"{msg} ({detail})"
            raise UnbrowserError(msg)
        resp = json.loads(line)
        if "error" in resp:
            raise UnbrowserError(f"{method}: {resp['error']}")
        return resp.get("result")

    # ---- typed wrappers (don't add behavior; just discoverability) -------

    def navigate(self, url: str, exec_scripts: bool = False) -> dict:
        r = self.call("navigate", url=url, exec_scripts=exec_scripts)
        if isinstance(r, dict) and r.get("url"):
            self._last_url = r["url"]
        return r

    def query(self, selector: str) -> list[dict]:
        return self.call("query", selector=selector)

    def query_debug(self, selector: str, limit: int = 10) -> dict:
        """Diagnose selector misses.

        Returns matched_count, sample matches, DOM summary counts, selector
        hints (top tags/classes/data attrs/ids), and hints such as
        selector_miss, thin_shell, or embedded_json. Use when query() returns
        [] and you need to distinguish a bad selector from an empty DOM.
        """
        return self.call("query_debug", selector=selector, limit=limit)

    def text(self, selector: str = "body") -> str | None:
        return self.call("text", selector=selector)

    def text_main(self) -> str | None:
        """textContent of the main content area (excludes header/nav/footer/aside)."""
        return self.call("text_main")

    def query_text(self, text: str, selector: str | None = None,
                   exact: bool = False, limit: int = 20) -> list[dict]:
        """Find elements by visible text content (chrome-stripped, deepest match).

        Use when CSS selectors are unstable (React-rendered pages) but the
        visible label is reliable, e.g. r.query_text('Sign in')[0].
        """
        params: dict = {"text": text, "exact": exact, "limit": limit}
        if selector is not None:
            params["selector"] = selector
        return self.call("query_text", **params)

    def click(self, ref: str) -> dict:
        r = self.call("click", ref=ref)
        # click on <a href> auto-follows and returns navigate-shape result;
        # update last_url so make_absolute_url stays accurate.
        if isinstance(r, dict) and r.get("url"):
            self._last_url = r["url"]
        return r

    def type(self, ref: str, text: str) -> dict:
        return self.call("type", ref=ref, text=text)

    def submit(self, ref: str) -> dict:
        r = self.call("submit", ref=ref)
        if isinstance(r, dict) and r.get("url"):
            self._last_url = r["url"]
        return r

    def search(self, query: str, engine: str = "ddg") -> dict:
        """Search via the named engine; return the navigate result.

        **Always prefer this over manually filling a search-engine form.**
        Search homepages (Bing especially) JS-inject their visible search
        input — the cheap path sees only a hidden form with no usable
        text input, so type/submit fail. This helper builds the search URL
        directly and bypasses that.

        Engines:
            ddg   — DuckDuckGo HTML (default; reliable, returns SSR'd results
                    that the cheap path can extract directly via query()).
            bing  — Bing search. Tracker links in results are auto-decoded
                    on click (the binary detects bing.com/ck/a?u=... URLs
                    and follows to the real destination).
            brave — Brave Search HTML via unbrowser. Prefer the SmartClient
                    wrapper (``from unbrowser.smart import SmartClient``) for
                    a parsed ``[{title,url,snippet}]`` result; this base
                    method returns the raw navigate result for brave as well.

        Google is intentionally NOT supported via the cheap path — Google's
        search page returns ~no useful HTML without JS, so it would silently
        fail. Use the cookie-handoff escalation path or one of the supported
        engines instead.

        Use after navigate(), or as the first call: it kicks off its own
        navigate. The returned dict is the same shape as Client.navigate.
        """
        if engine == "ddg":
            url = "https://duckduckgo.com/html/?q=" + quote_plus(query)
        elif engine == "bing":
            url = "https://www.bing.com/search?q=" + quote_plus(query)
        elif engine == "brave":
            url = "https://search.brave.com/search?q=" + quote_plus(query) + "&source=web"
        else:
            raise UnbrowserError(
                f"unknown search engine '{engine}'. Supported: ddg, bing, brave. "
                "Google is intentionally unsupported via the cheap path."
            )
        return self.navigate(url)

    def make_absolute_url(self, href: str) -> str:
        """Resolve a relative href against the current page URL.

        Use after navigate to expand `<a href="/foo">` or `href="../bar"`
        into a full URL. If `href` is already absolute (has scheme + host),
        it's returned unchanged — preventing the double-prefix class of bug
        you get from naive ``current_url + href`` concatenation.

        Raises UnbrowserError if no page has been navigated yet.
        """
        if not href:
            raise UnbrowserError("empty href")
        parsed = urlparse(href)
        if parsed.scheme and parsed.netloc:
            return href
        if not self._last_url:
            raise UnbrowserError("no current page — call navigate first")
        return urljoin(self._last_url, href)

    def blockmap(self) -> dict:
        return self.call("blockmap")

    def extract_table(self, selector: str) -> dict | None:
        """Pull a <table> into {headers, rows, row_count}.

        Headers come from <thead><th>...</th></thead> if present, else from
        the first <tr>'s <th> cells. Each subsequent <tr>'s <td> cells
        become a row dict keyed by header (or 'col_N' if no header for that
        column). Returns None if the selector matches nothing.

        Right tool for pricing tables, specs tables, finance listings —
        anything <table>-shaped. Saves writing the per-cell mapping eval.
        """
        return self.call("extract_table", selector=selector)

    def table_to_json(self, selector: str = "table") -> dict | None:
        """Alias for extract_table with a first-table default."""
        return self.call("table_to_json", selector=selector)

    def extract_list(self, item_selector: str, fields: dict,
                     limit: int = 1000) -> list[dict]:
        """Pull a repeated card pattern into [{...}, {...}].

        `item_selector` matches each card; `fields` maps field name -> spec.
        Field spec shapes:
            "css selector"            -> textContent of first match
            "css selector @attr"      -> attribute value of first match
            ("css selector", "@attr") -> same, tuple form

        If a sub-selector returns null, the field value is null. Right tool
        for HN-style lists, search results, product grids — collapses per-
        site eval boilerplate to one call.

        Example:
            ub.extract_list("tr.athing", {
                "title": ".titleline > a",
                "url": ".titleline > a @href",
                "rank": ".rank",
            })
        """
        return self.call("extract_list", item_selector=item_selector,
                         fields=fields, limit=limit)

    def extract(self, strategy: str | None = None) -> dict:
        """Auto-strategy structured-data extraction.

        Tries JSON-LD → __NEXT_DATA__ → Nuxt → OpenGraph/meta → microdata →
        text_main fallback, returns the highest-confidence hit as
        {strategy, confidence, data, tried}. Pass strategy='json_ld' (etc.)
        to force a specific extractor.
        """
        if strategy is None:
            return self.call("extract")
        return self.call("extract", strategy=strategy)

    def settle(self, max_ms: int = 2000, max_iters: int = 50) -> dict:
        """Drain the JS event loop: microtasks + setTimeout/setInterval.

        Returns when queue empty, max_ms elapses, or max_iters hit. Result:
        {iters, elapsed_ms, microtasks_run, timers_fired, pending_timers,
         pending_microtasks, timed_out}.
        """
        return self.call("settle", max_ms=max_ms, max_iters=max_iters)

    def body(self) -> str:
        return self.call("body")

    def eval(self, code: str) -> Any:
        """Run arbitrary JS in the session.

        Returns the JS expression's result already JSON-decoded into a Python
        value (dict / list / str / int / float / bool / None). DO NOT call
        json.loads() on the return value — the wrapper already did. The Rust
        side runs JSON.stringify on the JS value, the JSON-RPC framing parses
        it once, and the result is the Python equivalent.

        Errors surface the real JS exception name + message
        (`TypeError: cannot read property 'foo' of null` etc.) so iteration
        is fast.
        """
        return self.call("eval", code=code)

    def cookies_set(self, cookies: list[dict], url: str | None = None) -> dict:
        if url is None:
            return self.call("cookies_set", cookies=cookies)
        return self.call("cookies_set", cookies=cookies, url=url)

    def cookies_get(self) -> list[dict]:
        return self.call("cookies_get")

    def cookies_clear(self) -> dict:
        return self.call("cookies_clear")

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self.call("close")
        except (UnbrowserError, BrokenPipeError, OSError):
            pass
        self._reap()

    def _close_pipes(self) -> None:
        for pipe in (self._proc.stdin, self._proc.stdout, self._proc.stderr):
            if pipe is not None and not pipe.closed:
                try:
                    pipe.close()
                except (BrokenPipeError, OSError):
                    pass

    def _reap(self) -> None:
        # Idempotent: stdin EOF first (binary's reader returns None and the
        # RPC loop exits cleanly), then escalate via terminate → kill if it
        # doesn't respond. Always wait() and close pipes so we don't leave a
        # zombie or trigger GC BrokenPipeError warnings.
        if self._proc.poll() is not None:
            self._close_pipes()
            return
        try:
            if self._proc.stdin and not self._proc.stdin.closed:
                self._proc.stdin.close()
        except (BrokenPipeError, OSError):
            pass
        try:
            self._proc.wait(timeout=2)
            self._close_pipes()
            return
        except subprocess.TimeoutExpired:
            pass
        self._proc.terminate()
        try:
            self._proc.wait(timeout=2)
            self._close_pipes()
            return
        except subprocess.TimeoutExpired:
            pass
        self._proc.kill()
        try:
            self._proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass
        self._close_pipes()

    # ---- context manager -------------------------------------------------

    def __enter__(self) -> "Client":
        return self

    def __exit__(self, *exc) -> None:
        self.close()


def navigate(
    url: str,
    exec_scripts: bool = False,
    shim_mode: str | None = None,
    ca_bundle: str | os.PathLike[str] | None = None,
) -> dict:
    """Fetch one URL and return the navigate result, then close immediately.

    Args:
        url: Absolute URL to navigate to.
        exec_scripts: Run page scripts before returning. Defaults to False.
        shim_mode: Optional runtime shim mode passed to Client: "stable",
            "enhanced", or "experimental". None uses the binary default.
        ca_bundle: Optional path to a custom CA certificate bundle (PEM or DER).
            Overrides system roots while keeping TLS verification enabled.
    """
    with Client(shim_mode=shim_mode, ca_bundle=ca_bundle) as ub:
        return ub.navigate(url, exec_scripts=exec_scripts)


# Lazy re-export of SmartClient (guard against circular import: smart.py imports
# Client/UnbrowserError from this module, so the import has to come last).
try:  # pragma: no cover - import guard
    from .smart import SmartClient as SmartClient

    __all__ = [
        "Client",
        "UnbrowserError",
        "SmartClient",
        "find_binary",
        "navigate",
        "__version__",
    ]
except ImportError:  # pragma: no cover - smart.py missing (source checkout/old wheel)
    pass
