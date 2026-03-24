#!/usr/bin/env python3
"""
Authenticated RSS Feed Proxy
=============================
Logs in to one or more password-protected websites, fetches their RSS feeds
using the resulting session cookies, and serves each feed as a local HTTP
endpoint that any RSS reader can subscribe to.

Usage:
    python3 rss_proxy.py [path/to/config.toml]

    Default config path: rss_proxy.toml in the same directory as this script.

Feed URLs follow the pattern:
    http://<host>:<port>/<site-name>/feed/<feed-name>

An index of all configured feeds is available at:
    http://<host>:<port>/

Sites are matched to feeds by hostname of site_root. If no site matches a
feed URL, the feed is fetched unauthenticated.

The config file is watched for changes. When a change is detected, the config
is reloaded and all feeds are immediately re-fetched.
"""

import sys
import time
import logging
import threading
import urllib.request
import urllib.parse
import urllib.error
import http.cookiejar
import socket
from http.server import HTTPServer, BaseHTTPRequestHandler
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import urlparse
from xml.etree import ElementTree as ET

try:
    import tomllib                      # stdlib from Python 3.11+
except ModuleNotFoundError:
    import tomli as tomllib             # backport for Python 3.10 and earlier

# ── Logging ──────────────────────────────────────────────────────────────────

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("rss-proxy")

# ── Constants ─────────────────────────────────────────────────────────────────

DEFAULT_USER_AGENT = "rss-proxy/1.0"
UNAUTH_SITE_NAME   = "unauthenticated"   # virtual site name for unmatched feeds

# ── Config ────────────────────────────────────────────────────────────────────

SCRIPT_DIR   = Path(__file__).parent
DEFAULT_CONF = SCRIPT_DIR / "rss_proxy.toml"

_config: dict        = {}
_config_lock         = threading.Lock()
_config_mtime: float = 0.0


def _get_config() -> dict:
    with _config_lock:
        return _config.copy()


def _set_config(cfg: dict) -> None:
    global _config
    with _config_lock:
        _config = cfg


def _validate_config(cfg: dict, path: Path) -> dict:
    """Validate and normalise a loaded config dict. Raises SystemExit on error."""

    # Normalise server defaults once
    server = cfg.setdefault("server", {})
    server.setdefault("port",              8085)
    server.setdefault("refresh_interval",  300)
    server.setdefault("sort_newest_first", True)

    # Normalise top-level lists
    cfg.setdefault("sites", [])
    cfg.setdefault("feeds", [])

    site_names = set()
    for i, site in enumerate(cfg["sites"]):
        label = site.get("name", f"#{i+1}")
        for key in ("name", "site_root", "login_url", "username", "password"):
            if key not in site:
                sys.exit(f"Site '{label}' is missing required key '{key}'.")
        if site["name"] in site_names:
            sys.exit(f"Duplicate site name: '{site['name']}'")
        if "YOUR_" in site.get("username", "YOUR_"):
            sys.exit(f"No credentials set for site '{site['name']}' in {path}.")
        site_names.add(site["name"])
        # Normalise optional site fields
        site.setdefault("login_type", "wordpress")
        site.setdefault("user_agent", DEFAULT_USER_AGENT)

    feed_names = set()
    for i, feed in enumerate(cfg["feeds"]):
        label = feed.get("name", f"#{i+1}")
        for key in ("name", "url"):
            if key not in feed:
                sys.exit(f"Feed '{label}' is missing required key '{key}'.")
        if feed["name"] in feed_names:
            sys.exit(f"Duplicate feed name: '{feed['name']}'")
        feed_names.add(feed["name"])

    if not cfg["feeds"]:
        sys.exit("No [[feeds]] entries found in config.")

    return cfg


def load_config(path: Path) -> dict:
    if not path.exists():
        sys.exit(f"Config file not found: {path}")
    with open(path, "rb") as f:
        cfg = tomllib.load(f)
    return _validate_config(cfg, path)


