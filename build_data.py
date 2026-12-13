#!/usr/bin/env python3
"""
Builds the jazz database used by the website.

It runs automatically inside GitHub Actions (you never run it yourself).
Sources:
  * MusicBrainz  (main source; free, no key needed)
  * Discogs      (optional extra credits; only used if a DISCOGS_TOKEN secret exists)

Output files (all inside the "data" folder):
  jazz.json.gz   <- the file the website reads
  meta.json      <- small progress file shown on the website
  state.json.gz  <- bookkeeping so the next run continues where this one stopped
  store.json.gz  <- raw collected records (also used to continue next run)
"""
import argparse
import gzip
import json
import os
import re
import sys
import time
import unicodedata
from datetime import datetime, timezone

import requests

DATA = "data"
STATE_PATH = f"{DATA}/state.json.gz"
STORE_PATH = f"{DATA}/store.json.gz"
EXPORT_PATH = f"{DATA}/jazz.json.gz"
META_PATH = f"{DATA}/meta.json"

MB_BASE = "https://musicbrainz.org/ws/2/"
DISCOGS_BASE = "https://api.discogs.com/"

# Tags used to find jazz artists in MusicBrainz
DISCOVERY_TAGS = [
    "jazz", "bebop", "hard bop", "cool jazz", "big band", "vocal jazz", "free jazz",
    "post-bop", "modal jazz", "latin jazz", "jazz fusion", "soul jazz", "dixieland",
    "avant-garde jazz", "swing jazz", "traditional jazz", "gypsy jazz", "jazz vocal",
    "contemporary jazz", "smooth jazz", "acid jazz", "jazz funk", "spiritual jazz",
]
JAZZ_TAG_SET = set(DISCOVERY_TAGS) | {"swing", "jazz piano", "jazz guitar", "jazz trumpet"}

# Release-group types we skip (they only repeat recordings found elsewhere)
SKIP_SECONDARY = {"compilation", "dj-mix", "interview", "spokenword", "audiobook",
                  "audio drama", "mixtape/street", "remix", "demo"}

PERF_TYPES = {"instrument", "vocal", "performer", "conductor", "performing orchestra"}
DEFAULT_ROLE = {"instrument": "instrument", "vocal": "vocals", "performer": "performer",
                "conductor": "conductor", "performing orchestra": "orchestra"}
MODIFIER_ATTRS = {"additional", "guest", "solo", "assistant", "associate", "co", "minor",
                  "executive", "task", "other"}


def log(*a):
    print(*a, flush=True)


class TimeUp(Exception):
    pass


class Failed(Exception):
    pass


