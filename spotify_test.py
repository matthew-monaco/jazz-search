#!/usr/bin/env python3
"""
One-off test: can GitHub look up Spotify tracks in the background (no login needed)?
It tries about 20 recordings from your data and prints a short report. Nothing is saved.
"""
import base64, gzip, json, os, re, statistics, sys, time, unicodedata
import requests

cid = os.environ.get("SPOTIFY_CLIENT_ID", "").strip()
sec = os.environ.get("SPOTIFY_CLIENT_SECRET", "").strip()
if not cid or not sec:
    print("RESULT: STOP - the two Spotify secrets are missing. Add SPOTIFY_CLIENT_ID and SPOTIFY_CLIENT_SECRET.")
    sys.exit(1)


def norm(s):
    s = unicodedata.normalize("NFKD", s or "")
    s = "".join(c for c in s if not unicodedata.combining(c)).lower()
    return re.sub(r"[^a-z0-9]+", " ", s.replace("&", " and ")).strip()


def base(n):
    return re.sub(r"\s*\([^()]*\)\s*$", "", n)


print("1) Asking Spotify for a background access token ...")
r = requests.post("https://accounts.spotify.com/api/token", data={"grant_type": "client_credentials"},
                  auth=(cid, sec), timeout=30)
print(f"   token request -> HTTP {r.status_code}")
if r.status_code != 200:
    print("   ", r.text[:300])
    print("RESULT: BACKGROUND LOGIN NOT ALLOWED. Pre-matching in GitHub will not work; we stay with the on-page lookup.")
    sys.exit(0)
token = r.json()["access_token"]

with gzip.open("data/jazz.json.gz", "rt", encoding="utf-8") as f:
    db = json.load(f)
recs = [x for x in db["recs"] if x["a"]]
step = max(1, len(recs) // 20)
sample = recs[::step][:20]
print(f"2) Trying {len(sample)} recordings (every {step}th one in your data) ...")

H = {"Authorization": "Bearer " + token}
statuses, lat, likely, tried = {}, [], 0, 0
stopped = None


def search(q):
    global stopped
    t0 = time.time()
    resp = requests.get("https://api.spotify.com/v1/search", headers=H,
                        params={"q": q, "type": "track", "limit": 10, "market": "US"}, timeout=30)
    lat.append(time.time() - t0)
    statuses[resp.status_code] = statuses.get(resp.status_code, 0) + 1
    if resp.status_code == 429:
        stopped = f"rate limited (Retry-After: {resp.headers.get('Retry-After')}s)"
        return None
    if resp.status_code != 200:
        stopped = f"HTTP {resp.status_code}: {resp.text[:200]}"
        return None
    time.sleep(0.2)
    return resp.json().get("tracks", {}).get("items", [])


for rec in sample:
    if stopped:
        break
    lead = base(db["names"][rec["a"][0]])
    items = None
    for code in rec.get("x", [])[:1]:
        items = search("isrc:" + code)
    if not items and not stopped:
        items = search(f'track:"{rec["t"]}" artist:"{lead}"')
    tried += 1
    ok = any(norm(t["name"]).startswith(norm(rec["t"])) and any(norm(lead) in norm(a["name"]) for a in t["artists"])
             for t in (items or []))
    likely += ok
    print(f'   {"found    " if ok else "not found"} | {rec["t"][:40]} - {lead}')

print()
print("SUMMARY")
print(f"   searches made: {sum(statuses.values())}   HTTP codes: {statuses}")
if lat:
    print(f"   average answer time: {statistics.mean(lat):.2f}s")
print(f"   likely matches: {likely} of {tried}")
if stopped:
    print(f"   stopped early: {stopped}")
    print("RESULT: LIMITED. Spotify pushed back during a very small test; bulk pre-matching is risky.")
else:
    print("RESULT: WORKS. Background lookups succeeded, so pre-matching in GitHub looks possible.")