def _site_for_url(cfg: dict, url: str) -> dict | None:
    """Return the site whose site_root hostname matches the given feed URL, or None."""
    feed_host = urlparse(url).netloc
    for site in cfg["sites"]:
        if urlparse(site["site_root"]).netloc == feed_host:
            return site
    return None


def _feed_url(ip: str, port: int, site_name: str, feed_name: str) -> str:
    return f"http://{ip}:{port}/{site_name}/feed/{feed_name}"


# ── Feed cache ────────────────────────────────────────────────────────────────
# Keyed by feed_name (unique across all sites)

_cache: dict[str, bytes] = {}
_cache_lock = threading.Lock()


def _get_cached(name: str) -> bytes | None:
    with _cache_lock:
        return _cache.get(name)


def _set_cached(name: str, data: bytes) -> None:
    with _cache_lock:
        _cache[name] = data


def _clear_stale_cache(feed_names: set[str]) -> None:
    with _cache_lock:
        stale = [k for k in _cache if k not in feed_names]
        for k in stale:
            log.info("Removing stale cache entry: '%s'", k)
            del _cache[k]


# ── Authentication & fetching ─────────────────────────────────────────────────

def _make_opener() -> urllib.request.OpenerDirector:
    jar = http.cookiejar.CookieJar()
    return urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))


def _login(opener: urllib.request.OpenerDirector, site: dict) -> bool:
    """POST credentials to the site's login_url. Returns True on success."""
    login_url  = site["login_url"]
    user_agent = site["user_agent"]
    payload = urllib.parse.urlencode({
        "log":              site["username"],
        "pwd":              site["password"],
        "wp-submit":        "Log in",
        "user-cookie":      "1",
        "fusion_login_box": "true",
        "_wp_http_referer": "/member-login/",
        "redirect_to":      site["site_root"],
    }).encode()

    req = urllib.request.Request(login_url, data=payload, method="POST")
    req.add_header("User-Agent", user_agent)
    req.add_header("Content-Type", "application/x-www-form-urlencoded")
    req.add_header("Referer", login_url)

    try:
        resp  = opener.open(req, timeout=20)
        resp.read()
        final = resp.geturl()
        if "member-login" in final:
            log.error("[%s] Login failed — redirected back to login page. Check credentials.",
                      site["name"])
            return False
        log.info("[%s] Login OK (landed at %s)", site["name"], final)
        return True
    except urllib.error.URLError as e:
        log.error("[%s] Login request failed: %s", site["name"], e)
        return False


def _fetch_raw(opener: urllib.request.OpenerDirector, url: str,
               user_agent: str = DEFAULT_USER_AGENT) -> bytes | None:
    req = urllib.request.Request(url)
    req.add_header("User-Agent", user_agent)
    try:
        return opener.open(req, timeout=20).read()
    except urllib.error.URLError as e:
        log.error("Fetch failed for %s: %s", url, e)
        return None


def _sort_items(xml_bytes: bytes) -> bytes:
    namespaces = {
        "content": "http://purl.org/rss/1.0/modules/content/",
        "wfw":     "http://wellformedweb.org/CommentAPI/",
        "dc":      "http://purl.org/dc/elements/1.1/",
        "atom":    "http://www.w3.org/2005/Atom",
    }
    for prefix, uri in namespaces.items():
        ET.register_namespace(prefix, uri)

    try:
        root    = ET.fromstring(xml_bytes)
        channel = root.find("channel")
        if channel is None:
            return xml_bytes

        items = channel.findall("item")
        if not items:
            log.warning("Feed returned 0 items — authentication may have failed.")
            return xml_bytes

        def pub_key(item: ET.Element) -> float:
            try:
                return parsedate_to_datetime(item.findtext("pubDate", "")).timestamp()
            except Exception:
                return 0.0

        items.sort(key=pub_key, reverse=True)
        for item in items:
            channel.remove(item)
        for item in items:
            channel.append(item)

        return ET.tostring(root, encoding="utf-8", xml_declaration=True)
    except ET.ParseError as e:
        log.error("XML parse error: %s", e)
        return xml_bytes


