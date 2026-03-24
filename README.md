# RSS Feed Proxy

A lightweight local proxy that authenticates to password-protected websites
and serves their RSS feeds to any RSS reader on your network.

Built to solve a specific problem: WordPress/bbPress membership sites that
protect their forum feeds behind a login wall. The proxy logs in on your
behalf, fetches the feeds using the resulting session cookie, and re-serves
them as plain HTTP endpoints that any RSS reader can subscribe to.

---

## Features

- Authenticates to one or more password-protected sites (WordPress/Avada theme login supported)
- Serves feeds to any RSS reader on your local network — Mac, iPhone, iPad
- Automatically matches feeds to sites by hostname; no explicit association needed
- Sorts feed items newest-first (bbPress returns oldest-first by default)
- Re-fetches all feeds in the background on a configurable interval
- Watches the config file for changes and reloads live — no restart needed
- Index page at `/` lists all feeds with clickable, copy-paste-ready URLs
- Public feeds (no matching site) are fetched unauthenticated as a fallback
- Honest `User-Agent: rss-proxy/1.0` by default; overridable per site

---

## Requirements

- Python 3.11+ (for `tomllib`; 3.9+ works with the `tomli` backport)
- [uv](https://github.com/astral-sh/uv) (recommended) or pip

On macOS with Homebrew:

```bash
brew install uv
```

---

## Installation

```bash
git clone <your-repo>   # or just copy the files into a folder
cd rss_proxy
uv sync                 # installs dependencies and sets up the venv
```

---

## Configuration

Copy `rss_proxy.toml` and edit it. The file has three sections:

### `[server]`

```toml
[server]
port              = 8085    # local port to serve feeds on
refresh_interval  = 300     # seconds between background re-fetches
sort_newest_first = true    # sort feed items by pubDate descending
```

### `[[sites]]`

One block per website to authenticate against. Sites are matched to feeds
automatically by comparing hostnames — any feed whose URL shares a hostname
with `site_root` will be fetched using that site's credentials.

```toml
[[sites]]
name       = "my-site"
site_root  = "https://example.com/"
login_url  = "https://example.com/backend/"
login_type = "wordpress"
username   = "your-username"
password   = "your-password"

# Optional — override the default User-Agent for this site only:
# user_agent = "Mozilla/5.0 ..."
```

| Key | Required | Description |
|-----|----------|-------------|
| `name` | ✓ | Identifier used in feed URLs and log output |
| `site_root` | ✓ | Base URL of the site; used for hostname matching |
| `login_url` | ✓ | URL that credentials are POSTed to |
| `login_type` | | Reserved; currently only `wordpress` is supported |
| `username` | ✓ | Login username |
| `password` | ✓ | Login password (see [Security](#security)) |
| `user_agent` | | Overrides `rss-proxy/1.0` for this site |

### `[[feeds]]`

One block per RSS feed to proxy. No need to specify which site a feed belongs
to — the proxy works it out from the URL hostname.

```toml
[[feeds]]
name = "some-topic"
url  = "https://example.com/forums/topic/some-topic/feed/"
```

Feeds whose hostname doesn't match any configured site are fetched
unauthenticated.

---

## Running

### Manually

```bash
uv run rss_proxy.py
```

On startup the proxy logs the full URL for each feed:

```
14:00:01  INFO  ============================================================
14:00:01  INFO  RSS Feed Proxy running — 2 feed(s)
14:00:01  INFO
14:00:01  INFO    http://192.168.1.65:8085/my-site/feed/some-topic
14:00:01  INFO    http://192.168.1.65:8085/my-site/feed/another-topic
14:00:01  INFO
14:00:01  INFO    Index : http://192.168.1.65:8085/
14:00:01  INFO    Refresh every 300s  |  Ctrl-C to stop
14:00:01  INFO  ============================================================
```

Copy any of these URLs into your RSS reader to subscribe.

The index page at `http://<ip>:8085/`
(or `http://localhost:8085/`)
lists all feeds as a table with clickable links.

### As a background service (macOS launchd) (UNTESTED)

Copy `com.user.rss-feed-proxy.plist` to `~/Library/LaunchAgents/`, edit the
script path inside it, then:

```bash
launchctl load ~/Library/LaunchAgents/com.user.rss-feed-proxy.plist
```

The proxy will start automatically at login and restart if it crashes. Logs
are written to `/tmp/rss-feed-proxy.log`.

To stop it:

```bash
launchctl unload ~/Library/LaunchAgents/com.user.rss-feed-proxy.plist
```

---

## Subscribing from an RSS reader

**Mac (NetNewsWire, etc.):**
Subscribe to `http://localhost:8085/<site>/feed/<feed>`

**iPhone / iPad (same WiFi network):**
Subscribe to `http://192.168.x.x:8085/<site>/feed/<feed>`
Use your Mac's actual LAN IP — shown in the startup log and on the index page.

> **Note:** RSS readers that sync to a cloud backend (Feedly, etc.) may not
> support `localhost` URLs. Use the LAN IP, or a reader that supports local
> feeds such as **NetNewsWire**.

---

## Security

Credentials are stored in plaintext in `rss_proxy.toml`. Restrict access to
the file:

```bash
chmod 600 rss_proxy.toml
```

The proxy serves feeds over plain HTTP on your local network only — it does
not expose anything to the internet. Do not run it on a publicly accessible
host without adding authentication.

---

## Live config reload

The proxy watches `rss_proxy.toml` for changes. When you save the file — to
add a feed, change credentials, or adjust settings — the proxy reloads the
config and immediately re-fetches all feeds. No restart needed. Invalid config
is rejected with an error log entry and the previous config is kept running.

---

## Limitations

- Currently supports WordPress form-based login only (including Avada theme
  variants). Other login schemes would require extending `_login()` in the
  script and a new `login_type` value in the config.
- bbPress feeds return a fixed number of items set site-wide by the admin.
  The proxy sorts what it receives but cannot fetch more items than the feed
  provides.
- Feeds are served over HTTP, not HTTPS. Suitable for local network use only.

---

## Project structure

```
rss_proxy.py                   Main script
rss_proxy.toml                 Configuration file
pyproject.toml                 Python project/dependency metadata
com.user.rss-feed-proxy.plist  macOS launchd service definition
README.md                      This file
```

---

*Created by [Claude Sonnet 4.6](https://claude.ai) — [Anthropic](https://www.anthropic.com)*
