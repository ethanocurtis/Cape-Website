#!/usr/bin/env python3
"""Daily refresh for the Minecraft Cape Tracker.

Standard library only. Each run:
  * fast-forwards the checkout to GitHub main (GIT_PULL=1, the default), so
    cape data pushed there goes live without touching the Pi,
  * reads the Minecraft.net news RSS feed and flags articles that mention capes,
  * reads the Minecraft Wiki "Cape" release table and reports capes that
    site/data/capes.json does not track yet,
  * caches every tracked cape texture from textures.minecraft.net, plus a
    front-face image of each cape (textures/<hash>-front.png) for alert emails,
  * writes site/data/status.json, which the page uses for "last checked",
    the news list and new-cape banners.

Whether a cape is open, upcoming or closed is worked out in the browser from
the dates in capes.json, so the page stays correct between runs.

Usage:
  python3 update.py            # run once
  python3 update.py --loop     # run now, then every day at UPDATE_TIME (default 05:00) in TZ
"""

import argparse
import datetime as dt
import html
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zlib
from email.utils import parsedate_to_datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SITE = os.environ.get("SITE_DIR", os.path.join(ROOT, "site"))
CAPES_JSON = os.path.join(SITE, "data", "capes.json")
STATUS_JSON = os.path.join(SITE, "data", "status.json")
TEXTURE_DIR = os.path.join(SITE, "textures")

# The wiki asks bots to identify themselves; minecraft.net only answers browser-like agents.
BOT_UA = "MinecraftCapeTracker/1.0 (https://github.com/ethanocurtis/cape-website)"
BROWSER_UA = "Mozilla/5.0 (X11; Linux aarch64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Safari/537.36"
RSS_URL = "https://www.minecraft.net/en-us/feeds/community-content/rss"
WIKI_API = "https://minecraft.wiki/api.php"
TEXTURE_URL = "https://textures.minecraft.net/texture/"
CAPE_WORDS = re.compile(r"\bcapes?\b", re.I)


def log(msg):
    print(f"[{dt.datetime.now().isoformat(timespec='seconds')}] {msg}", flush=True)


def fetch(url, timeout=30):
    ua = BROWSER_UA if urllib.parse.urlparse(url).hostname.endswith("minecraft.net") else BOT_UA
    req = urllib.request.Request(url, headers={"User-Agent": ua})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def wiki_wikitext(page):
    q = urllib.parse.urlencode({
        "action": "parse", "page": page, "prop": "wikitext",
        "format": "json", "formatversion": "2", "redirects": "1",
    })
    data = json.loads(fetch(f"{WIKI_API}?{q}"))
    return data["parse"]["wikitext"]


def atomic_write(path, data):
    tmp = path + ".tmp"
    mode = "wb" if isinstance(data, bytes) else "w"
    with open(tmp, mode) as f:
        f.write(data)
    os.replace(tmp, path)


# ---------------------------------------------------------------- news

def check_news(errors):
    try:
        root = ET.fromstring(fetch(RSS_URL))
    except Exception as e:  # noqa: BLE001
        errors.append(f"news feed: {e}")
        return []
    items = []
    for it in root.iter("item"):
        link = it.find("{http://www.w3.org/2005/Atom}link")
        url = link.get("href") if link is not None else (it.findtext("link") or "")
        title = html.unescape((it.findtext("title") or "").strip())
        try:
            date = parsedate_to_datetime(it.findtext("pubDate")).astimezone(dt.timezone.utc).isoformat()
        except Exception:  # noqa: BLE001
            date = None
        mentions = bool(CAPE_WORDS.search(title))
        if not mentions and url:
            try:
                body = fetch(url).decode("utf-8", "replace")
                body = re.sub(r"<(script|style|nav|header|footer)\b.*?</\1>", " ", body, flags=re.S | re.I)
                mentions = bool(CAPE_WORDS.search(re.sub(r"<[^>]+>", " ", body)))
            except Exception as e:  # noqa: BLE001
                errors.append(f"article {url}: {e}")
        items.append({"title": title, "url": url, "date": date, "mentionsCape": mentions})
    log(f"news: {len(items)} articles, {sum(i['mentionsCape'] for i in items)} mention capes")
    return items


# ---------------------------------------------------------------- wiki

def norm(name):
    return re.sub(r"[^a-z0-9]", "", name.lower().replace("the ", "").replace("cape", ""))


