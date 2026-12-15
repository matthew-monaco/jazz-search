#!/usr/bin/env python3
"""
Matches every recording in data/jazz.json.gz to a Spotify track, one TRACK at a time
(not album by album), and saves the result in data/spotify.json.gz.

Only the Spotify track id and a confidence tag are saved (no titles, artwork or other
Spotify content), because Spotify's terms say to store Spotify content only as needed.

Safe to run again and again: it continues where it stopped and never redoes finished tracks.
"""
import argparse
import gzip
import json
import os
import re
import sys
import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor

import requests

MARKET = "US"          # Spotify catalogue used for matching. The US catalogue is the largest, so it finds the most tracks.
MATCHER_VERSION = 1    # bump this number to make everything be matched again
DATA_PATH = "data/jazz.json.gz"
OUT_PATH = "data/spotify.json.gz"


def log(*a):
    print(*a, flush=True)


# ------------------------------------------------------------------ matching rules
# (same rules as the website's live lookup)
def norm(s):
    s = unicodedata.normalize("NFKD", s or "")
    s = "".join(c for c in s if not unicodedata.combining(c)).lower()
    return re.sub(r"[^a-z0-9]+", " ", s.replace("&", " and ")).strip()


def base_name(label):
    return re.sub(r"\s*\([^()]*\)\s*$", "", label or "")


ALT_RE = re.compile(r"\b(take\s*\d+|alt(ernate|ernative)?\.?(\s+take)?|rehearsal|out-?takes?|demo|false start|"
                    r"breakdown|unissued|unreleased|studio chat|working tape)\b", re.I)
LIVE_RE = re.compile(r"\b(live|in concert)\b", re.I)
DASH_RE = re.compile(r"\s-\s(?=.*(remaster|mono|stereo|version|take|live|edit|mix|rehears|altern|demo|outtake|"
                     r"bonus|single|original|session|rvg|\d{4})).*$", re.I)


def marks(*strs):
    s = " | ".join(x or "" for x in strs)
    return bool(LIVE_RE.search(s)), bool(ALT_RE.search(s))


def clean_title(s):
    s = re.sub(r"\(.*?\)|\[.*?\]", " ", s or "")
    return norm(DASH_RE.sub("", s))


def title_match(a, b):
    return bool(a and b and (a == b or a.startswith(b + " ") or b.startswith(a + " ")))


def artist_match(rec, tr):
    want = [norm(x) for x in rec["artists"]]
    for a in tr.get("artists", []):
        n = norm(a.get("name"))
        for w in want:
            if w == n or (len(w) > 3 and len(n) > 3 and (w in n or n in w)):
                return True
    return False


def album_match(rec, tr):
    a, b = clean_title(rec["album"]), clean_title((tr.get("album") or {}).get("name"))
    return bool(a and b and (a == b or (len(a) >= 5 and a in b) or (len(b) >= 5 and b in a)))


def score_track(rec, tr, isrc):
    """Returns (score, confidence) or (-1, None) if this is not the same recording.
    confidence: 'i' = found by ISRC code, 'a' = title + artist + album agree, 't' = title + artist only."""
    ct, want = clean_title(tr.get("name")), clean_title(rec["title"])
    tm = title_match(ct, want)
    if not tm and not isrc:
        return -1, None
    sc = 50 if isrc else 0
    sc += 20 if ct == want else (5 if tm else 0)
    if artist_match(rec, tr):
        sc += 20
    elif not isrc:
        return -1, None
    alb = album_match(rec, tr)
    if alb:
        sc += 40
    m = re.match(r"\d{4}", (tr.get("album") or {}).get("release_date") or "")
    if rec["year"] and m:
        d = abs(int(m.group(0)) - rec["year"])
        sc += 10 if d == 0 else (5 if d <= 1 else 0)
    if not isrc and not alb:
        if marks(rec["title"], rec["album"]) != marks(tr.get("name"), (tr.get("album") or {}).get("name")):
            return -1, None
    return sc, ("i" if isrc else ("a" if alb else "t"))


def pick_best(rec, items, isrc):
    best = None
    for tr in items:
        sc, conf = score_track(rec, tr, isrc)
        if sc >= 0 and (best is None or sc > best[0]):
            best = (sc, conf, tr)
    return (best[2]["id"], best[1]) if best else None


# ------------------------------------------------------------------ talking to Spotify
class Abort(Exception):
    pass


class Spotify:
    def __init__(self, cid, secret, rate):
        self.cid, self.secret = cid, secret
        self.interval = 1.0 / rate
        self.lock = threading.Lock()
        self.next_slot = 0.0
        self.pause_until = 0.0
        self.token, self.token_time = None, 0.0
        self.local = threading.local()
        self.cache = {}
        self.calls = 0
        self.abort = False

    def _token(self):
        with self.lock:
            if self.token and time.time() - self.token_time < 50 * 60:
                return self.token
            r = requests.post("https://accounts.spotify.com/api/token", data={"grant_type": "client_credentials"},
                              auth=(self.cid, self.secret), timeout=30)
            if r.status_code != 200:
                raise Abort(f"could not get a Spotify token (HTTP {r.status_code})")
            self.token, self.token_time = r.json()["access_token"], time.time()
            return self.token

    def _wait_turn(self):
        with self.lock:
            now = time.time()
            slot = max(now, self.next_slot, self.pause_until)
            self.next_slot = slot + self.interval
        if slot > now:
            time.sleep(slot - now)

    def search(self, q, offset=0):
        key = (q, offset)
        if key in self.cache:
            return self.cache[key]
        session = getattr(self.local, "s", None) or requests.Session()
        self.local.s = session
        for attempt in range(6):
            if self.abort:
                raise Abort("stopped")
            self._wait_turn()
            self.calls += 1
            try:
                r = session.get("https://api.spotify.com/v1/search", timeout=30,
                                headers={"Authorization": "Bearer " + self._token()},
                                params={"q": q, "type": "track", "limit": 10, "offset": offset, "market": MARKET})
            except requests.RequestException:
                time.sleep(3 * (attempt + 1))
                continue
            if r.status_code == 200:
                items = r.json().get("tracks", {}).get("items", [])
                if len(self.cache) > 20000:
                    self.cache.clear()
                self.cache[key] = items
                return items
            if r.status_code == 401:
                self.token = None
                continue
            if r.status_code == 429:
                wait = int(r.headers.get("Retry-After", "5") or 5)
                if wait > 120:   # Spotify wants a long break: stop politely and continue tomorrow
                    self.abort = True
                    raise Abort(f"Spotify asked us to wait {wait} seconds; stopping for now")
                with self.lock:
                    self.pause_until = max(self.pause_until, time.time() + wait + 1)
                log(f"  Spotify asked for a {wait}s pause")
                continue
            if r.status_code in (500, 502, 503, 504):
                time.sleep(5 * (attempt + 1))
                continue
            raise Abort(f"unexpected answer from Spotify: HTTP {r.status_code} {r.text[:150]}")
        raise RuntimeError("gave up on one search")