# ── Refresh logic ─────────────────────────────────────────────────────────────

_refresh_event = threading.Event()


def _do_refresh(cfg: dict) -> None:
    """Fetch all feeds, using per-site auth where a matching site exists."""
    sort_newest = cfg["server"]["sort_newest_first"]
    feeds       = cfg["feeds"]

    _clear_stale_cache({f["name"] for f in feeds})

    # One authenticated opener per site, created lazily
    openers: dict[str, urllib.request.OpenerDirector | None] = {}

    def _opener_for_site(site: dict) -> urllib.request.OpenerDirector | None:
        key = site["name"]
        if key not in openers:
            opener = _make_opener()
            openers[key] = opener if _login(opener, site) else None
        return openers[key]

    for feed in feeds:
        name = feed["name"]
        url  = feed["url"]
        site = _site_for_url(cfg, url)

        if site:
            opener = _opener_for_site(site)
            if opener is None:
                log.warning("Skipping '%s' — login failed for site '%s'.", name, site["name"])
                continue
            user_agent = site["user_agent"]
        else:
            log.info("No site match for '%s' — fetching unauthenticated.", name)
            opener     = _make_opener()
            user_agent = DEFAULT_USER_AGENT

        raw = _fetch_raw(opener, url, user_agent)
        if raw:
            data = _sort_items(raw) if sort_newest else raw
            _set_cached(name, data)
            log.info("Cached '%s' (%d bytes)", name, len(data))
        else:
            log.warning("No data for '%s'; keeping previous cache.", name)


def _refresh_loop(conf_path: Path) -> None:
    while True:
        cfg      = _get_config()
        interval = cfg["server"]["refresh_interval"]
        log.info("Refreshing %d feed(s) …", len(cfg["feeds"]))
        _do_refresh(cfg)
        _refresh_event.wait(timeout=interval)
        _refresh_event.clear()


def _watch_config(conf_path: Path) -> None:
    """Poll config file mtime every 5s; reload and trigger refresh on change."""
    global _config_mtime

    while True:
        time.sleep(5)
        try:
            mtime = conf_path.stat().st_mtime
        except OSError:
            continue

        if mtime != _config_mtime:
            log.info("Config file changed — reloading …")
            try:
                cfg = load_config(conf_path)
                _set_config(cfg)
                _config_mtime = mtime
                log.info("Config reloaded: %d site(s), %d feed(s).",
                         len(cfg["sites"]), len(cfg["feeds"]))
                _refresh_event.set()
            except SystemExit as e:
                log.error("Config reload failed (keeping previous config): %s", e)


# ── HTTP handler ──────────────────────────────────────────────────────────────