def check_wiki(catalog, errors):
    """Return capes from the wiki's release table that capes.json doesn't track."""
    try:
        text = wiki_wikitext("Cape")
    except Exception as e:  # noqa: BLE001
        errors.append(f"wiki Cape page: {e}")
        return [], None

    table = text.split("=== Cape release history ===", 1)[-1].split("|}", 1)[0]
    rows = []
    for row in table.split("\n|-")[1:]:
        m = re.search(r"\{\{PersonaLink\|([^}]*)\}\}", row)
        if not m:
            continue
        parts = [p for p in m.group(1).split("|") if p]
        name = parts[-1] if len(parts) > 1 else parts[0]
        link = next((p[5:] for p in parts if p.startswith("link=")), name)
        rows.append({"name": name.strip(), "page": link.strip()})

    capes = catalog["capes"]
    tracked = {norm(n) for n in catalog.get("reviewedWikiCapes", [])}
    for c in capes:
        for n in c["names"].values():
            tracked.add(norm(n))
        if c.get("wiki"):
            tracked.add(norm(c["wiki"].replace("_", " ")))

    new = [
        {"name": r["name"], "url": "https://minecraft.wiki/w/" + urllib.parse.quote(r["page"].replace(" ", "_"))}
        for r in rows
        if norm(r["name"]) not in tracked
    ]
    log(f"wiki: {len(rows)} capes in release table, {len(new)} not reviewed yet")
    return new, len(rows)


# ---------------------------------------------------------------- textures

PNG_SIG = b"\x89PNG\r\n\x1a\n"
FRONT_SCALE = 12  # the 10x16 front face becomes 120x192


def png_decode(data):
    """Decode an 8-bit, non-interlaced PNG (RGB, RGBA or palette) to (width, height, rows of RGBA tuples)."""
    if data[:8] != PNG_SIG:
        raise ValueError("not a PNG")
    pos, idat, palette, trns = 8, b"", None, b""
    while pos < len(data):
        n = int.from_bytes(data[pos:pos + 4], "big")
        kind, body = data[pos + 4:pos + 8], data[pos + 8:pos + 8 + n]
        pos += 12 + n
        if kind == b"IHDR":
            w, h = int.from_bytes(body[0:4], "big"), int.from_bytes(body[4:8], "big")
            depth, ctype, interlace = body[8], body[9], body[12]
        elif kind == b"PLTE":
            palette = [tuple(body[i:i + 3]) for i in range(0, len(body), 3)]
        elif kind == b"tRNS":
            trns = body
        elif kind == b"IDAT":
            idat += body
        elif kind == b"IEND":
            break
    if depth != 8 or interlace or ctype not in (2, 3, 6):
        raise ValueError(f"unsupported PNG (depth {depth}, type {ctype}, interlace {interlace})")
    bpp = {2: 3, 3: 1, 6: 4}[ctype]
    raw = zlib.decompress(idat)
    stride = w * bpp
    prev = bytearray(stride)
    rows = []
    for y in range(h):
        f = raw[y * (stride + 1)]
        line = bytearray(raw[y * (stride + 1) + 1:(y + 1) * (stride + 1)])
        for i in range(stride):
            a = line[i - bpp] if i >= bpp else 0
            b = prev[i]
            c = prev[i - bpp] if i >= bpp else 0
            if f == 1:
                line[i] = (line[i] + a) & 255
            elif f == 2:
                line[i] = (line[i] + b) & 255
            elif f == 3:
                line[i] = (line[i] + (a + b) // 2) & 255
            elif f == 4:
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                line[i] = (line[i] + (a if pa <= pb and pa <= pc else b if pb <= pc else c)) & 255
        prev = line
        if ctype == 6:
            px = [tuple(line[i:i + 4]) for i in range(0, stride, 4)]
        elif ctype == 2:
            px = [tuple(line[i:i + 3]) + (255,) for i in range(0, stride, 3)]
        else:
            px = [palette[i] + ((trns[i] if i < len(trns) else 255),) for i in line]
        rows.append(px)
    return w, h, rows


def png_encode(w, h, rows):
    def chunk(kind, body):
        return len(body).to_bytes(4, "big") + kind + body + zlib.crc32(kind + body).to_bytes(4, "big")
    raw = b"".join(b"\x00" + bytes(v for px in row for v in px) for row in rows)
    ihdr = w.to_bytes(4, "big") + h.to_bytes(4, "big") + bytes([8, 6, 0, 0, 0])
    return PNG_SIG + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b"")