def match_one(sp, rec):
    """Returns [track_id, confidence] or 0 (not found)."""
    for code in rec["isrc"][:2]:
        hit = pick_best(rec, sp.search("isrc:" + code), True)
        if hit:
            return list(hit)
    clean = lambda s: (s or "").replace('"', " ").replace("'", " ")
    t = clean(rec["title"])
    queries = []
    for artist in rec["artists"][:2] or [""]:
        a = clean(artist)
        queries.append((f'track:"{t}" artist:"{a}"' if a else f'track:"{t}"', 0))
    for q, off in queries:
        items = sp.search(q, off)
        hit = pick_best(rec, items, False)
        if hit:
            return list(hit)
        if len(items) >= 10 and off == 0:
            hit = pick_best(rec, sp.search(q, 10), False)
            if hit:
                return list(hit)
    lead = clean(rec["artists"][0]) if rec["artists"] else ""
    for q in (f"{t} {lead}".strip(), f"{t} {clean(rec['album'])} {lead}".strip()):
        hit = pick_best(rec, sp.search(q, 0), False)
        if hit:
            return list(hit)
    return 0


# ------------------------------------------------------------------ main
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--minutes", type=float, default=325)
    ap.add_argument("--rate", type=float, default=3.0, help="Spotify searches per second")
    ap.add_argument("--limit", type=int, default=0, help="only handle this many new recordings (0 = no limit)")
    args = ap.parse_args()

    cid, secret = os.environ.get("SPOTIFY_CLIENT_ID", "").strip(), os.environ.get("SPOTIFY_CLIENT_SECRET", "").strip()
    if not cid or not secret:
        log("The two Spotify secrets are missing (SPOTIFY_CLIENT_ID, SPOTIFY_CLIENT_SECRET).")
        return 1
    if not os.path.exists(DATA_PATH):
        log(f"{DATA_PATH} does not exist yet. Run 'Build jazz data' first.")
        return 0
    with gzip.open(DATA_PATH, "rt", encoding="utf-8") as f:
        db = json.load(f)
    names = [base_name(n) for n in db["names"]]

    out = {"v": 1, "matcher": MATCHER_VERSION, "m": {}}
    if os.path.exists(OUT_PATH):
        try:
            with gzip.open(OUT_PATH, "rt", encoding="utf-8") as f:
                old = json.load(f)
            if old.get("matcher") == MATCHER_VERSION:
                out = old
        except Exception as e:
            log(f"(could not read the old results, starting fresh: {e})")
    done = out["m"]

    todo = []
    for r in db["recs"]:
        if r["i"] in done:
            continue
        artists = [names[i] for i in r["a"]] or [names[p[0]] for p in r["p"][:2]]
        todo.append({"id": r["i"], "title": r["t"], "album": r["al"], "year": r["y"], "isrc": r.get("x") or [],
                     "artists": artists})
    if args.limit:
        todo = todo[: args.limit]
    log(f"{len(done)} recordings already matched; {len(todo)} to do.")

    sp = Spotify(cid, secret, args.rate)
    deadline = time.time() + args.minutes * 60
    last_save = [time.time()]
    lock = threading.Lock()
    stats = {"done": 0, "found": 0}

    def save():
        os.makedirs("data", exist_ok=True)
        tmp = OUT_PATH + ".tmp"
        with gzip.open(tmp, "wt", encoding="utf-8") as f:
            json.dump(out, f, separators=(",", ":"))
        os.replace(tmp, OUT_PATH)
        last_save[0] = time.time()

    def work(rec):
        if time.time() > deadline or sp.abort:
            return
        try:
            res = match_one(sp, rec)
        except Abort as e:
            sp.abort = True
            log(f"Stopping: {e}")
            return
        except Exception as e:
            log(f"  skipped one recording ({e})")
            return
        with lock:
            done[rec["id"]] = res
            stats["done"] += 1
            stats["found"] += bool(res)
            if stats["done"] % 200 == 0:
                log(f"  {stats['done']} done this run, {stats['found']} found on Spotify ({sp.calls} searches)")
            if time.time() - last_save[0] > 300:
                save()

    try:
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(work, todo))
    finally:
        save()
    total_found = sum(1 for v in done.values() if v)
    log(f"This run: {stats['done']} matched, {stats['found']} found on Spotify.")
    log(f"Overall: {len(done)} of {len(db['recs'])} recordings checked, {total_found} found on Spotify.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