class FeedHandler(BaseHTTPRequestHandler):

    port: int = 8085

    def do_GET(self):
        path = self.path.rstrip("/")

        if path in ("", "/"):
            self._serve_index()
            return

        # /<site>/feed/<feed>
        parts = path.split("/")    # ['', '<site>', 'feed', '<feed>']
        if len(parts) == 4 and parts[2] == "feed":
            site_name, feed_name = parts[1], parts[3]
            payload = _get_cached(feed_name)
            cfg     = _get_config()
            known   = (
                any(f["name"] == feed_name for f in cfg["feeds"]) and
                (site_name == UNAUTH_SITE_NAME or
                 any(s["name"] == site_name for s in cfg["sites"]))
            )

            if payload is None and known:
                self._text(503, b"Feed not yet fetched. Try again in a moment.")
                return
            if payload is None:
                self._text(404,
                    f"Unknown feed '{site_name}/feed/{feed_name}'. See / for list.".encode())
                return

            self.send_response(200)
            self.send_header("Content-Type", "application/rss+xml; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return

        self._text(404, b"Not found. See / for available feeds.")

    def _serve_index(self):
        cfg  = _get_config()
        ip   = _local_ip()
        port = self.port

        def feed_row(feed_name: str, url: str) -> bytes:
            return (
                f'<tr>'
                f'<td>{feed_name}</td>'
                f'<td><a href="{url}">{url}</a></td>'
                f'</tr>'
            ).encode()

        rows = []
        for site in cfg["sites"]:
            site_feeds = [f for f in cfg["feeds"]
                          if _site_for_url(cfg, f["url"]) == site]
            if not site_feeds:
                continue
            rows.append(f'<tr><th colspan="2">{site["name"]}</th></tr>'.encode())
            for feed in site_feeds:
                rows.append(feed_row(feed["name"],
                                     _feed_url(ip, port, site["name"], feed["name"])))

        unauth = [f for f in cfg["feeds"] if _site_for_url(cfg, f["url"]) is None]
        if unauth:
            rows.append(b'<tr><th colspan="2">unauthenticated</th></tr>')
            for feed in unauth:
                rows.append(feed_row(feed["name"],
                                     _feed_url(ip, port, UNAUTH_SITE_NAME, feed["name"])))

        rows_html = b"\n".join(rows)
        body = (
            b"<html><head><style>"
            b"body{font-family:sans-serif;max-width:800px;margin:2em auto;padding:0 1em}"
            b"h1{font-size:1.4em}table{width:100%;border-collapse:collapse;margin-top:1em}"
            b"th{text-align:left;background:#f0f0f0;padding:0.5em;font-size:0.9em}"
            b"td{padding:0.4em 0.5em;border-bottom:1px solid #eee;font-size:0.9em}"
            b"td a{color:#0066cc;word-break:break-all}"
            b"footer{margin-top:2em;font-size:0.75em;color:#999}"
            b"</style></head><body>"
            b"<h1>RSS Feed Proxy</h1>"
            b"<table>" + rows_html + b"</table>"
            b"<footer>Created by <a href='https://claude.ai'>Claude Sonnet 4.6</a> "
            b"&mdash; <a href='https://www.anthropic.com'>Anthropic</a></footer>"
            b"</body></html>"
        )
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _text(self, code: int, body: bytes):
        self.send_response(code)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        log.debug("HTTP %s", fmt % args)


# ── Helpers ───────────────────────────────────────────────────────────────────

def _local_ip() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except Exception:
        return "127.0.0.1"
    finally:
        s.close()


# ── Entry point ───────────────────────────────────────────────────────────────

def main():
    global _config_mtime

    conf_path = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_CONF
    cfg       = load_config(conf_path)
    _set_config(cfg)
    _config_mtime = conf_path.stat().st_mtime

    port = cfg["server"]["port"]
    FeedHandler.port = port

    threading.Thread(target=_refresh_loop, args=(conf_path,), daemon=True).start()
    threading.Thread(target=_watch_config, args=(conf_path,), daemon=True).start()

    time.sleep(2)

    ip     = _local_ip()
    server = HTTPServer(("0.0.0.0", port), FeedHandler)

    log.info("=" * 60)
    log.info("RSS Feed Proxy running — %d feed(s)", len(cfg["feeds"]))
    log.info("")
    for feed in cfg["feeds"]:
        site      = _site_for_url(cfg, feed["url"])
        site_name = site["name"] if site else UNAUTH_SITE_NAME
        url       = _feed_url(ip, port, site_name, feed["name"])
        log.info("  %s", url)
    log.info("")
    log.info("  Index : http://%s:%d/", ip, port)
    log.info("  Refresh every %ds  |  Ctrl-C to stop", cfg["server"]["refresh_interval"])
    log.info("=" * 60)

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log.info("Stopped.")


if __name__ == "__main__":
    main()