def cape_front(png):
    """The cape's front face (the same crop the site shows), scaled up with hard pixel edges, as PNG bytes."""
    w, h, rows = png_decode(png)
    u = w // 64 or 1  # texture pixels per cape-template unit (HD textures are larger)
    face = [row[u:11 * u] for row in rows[u:17 * u]]
    k = max(1, FRONT_SCALE // u)
    big = [[px for px in row for _ in range(k)] for row in face for _ in range(k)]
    return png_encode(len(big[0]), len(big), big)


def cache_textures(capes, errors):
    os.makedirs(TEXTURE_DIR, exist_ok=True)
    got = 0
    for c in capes:
        tid = c.get("texture")
        if not tid or not re.fullmatch(r"[0-9a-f]{20,80}", tid):
            continue
        path = os.path.join(TEXTURE_DIR, tid + ".png")
        front = os.path.join(TEXTURE_DIR, tid + "-front.png")
        try:
            if not os.path.exists(path):
                png = fetch(TEXTURE_URL + tid)
                if png[:8] != PNG_SIG:
                    raise ValueError("not a PNG")
                atomic_write(path, png)
                got += 1
            if not os.path.exists(front):
                # Used as the picture in alert emails and Discord posts.
                with open(path, "rb") as f:
                    atomic_write(front, cape_front(f.read()))
        except Exception as e:  # noqa: BLE001
            errors.append(f"texture {c['id']}: {e}")
    log(f"textures: downloaded {got} new")


# ---------------------------------------------------------------- main

def git(*args, timeout=120):
    import subprocess
    return subprocess.run(
        ["git", "-c", f"safe.directory={ROOT}", "-C", ROOT, *args],
        capture_output=True, text=True, timeout=timeout,
    )


def git_pull(errors):
    """Fast-forward the local checkout to GitHub (GIT_REPO_URL @ GIT_BRANCH) when GIT_PULL=1.

    Uses HTTPS so it works inside the container without SSH keys, whatever URL
    the repo was cloned with. Returns True if updater/update.py itself changed.
    """
    if os.environ.get("GIT_PULL", "1").lower() not in ("1", "true", "yes"):
        return False
    url = os.environ.get("GIT_REPO_URL", "https://github.com/ethanocurtis/Cape-Website.git")
    branch = os.environ.get("GIT_BRANCH", "main")
    try:
        before = git("rev-parse", "HEAD").stdout.strip()
        fetch = git("fetch", "--quiet", url, branch)
        if fetch.returncode != 0:
            errors.append("git fetch failed: " + fetch.stderr.strip()[:300])
            return False
        merge = git("merge", "--ff-only", "FETCH_HEAD")
        if merge.returncode != 0:
            errors.append("git fast-forward failed (local changes or diverged branch?): " + merge.stderr.strip()[:300])
            return False
        after = git("rev-parse", "HEAD").stdout.strip()
        if before == after:
            log(f"git: already up to date with {branch} ({after[:7]})")
            return False
        changed = git("diff", "--name-only", before, after).stdout.split()
        log(f"git: updated {before[:7]} -> {after[:7]}: {', '.join(changed)}")
        return "updater/update.py" in changed
    except Exception as e:  # noqa: BLE001
        errors.append(f"git pull: {e}")
        return False


def run_once():
    errors = []
    if git_pull(errors):
        log("updater code changed; restarting with the new version")
        os.execv(sys.executable, [sys.executable, *sys.argv])
    with open(CAPES_JSON) as f:
        catalog = json.load(f)
    capes = catalog["capes"]

    try:
        with open(STATUS_JSON) as f:
            previous = json.load(f)
    except (OSError, ValueError):
        previous = {}

    n_err = len(errors)
    news = check_news(errors)
    if len(errors) > n_err and not news:
        news = previous.get("news", [])  # feed unreachable: keep the last good list
    n_err = len(errors)
    untracked, wiki_count = check_wiki(catalog, errors)
    if len(errors) > n_err and wiki_count is None:
        untracked, wiki_count = previous.get("untrackedCapes", []), previous.get("wikiCapeCount")
    cache_textures(capes, errors)

    recent_cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=21)
    cape_news = [
        n for n in news
        if n["mentionsCape"] and n["date"] and dt.datetime.fromisoformat(n["date"]) >= recent_cutoff
    ]

    status = {
        "lastRun": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "news": news,
        "capeNews": cape_news,
        "untrackedCapes": untracked,
        "wikiCapeCount": wiki_count,
        "errors": errors,
    }
    atomic_write(STATUS_JSON, json.dumps(status, indent=2))
    for e in errors:
        log(f"warning: {e}")
    log(f"wrote {STATUS_JSON}")
    return not errors


def seconds_until(hhmm):
    h, m = (int(x) for x in hhmm.split(":"))
    now = dt.datetime.now()  # container local time (TZ env)
    nxt = now.replace(hour=h, minute=m, second=0, microsecond=0)
    if nxt <= now:
        nxt += dt.timedelta(days=1)
    return (nxt - now).total_seconds()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--loop", action="store_true", help="run now, then daily at UPDATE_TIME")
    args = ap.parse_args()

    if not args.loop:
        sys.exit(0 if run_once() else 1)

    at = os.environ.get("UPDATE_TIME", "05:00")
    while True:
        try:
            run_once()
        except Exception as e:  # noqa: BLE001
            log(f"run failed: {e}")
        wait = seconds_until(at)
        log(f"next run at {at} ({wait / 3600:.1f} h)")
        time.sleep(wait)


if __name__ == "__main__":
    main()