# ----------------------------------------------------------------- helpers
def load_gz(path, default):
    if not os.path.exists(path):
        return default
    try:
        with gzip.open(path, "rt", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:  # corrupt file -> start fresh for that file
        log(f"WARNING: could not read {path}: {e}")
        return default


def save_gz(path, obj):
    tmp = path + ".tmp"
    with gzip.open(tmp, "wt", encoding="utf-8", compresslevel=9) as f:
        json.dump(obj, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, path)


def norm(s):
    s = unicodedata.normalize("NFKD", s or "")
    s = "".join(c for c in s if not unicodedata.combining(c)).lower()
    s = s.replace("&", " and ")
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


def year_of(s):
    m = re.match(r"\s*(\d{4})", s or "")
    if not m:
        return None
    y = int(m.group(1))
    return y if 1850 <= y <= datetime.now().year + 1 else None


def add_unique(lst, val):
    if val and val not in lst:
        lst.append(val)


class Client:
    """Polite HTTP client: waits between calls, retries on temporary errors."""

    def __init__(self, base, ua, interval, headers=None):
        self.base, self.interval, self.last = base, interval, 0.0
        self.s = requests.Session()
        self.s.headers.update({"User-Agent": ua, "Accept": "application/json"})
        if headers:
            self.s.headers.update(headers)

    def get(self, path, params=None, deadline=None):
        url = path if path.startswith("http") else self.base + path
        for attempt in range(6):
            if deadline and time.time() > deadline:
                raise TimeUp()
            gap = self.interval - (time.time() - self.last)
            if gap > 0:
                time.sleep(gap)
            self.last = time.time()
            try:
                r = self.s.get(url, params=params, timeout=90)
            except requests.RequestException as e:
                log(f"  network problem ({e}); retrying")
                time.sleep(5 * (attempt + 1))
                continue
            if r.status_code == 200:
                try:
                    return r.json()
                except ValueError:
                    time.sleep(5)
                    continue
            if r.status_code == 404:
                return None
            if r.status_code in (429, 500, 502, 503, 504):
                try:
                    wait = int(r.headers.get("Retry-After", "0"))
                except ValueError:
                    wait = 0
                wait = wait or min(120, 8 * 2 ** attempt)
                log(f"  server said {r.status_code}; waiting {wait}s")
                time.sleep(wait)
                continue
            log(f"  HTTP {r.status_code} for {url}: {r.text[:200]}")
            return None
        raise Failed(url)


# ----------------------------------------------------------------- discovery
def discover(mb, state, deadline, max_pages):
    if state.get("discovered"):
        return
    log("Step 1: finding jazz artists in MusicBrainz ...")
    query = "(" + " OR ".join(f'tag:"{t}"' for t in DISCOVERY_TAGS) + ")"
    found, offset = {}, state.get("disc_offset", 0)
    for a in state.get("artists", []):
        found[a["id"]] = a
    pages = 0
    while pages < max_pages:
        try:
            j = mb.get("artist", {"query": query, "limit": 100, "offset": offset, "fmt": "json"}, deadline)
        except Failed:
            log("  discovery interrupted; will continue next run")
            break
        arts = (j or {}).get("artists") or []
        if not arts:
            state["discovered"] = True
            break
        for a in arts:
            score = sum(t.get("count", 0) for t in a.get("tags", []) if t.get("name", "").lower() in JAZZ_TAG_SET)
            found[a["id"]] = {"id": a["id"], "name": a.get("name", ""), "score": score}
        offset += len(arts)
        pages += 1
        total = (j or {}).get("count", 0)
        log(f"  {len(found)} artists so far (search offset {offset} of {total})")
        if offset >= total:
            state["discovered"] = True
            break
    else:
        state["discovered"] = True  # reached the page limit we set on purpose
    state["disc_offset"] = offset
    ranked = sorted(found.values(), key=lambda a: (-a["score"], a["name"]))
    state["artists"] = ranked
    log(f"  discovery finished with {len(ranked)} artists (most-tagged first)")


# ----------------------------------------------------------------- MusicBrainz parsing
def reg(store, art):
    """Remembers an artist by MusicBrainz id (so two people named Bill Evans stay separate)."""
    if not art or not art.get("id"):
        return None
    ent = store["ar"].setdefault(art["id"], {"n": art.get("name") or "?"})
    if art.get("type") and not ent.get("t"):
        ent["t"] = art["type"]
    if art.get("disambiguation") and not ent.get("d"):
        ent["d"] = art["disambiguation"]
    return art["id"]


def parse_release(rel, store):
    """Turns one MusicBrainz release (with credits) into recording records. Returns #recordings."""
    rid = rel.get("id")
    rel_year = year_of(rel.get("date"))
    album = rel.get("title", "")
    rel_artists = []
    for c in rel.get("artist-credit") or []:
        add_unique(rel_artists, (c.get("artist") or {}).get("name") or c.get("name"))
    tracks = []
    n = 0
    for medium in rel.get("media") or []:
        for tr in medium.get("tracks") or []:
            rec = tr.get("recording")
            if not rec or not rec.get("id"):
                continue
            r = store["recs"].get(rec["id"])
            if r is None:
                r = {"id": rec["id"], "t": rec.get("title") or tr.get("title") or "", "lead": [], "cr": [],
                     "ly": [], "pf": [], "al": album, "rid": rid, "ry": None, "rk": 1, "isrc": [],
                     "w": [], "wid": [], "cyx": None, "src": ["musicbrainz"],
                     "ald": rel.get("date") or "9999", "alo": []}
                store["recs"][rec["id"]] = r
                n += 1
            else:
                rd = rel.get("date") or "9999"
                if rd < r.get("ald", "9999"):
                    r.setdefault("alo", []).append([r.get("ald", "9999"), r["al"]])
                    r["al"], r["ald"], r["rid"] = album, rd, rid
                elif album != r["al"] and len(r.setdefault("alo", [])) < 8 and all(album != a[1] for a in r["alo"]):
                    r["alo"].append([rd, album])
            for c in rec.get("artist-credit") or tr.get("artist-credit") or []:
                add_unique(r["lead"], reg(store, c.get("artist")))
            for code in rec.get("isrcs") or []:
                add_unique(r["isrc"], code)
            dates = []
            for x in rec.get("relations") or []:
                typ, tt = x.get("type"), x.get("target-type")
                if tt == "artist" and typ in PERF_TYPES and x.get("artist"):
                    aid = reg(store, x["artist"])
                    attrs = [a for a in (x.get("attributes") or []) if a.lower() not in MODIFIER_ATTRS]
                    roles = attrs if (attrs and typ in ("instrument", "performer", "vocal")) else [DEFAULT_ROLE.get(typ, typ)]
                    for role in roles:
                        e = [aid, role.lower()]
                        if aid and e not in r["pf"]:
                            r["pf"].append(e)
                elif tt == "work" and typ == "performance" and x.get("work"):
                    w = x["work"]
                    add_unique(r["wid"], w.get("id"))
                    add_unique(r["w"], w.get("title"))
                    for wr in w.get("relations") or []:
                        if wr.get("target-type") != "artist" or not wr.get("artist"):
                            continue
                        wt, aid = wr.get("type"), reg(store, wr["artist"])
                        if wt in ("composer", "writer"):
                            add_unique(r["cr"], aid)
                        elif wt == "lyricist":
                            add_unique(r["ly"], aid)
                        else:
                            continue
                        by = year_of(wr.get("begin"))
                        if by:
                            r["cyx"] = by if r["cyx"] is None else min(r["cyx"], by)
                elif typ and "record" in typ and tt in ("place", "event", "area"):
                    y = year_of(x.get("begin")) or year_of(x.get("end"))
                    if y:
                        dates.append(y)
            if dates:
                y, k = min(dates), 0
            else:
                y, k = year_of(rec.get("first-release-date")) or rel_year, 1
            if y and (r["ry"] is None or k < r["rk"] or (k == r["rk"] and y < r["ry"])):
                r["ry"], r["rk"] = y, k
            tracks.append([rec["id"], rec.get("title") or tr.get("title") or ""])
    store["rels"][rid] = {"t": album, "a": " / ".join(n for n in rel_artists if n), "y": rel_year, "tr": tracks}
    return n


def fetch_details(mb, store, deadline):
    """Looks up birth/death (or formed/ended) years so people with the same name can be told apart."""
    ar = store["ar"]
    todo = [i for i, a in ar.items() if not a.get("got") and not i.startswith("dg:")]
    log(f"Step 2b: looking up life dates for {len(todo)} people ...")
    fails = 0
    for k in range(0, len(todo), 40):
        chunk = todo[k:k + 40]
        try:
            j = mb.get("artist", {"query": "arid:(" + " OR ".join(chunk) + ")", "limit": 100, "fmt": "json"}, deadline)
        except Failed:
            fails += 1
            if fails >= 5:
                break
            continue
        if j is None:
            continue
        fails = 0
        seen = set()
        for a in j.get("artists") or []:
            ent = ar.get(a.get("id"))
            if not ent:
                continue
            ls = a.get("life-span") or {}
            ent["b"], ent["e"], ent["x"] = year_of(ls.get("begin")), year_of(ls.get("end")), bool(ls.get("ended"))
            ent["d"] = a.get("disambiguation") or ent.get("d", "")
            ent["t"] = a.get("type") or ent.get("t")
            ent["got"] = 1
            seen.add(a["id"])
        for i in chunk:
            ar[i]["got"] = 1
        log(f"  life dates: {k + len(chunk)} of {len(todo)}")


RELEASE_INC = ("recordings+artist-credits+isrcs+artist-rels+place-rels+work-rels"
               "+recording-level-rels+work-level-rels")


def list_release_candidates(mb, artist_id, deadline):
    """One release per release-group (the earliest official one), skipping compilations etc."""
    releases, offset = [], 0
    for _ in range(12):  # at most 1200 releases per artist
        j = mb.get("release", {"artist": artist_id, "status": "official", "inc": "release-groups",
                               "limit": 100, "offset": offset, "fmt": "json"}, deadline)
        page = (j or {}).get("releases") or []
        releases.extend(page)
        offset += len(page)
        if not page or offset >= (j or {}).get("release-count", 0):
            break
    best = {}
    for r in releases:
        rg = r.get("release-group") or {}
        sec = {s.lower() for s in rg.get("secondary-types") or []}
        if sec & SKIP_SECONDARY:
            continue
        key = rg.get("id") or r["id"]
        date = r.get("date") or "9999"
        if key not in best or date < (best[key].get("date") or "9999"):
            best[key] = r
    return [r["id"] for r in sorted(best.values(), key=lambda r: r.get("date") or "9999")]


def crawl(mb, store, state, deadline, max_artists, checkpoint):
    done = set(state["artist_done"])
    reldone = set(state["rel_done"])
    todo = [a for a in state["artists"] if a["id"] not in done]
    if max_artists:
        todo = todo[: max(0, max_artists - len(done))]
    log(f"Step 2: reading releases for {len(todo)} artists ({len(done)} already done) ...")
    fails = 0
    for a in todo:
        log(f"Artist: {a['name']}")
        try:
            ids = list_release_candidates(mb, a["id"], deadline)
        except Failed:
            fails += 1
            if fails >= 8:
                log("Too many failures in a row; stopping this run.")
                break
            continue
        for rid in ids:
            if rid in reldone:
                continue
            try:
                rel = mb.get(f"release/{rid}", {"inc": RELEASE_INC, "fmt": "json"}, deadline)
            except Failed:
                fails += 1
                if fails >= 8:
                    log("Too many failures in a row; stopping this run.")
                    state["artist_done"], state["rel_done"] = sorted(done), sorted(reldone)
                    return
                continue
            fails = 0
            if rel:
                added = parse_release(rel, store)
                log(f"  {rel.get('title','?')[:60]}: +{added} new recordings (total {len(store['recs'])})")
            reldone.add(rid)
            state["rel_done"] = sorted(reldone)
            checkpoint()
        done.add(a["id"])
        state["artist_done"] = sorted(done)
    else:
        if len(done) >= len(state["artists"]):
            state["mb_complete"] = True


# ----------------------------------------------------------------- Discogs (optional)
INSTR = re.compile(
    r"piano|organ|keyboard|synth|harpsichord|celesta|accordion|bass|guitar|banjo|ukulele|drum|percussion|"
    r"conga|bongo|timbales|vibraphone|vibes|marimba|xylophone|sax|trumpet|cornet|flugelhorn|fl[uü]gelhorn|"
    r"trombone|tuba|horn|clarinet|flute|piccolo|oboe|bassoon|violin|viola|cello|harp|harmonica|mellophone|"
    r"euphonium|sousaphone|vocal|voice|sing|conductor|tambourine|cymbal|tabla|sitar|oud|kora|"
    r"orchestra|band|ensemble|choir|chorus", re.I)
WRITER = re.compile(r"written|composed|composer|music by|songwriter|words and music", re.I)
LYRICS = re.compile(r"lyric|words by|text by", re.I)


def clean_name(n):
    return re.sub(r"\s*\(\d+\)\s*$", "", n or "").strip()


def positions_for(spec, positions):
    """Discogs credits can say which tracks they apply to, e.g. 'A1, A3' or '1 to 4'."""
    if not spec or not spec.strip():
        return set(range(len(positions)))
    out = set()
    for tok in re.split(r",|;", spec):
        tok = tok.strip()
        m = re.match(r"(.+?)\s+(?:to|-|–)\s+(.+)", tok)
        if m and m.group(1).strip() in positions and m.group(2).strip() in positions:
            a, b = positions.index(m.group(1).strip()), positions.index(m.group(2).strip())
            out.update(range(min(a, b), max(a, b) + 1))
        elif tok in positions:
            out.add(positions.index(tok))
    return out


def apply_discogs(store, rel, d, byname):
    tracklist = [t for t in d.get("tracklist") or [] if t.get("type_", "track") == "track"]
    positions = [(t.get("position") or "").strip() for t in tracklist]
    ours = {norm(title): rid for rid, title in rel["tr"]}
    credits = [[] for _ in tracklist]
    for x in d.get("extraartists") or []:
        for i in positions_for(x.get("tracks"), positions):
            credits[i].append(x)
    for i, t in enumerate(tracklist):
        credits[i].extend(t.get("extraartists") or [])
    touched = 0
    for i, t in enumerate(tracklist):
        rid = ours.get(norm(t.get("title")))
        if not rid or rid not in store["recs"]:
            continue
        r = store["recs"][rid]
        on_record = set(r["lead"]) | {p[0] for p in r["pf"]} | set(r["cr"]) | set(r["ly"])

        def pid(name):
            ids = byname.get(norm(name), [])
            if len(ids) > 1:
                ids = [x for x in ids if x in on_record]
            if len(ids) == 1:
                return ids[0]
            key = "dg:" + norm(name)
            store["ar"].setdefault(key, {"n": name, "got": 1})
            return key

        have_pf = {(p[0], norm(p[1])) for p in r["pf"]}
        have_cr, have_ly = set(r["cr"]), set(r["ly"])
        added = False
        for x in credits[i]:
            name, role = clean_name(x.get("name")), (x.get("role") or "").strip()
            if not name or not role:
                continue
            for part in re.split(r",(?![^\[]*\])", role):
                part = re.sub(r"\[.*?\]", "", part).strip().lower()
                if not part:
                    continue
                if LYRICS.search(part):
                    a = pid(name)
                    if a not in have_ly:
                        r["ly"].append(a); have_ly.add(a); added = True
                elif WRITER.search(part):
                    a = pid(name)
                    if a not in have_cr:
                        r["cr"].append(a); have_cr.add(a); added = True
                elif INSTR.search(part) and not re.search(r"arrang|produc|engineer|master|mix|liner", part):
                    a = pid(name)
                    if (a, norm(part)) not in have_pf:
                        r["pf"].append([a, part, "discogs"]); have_pf.add((a, norm(part))); added = True
        if added:
            add_unique(r["src"], "discogs")
            touched += 1
    return touched


def discogs_pass(store, state, token, ua, deadline):
    dg = Client(DISCOGS_BASE, ua, 1.1, {"Authorization": f"Discogs token={token}"})
    done = set(state["dg_done"])
    byname = {}
    for aid, a in store["ar"].items():
        if not aid.startswith("dg:"):
            byname.setdefault(norm(a["n"]), []).append(aid)
    todo = [rid for rid in store["rels"] if rid not in done]
    log(f"Step 3: asking Discogs about {len(todo)} releases ...")
    fails = 0
    for rid in todo:
        rel = store["rels"][rid]
        try:
            j = dg.get("database/search", {"type": "release", "artist": rel["a"].split(" / ")[0],
                                           "release_title": rel["t"], "per_page": 5}, deadline)
            match = None
            for hit in (j or {}).get("results") or []:
                parts = (hit.get("title") or "").split(" - ", 1)
                if len(parts) == 2 and norm(parts[1]) == norm(rel["t"]):
                    match = hit
                    break
            if match:
                d = dg.get(f"releases/{match['id']}", None, deadline)
                if d:
                    k = apply_discogs(store, rel, d, byname)
                    log(f"  {rel['t'][:60]}: Discogs added credits to {k} tracks")
            fails = 0
        except Failed:
            fails += 1
            if fails >= 8:
                break
            continue
        done.add(rid)
        state["dg_done"] = sorted(done)
        state["_cp"]()


# ----------------------------------------------------------------- export
def display_names(store, csv_style=False):
    """'Miles Davis (1926–1991)'. Falls back to a short description when there are no dates."""
    ar = store["ar"]
    count = {}
    for a in ar.values():
        count[norm(a["n"])] = count.get(norm(a["n"]), 0) + 1
    out = {}
    for aid, a in ar.items():
        b, e = a.get("b"), a.get("e")
        extra = ""
        if b or e:
            if csv_style:
                extra = f"{b or '?'}-{e or '?'}" if (e or a.get("x")) else f"{b}-"
            elif e or a.get("x"):
                extra = f"{b or '?'}–{e or '?'}"
            elif (a.get("t") or "").lower() == "person":
                extra = f"b. {b}"
            else:
                extra = f"{b}–"
        elif a.get("d") and count[norm(a["n"])] > 1:
            extra = a["d"]
        out[aid] = f"{a['n']} ({extra})" if extra else a["n"]
    seen = {}
    for aid, lab in out.items():
        seen.setdefault(lab, []).append(aid)
    for lab, ids in seen.items():
        if len(ids) > 1:  # still ambiguous: add a short code
            for aid in ids:
                out[aid] = f"{ar[aid]['n']} ({(out[aid][len(ar[aid]['n']) + 2:-1] + ', ') if out[aid] != ar[aid]['n'] else ''}id {aid[:4]})"
    return out


def export(store, state, complete_flag):
    labels = display_names(store)
    names, index = [], {}

    def nid(aid):
        if aid not in index:
            index[aid] = len(names)
            names.append(labels.get(aid, "?"))
        return index[aid]

    first_by_work = {}
    for r in store["recs"].values():
        if r["ry"]:
            for w in r["wid"]:
                first_by_work[w] = min(first_by_work.get(w, 9999), r["ry"])
    recs = []
    for r in sorted(store["recs"].values(), key=lambda r: (r["ry"] or 9999, r["t"].lower())):
        cy, ck = None, 1
        if r.get("cyx"):
            cy, ck = r["cyx"], 0
        else:
            proxies = [first_by_work[w] for w in r["wid"] if w in first_by_work]
            if proxies:
                cy = min(proxies)
        lead = r["lead"]
        recs.append({
            "i": r["id"], "t": r["t"], "al": r["al"], "y": r["ry"], "yk": r["rk"], "cy": cy, "ck": ck,
            "c": [nid(n) for n in r["cr"]], "l": [nid(n) for n in r["ly"]], "a": [nid(n) for n in lead],
            "p": [[nid(p[0]), p[1], 1 if len(p) > 2 else 0] for p in r["pf"]],
            "x": r["isrc"][:2], "s": [0 if s == "musicbrainz" else 1 for s in r["src"]],
        })
    meta = {
        "built": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "recordings": len(recs), "names": len(names),
        "artists_done": len(state["artist_done"]), "artists_total": len(state["artists"]),
        "releases": len(store["rels"]), "complete": bool(complete_flag),
    }
    save_gz(EXPORT_PATH, {"v": 1, "meta": meta, "sources": ["MusicBrainz", "Discogs"], "names": names, "recs": recs})
    with open(META_PATH, "w", encoding="utf-8") as f:
        json.dump(meta, f)
    log(f"Exported {len(recs)} recordings, {len(names)} names.")



def export_tables(store):
    """Writes the two-table layout (tracks + credits) as CSV and Excel into the export folder."""
    import csv
    os.makedirs("export", exist_ok=True)
    labels = display_names(store, csv_style=True)
    ar = store["ar"]

    def life(aid):
        a = ar.get(aid, {})
        b, e = a.get("b"), a.get("e")
        if not (b or e):
            return ""
        return f"{b or '?'}-{e or '?'}" if (e or a.get("x")) else f"{b}-"

    first_by_work = {}
    for r in store["recs"].values():
        if r["ry"]:
            for w in r["wid"]:
                first_by_work[w] = min(first_by_work.get(w, 9999), r["ry"])
    tcols = ["track_id", "song", "album", "other_albums", "year_recorded", "year_recorded_basis", "year_written",
             "year_written_status", "year_written_basis", "composer", "lyricist", "performers", "instruments",
             "vocal_credit", "sources", "notes"]
    ccols = ["track_id", "song", "album", "year_recorded", "role", "name", "life_dates", "label", "instrument", "source"]
    tracks, credits = [], []
    for r in sorted(store["recs"].values(), key=lambda r: (r["ry"] or 9999, r["t"].lower())):
        cy, status, basis = "", "", ""
        if r.get("cyx"):
            cy, status, basis = r["cyx"], "established", "date on the composer relationship in MusicBrainz"
        else:
            prox = [first_by_work[w] for w in r["wid"] if w in first_by_work]
            if prox:
                cy, status, basis = min(prox), "estimated", "earliest recording year found for this work"
        srcs = "; ".join("MusicBrainz" if x == "musicbrainz" else "Discogs" for x in r["src"])
        perf, instr, vocal, sax = [], set(), False, []
        for p in r["pf"]:
            perf.append(f"{labels.get(p[0], '?')}, {p[1]}")
            instr.add(p[1])
            vocal = vocal or "vocal" in p[1] or "voice" in p[1]
            if p[1] == "saxophone":
                sax.append(ar.get(p[0], {}).get("n", "?"))
        notes = ("saxophone type not specified for: " + ", ".join(sax)) if sax else ""
        others = "; ".join(t for _, t in sorted(r.get("alo", [])))
        ry = r["ry"] or ""
        tracks.append({
            "track_id": r["id"], "song": r["t"], "album": r["al"], "other_albums": others, "year_recorded": ry,
            "year_recorded_basis": ("session date" if r["rk"] == 0 else "release year (no session date on file)") if ry else "",
            "year_written": cy, "year_written_status": status, "year_written_basis": basis,
            "composer": "; ".join(labels.get(a, "?") for a in r["cr"]),
            "lyricist": "; ".join(labels.get(a, "?") for a in r["ly"]),
            "performers": "; ".join(perf), "instruments": "; ".join(sorted(instr)),
            "vocal_credit": "yes" if vocal else "", "sources": srcs, "notes": notes})
        base = {"track_id": r["id"], "song": r["t"], "album": r["al"], "year_recorded": ry}
        for p in r["pf"]:
            credits.append({**base, "role": "performer", "name": ar.get(p[0], {}).get("n", "?"), "life_dates": life(p[0]),
                            "label": f"{labels.get(p[0], '?')}, {p[1]}", "instrument": p[1],
                            "source": "Discogs" if len(p) > 2 else "MusicBrainz"})
        for role, ids in (("composer", r["cr"]), ("lyricist", r["ly"])):
            for a in ids:
                credits.append({**base, "role": role, "name": ar.get(a, {}).get("n", "?"), "life_dates": life(a),
                                "label": labels.get(a, "?"), "instrument": "", "source": srcs})
    for name, cols, rows in (("jazz_tracks", tcols, tracks), ("jazz_credits", ccols, credits)):
        with open(f"export/{name}.csv", "w", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=cols)
            w.writeheader()
            w.writerows(rows)
    try:
        from openpyxl import Workbook
        wb = Workbook(write_only=True)
        for title, cols, rows in (("Tracks", tcols, tracks), ("Credits", ccols, credits)):
            if len(rows) > 1_048_000:
                continue
            ws = wb.create_sheet(title)
            ws.append(cols)
            for r in rows:
                ws.append([r[c] for c in cols])
        wb.save("export/jazz_dataset.xlsx")
    except Exception as e:
        log(f"(Excel file skipped: {e})")
    log(f"Wrote export/ files: {len(tracks)} tracks, {len(credits)} credit rows.")

# ----------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--minutes", type=float, default=325)
    ap.add_argument("--max-artists", type=int, default=0, help="0 = no limit (quick test uses a small number)")
    ap.add_argument("--pages", type=int, default=150, help="artist-search pages of 100 to read")
    args = ap.parse_args()

    start = time.time()
    end = start + args.minutes * 60
    token = os.environ.get("DISCOGS_TOKEN", "").strip()
    repo = os.environ.get("GITHUB_REPOSITORY", "local-test")
    ua = f"JazzSearchSite/1.0 ( https://github.com/{repo} )"
    os.makedirs(DATA, exist_ok=True)

    state = load_gz(STATE_PATH, {})
    for k, v in {"artists": [], "discovered": False, "artist_done": [], "rel_done": [], "dg_done": []}.items():
        state.setdefault(k, v)
    store = load_gz(STORE_PATH, {})
    if store.get("v") != 2:  # older data kept names only; start collecting again with people tracked by id
        if store.get("recs"):
            log("Data format changed: collecting again from the start (the artist list is kept).")
        store = {"v": 2}
        state["artist_done"], state["rel_done"], state["dg_done"] = [], [], []
        state.pop("mb_complete", None)
    store.setdefault("recs", {})
    store.setdefault("rels", {})
    store.setdefault("ar", {})

    last_save = [time.time()]

    def checkpoint(force=False):
        if force or time.time() - last_save[0] > 300:
            persist = {k: v for k, v in state.items() if not k.startswith("_")}
            save_gz(STATE_PATH, persist)
            save_gz(STORE_PATH, store)
            last_save[0] = time.time()

    state["_cp"] = checkpoint
    mb = Client(MB_BASE, ua, 1.1)
    mb_end = start + (args.minutes * 60 * 0.75 if token else args.minutes * 60)
    reserve = min(900, (mb_end - start) * 0.2)  # time kept for the life-dates step
    try:
        discover(mb, state, mb_end, args.pages)
        crawl(mb, store, state, mb_end - reserve, args.max_artists, checkpoint)
    except TimeUp:
        log("Time budget for crawling reached; progress is saved, the next run continues.")
    try:
        fetch_details(mb, store, mb_end)
    except TimeUp:
        log("Time budget for life dates reached; the next run continues.")
    try:
        if token and not args.max_artists:
            discogs_pass(store, state, token, ua, end)
    except TimeUp:
        log("Time budget for Discogs reached; progress is saved.")
    finally:
        checkpoint(force=True)
    export(store, state, state.get("mb_complete"))
    export_tables(store)


if __name__ == "__main__":
    sys.exit(main())
