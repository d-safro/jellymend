#!/usr/bin/env python3
"""Jellymend: find and fix bad metadata in Jellyfin, using Sonarr and Radarr as the source of truth.

Checks every film, show and episode, and fixes in steps (each step is re-checked before the next):
  1. Wrong or missing match: a film or show whose TMDB/TVDB id isn't the one Radarr/Sonarr has for that
     folder -> re-identified in Jellyfin with the arr's id.
  2. Episodes Jellyfin can't number (raw release file names) -> with --rename, Sonarr renames the files to
     its naming format, then Jellyfin rescans.
  3. Missing description, date or poster, a placeholder title ("Episode 5", a file name, the show's name), or
     HTML in the description -> Jellyfin re-fetches the item (filling gaps only, never replacing).
  4. Still missing -> title, description, date and episode number copied from Sonarr/Radarr.
Nothing is deleted, nothing Jellyfin already has is replaced, and locked items/fields are left alone.

Usage:
  jellymend.py check        list what's wrong and what would be done (changes nothing)
  jellymend.py fix          check and fix; writes a JSON report of what's still wrong

Configuration (environment variables or flags; Sonarr and Radarr are optional):
  JELLYFIN_URL  JELLYFIN_API_KEY   (required)
  SONARR_URL    SONARR_API_KEY
  RADARR_URL    RADARR_API_KEY
  --path-map ARR_PATH=JELLYFIN_PATH  when Jellyfin sees the media under a different path than the arrs
                                     (repeatable), e.g. --path-map /tv=/media/tv
"""
import argparse
import collections
import datetime
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

__version__ = "1.0.0"

FIELDS = ("Overview,ProviderIds,Path,PremiereDate,ProductionYear,ImageTags,SeriesName,SeriesId,"
          "IndexNumber,ParentIndexNumber,LockedFields,LockData")
HTML = re.compile(r"<[a-z/!][^>]*>|&(#\d+|[a-z]+);", re.I)


class Api:
    def __init__(self, base, headers):
        self.base, self.headers = base.rstrip("/"), headers

    def __call__(self, path, method="GET", body=None, **q):
        url = self.base + path + ("?" + urllib.parse.urlencode(q) if q else "")
        req = urllib.request.Request(url, method=method, headers={**self.headers, "Content-Type": "application/json"},
                                     data=json.dumps(body).encode() if body is not None else None)
        with urllib.request.urlopen(req, timeout=300) as r:
            raw = r.read()
            return json.loads(raw) if raw else None


class Empty:
    """Stands in for Sonarr or Radarr when it isn't configured."""

    def __call__(self, path, *a, **k):
        return []

    def __bool__(self):
        return False


class Ctx:
    def __init__(self, args):
        self.jf = Api(args.jellyfin_url, {"Authorization": f'MediaBrowser Token="{args.jellyfin_api_key}"'})
        self.son = Api(args.sonarr_url + "/api/v3", {"X-Api-Key": args.sonarr_api_key}) \
            if args.sonarr_url and args.sonarr_api_key else Empty()
        self.rad = Api(args.radarr_url + "/api/v3", {"X-Api-Key": args.radarr_api_key}) \
            if args.radarr_url and args.radarr_api_key else Empty()
        self.maps = []
        for m in args.path_map or []:
            if "=" not in m:
                sys.exit(f"--path-map needs ARR_PATH=JELLYFIN_PATH, got {m!r}")
            a, j = m.split("=", 1)
            self.maps.append((a.rstrip("/"), j.rstrip("/")))
        self.rename = args.rename
        self.settle = args.settle
        self.eps = {}

    def jfpath(self, p):
        """An arr path as Jellyfin sees it."""
        p = (p or "").rstrip("/")
        for a, j in self.maps:
            if p == a or p.startswith(a + "/"):
                return j + p[len(a):]
        return p


# ── what's wrong ──

def label(i):
    if i["Type"] == "Episode":
        s, n = i.get("ParentIndexNumber"), i.get("IndexNumber")
        num = f"S{s:02d}E{n:02d}" if s is not None and n is not None else "(no number)"
        return f"{i.get('SeriesName')} {num} {i['Name']}"
    return f"{i['Name']} ({i.get('ProductionYear') or '?'})"


def placeholder_title(i):
    n = (i.get("Name") or "").strip()
    if not n:
        return True
    if i["Type"] != "Episode":
        return False
    return bool(re.fullmatch(r"(episode|ep\.?|эпизод|серия|folge|épisode|episodio)\s*\d+|\d+", n, re.I)
                or re.search(r"\.(mkv|mp4|avi|m4v)$|S\d{1,2}E\d{1,3}|\[[0-9A-F]{8}\]", n, re.I)
                or n.lower() == (i.get("SeriesName") or "").lower())


def problems(i, arr_id):
    p = []
    t, ids = i["Type"], i.get("ProviderIds") or {}
    key = {"Movie": "Tmdb", "Series": "Tvdb"}.get(t)
    if key and arr_id and ids.get(key) != str(arr_id):
        p.append("wrong match" if ids.get(key) else "no match")
    if t == "Episode" and i.get("IndexNumber") is None:
        p.append("no episode number")
    ov = (i.get("Overview") or "").strip()
    if not ov:
        p.append("no description")
    elif HTML.search(ov):
        p.append("html in description")
    if not i.get("PremiereDate"):
        p.append("no date")
    if placeholder_title(i):
        p.append("placeholder title")
    if t != "Episode" and "Primary" not in (i.get("ImageTags") or {}):
        p.append("no poster")
    return p


def sonarr_episodes(c, sid):
    """{file path as Jellyfin sees it: [episode, ...]} for one Sonarr show."""
    if sid not in c.eps:
        files = {f["id"]: c.jfpath(f["path"]) for f in c.son("/episodefile", seriesId=sid)}
        by_path = collections.defaultdict(list)
        for e in c.son("/episode", seriesId=sid):
            if e.get("episodeFileId") in files:
                by_path[files[e["episodeFileId"]]].append(e)
        c.eps[sid] = by_path
    return c.eps[sid]


def scan(c):
    items = c.jf("/Items", Recursive="true", IncludeItemTypes="Movie,Series,Episode", Fields=FIELDS)["Items"]
    series, movies = c.son("/series"), c.rad("/movie")
    tvdb = {c.jfpath(s["path"]): s["tvdbId"] for s in series}
    sid_by_path = {c.jfpath(s["path"]): s["id"] for s in series}
    tmdb = {c.jfpath(m["path"]): m["tmdbId"] for m in movies}
    movie_by_dir = {c.jfpath(m["path"]): m for m in movies}
    bad = []
    for i in items:
        path = (i.get("Path") or "").rstrip("/")
        arr_id = tvdb.get(path) if i["Type"] == "Series" else \
            tmdb.get(os.path.dirname(path)) if i["Type"] == "Movie" else None
        p = problems(i, arr_id)
        sid = next((v for k, v in sid_by_path.items() if path.startswith(k + "/")), None) \
            if i["Type"] == "Episode" else None
        if "placeholder title" in p and sid:
            # the TV databases really call it that ("Episode 1"): not a problem
            eps = sonarr_episodes(c, sid).get(path, [])
            if len(eps) == 1 and (eps[0].get("title") or "").strip().lower() == i["Name"].strip().lower():
                p.remove("placeholder title")
        if p:
            bad.append({"item": i, "problems": p, "arr_id": arr_id, "sonarr_series": sid})
    return items, bad, movie_by_dir


# ── fixes ──

def fix_matches(c, bad, dry, log):
    for b in bad:
        i = b["item"]
        if {"wrong match", "no match"} & set(b["problems"]) and not i.get("LockData"):
            key = "Tmdb" if i["Type"] == "Movie" else "Tvdb"
            log.append(f"re-identify {label(i)} as {key} {b['arr_id']}")
            if not dry:
                try:
                    c.jf(f"/Items/RemoteSearch/Apply/{i['Id']}", "POST", {"ProviderIds": {key: str(b["arr_id"])}},
                         replaceAllImages="true")
                except urllib.error.HTTPError as e:
                    log.append(f"  failed: HTTP {e.code}")


def wait_cmds(c, ids, limit=900):
    t = time.time()
    while ids and time.time() - t < limit:
        ids = [x for x in ids if c.son(f"/command/{x}")["status"] not in ("completed", "failed", "aborted")]
        if ids:
            time.sleep(5)
    return not ids


def fix_names(c, bad, dry, log):
    """Episodes Jellyfin can't number: Sonarr renames the files (only with --rename)."""
    want = collections.defaultdict(set)
    for b in bad:
        if "no episode number" in b["problems"] and b["sonarr_series"]:
            want[b["sonarr_series"]].add(b["item"]["Path"])
    if not want:
        return False
    n = sum(map(len, want.values()))
    if not c.rename:
        log.append(f"{n} episode files Jellyfin can't number (pass --rename to have Sonarr rename them)")
        return False
    if not c.son("/config/naming").get("renameEpisodes"):
        log.append(f"{n} episode files Jellyfin can't number, but renaming is off in Sonarr "
                   "(Settings > Media Management > Rename Episodes)")
        return False
    cmds = []
    for sid, paths in want.items():
        root = c.jfpath(c.son(f"/series/{sid}")["path"])
        # Sonarr gives the existing path relative to the show's folder
        ids = [r["episodeFileId"] for r in c.son("/rename", seriesId=sid)
               if f"{root}/{r['existingPath']}" in paths or c.jfpath(r["existingPath"]) in paths]
        log.append(f"Sonarr renames {len(ids)} files in show {sid}")
        if ids and not dry:
            cmds.append(c.son("/command", "POST", {"name": "RenameFiles", "seriesId": sid, "files": ids})["id"])
    if cmds and not wait_cmds(c, cmds):
        log.append("  Sonarr hasn't finished renaming yet (its command queue is busy); the next run picks it up")
    c.eps.clear()
    return bool(cmds)


def fix_refresh(c, bad, dry, log):
    n = 0
    for b in bad:
        i = b["item"]
        if i.get("LockData") or not (set(b["problems"]) - {"wrong match", "no match", "no episode number"}):
            continue
        n += 1
        if not dry:
            try:
                c.jf(f"/Items/{i['Id']}/Refresh", "POST", metadataRefreshMode="FullRefresh",
                     imageRefreshMode="FullRefresh", replaceAllMetadata="false", replaceAllImages="false")
            except urllib.error.HTTPError as e:
                log.append(f"refresh {label(i)} failed: HTTP {e.code}")
    if n:
        log.append(f"re-fetch metadata for {n} items")


def fill_from_arrs(c, bad, movie_by_dir, user, dry, log):
    for b in bad:
        i = b["item"]
        if i.get("LockData"):
            continue
        locked, src = set(i.get("LockedFields") or []), None
        if i["Type"] == "Episode" and b["sonarr_series"]:
            eps = sonarr_episodes(c, b["sonarr_series"]).get((i.get("Path") or "").rstrip("/"), [])
            if len(eps) == 1:
                e = eps[0]
                src = {"Name": e.get("title"), "Overview": e.get("overview"), "PremiereDate": e.get("airDateUtc"),
                       "IndexNumber": e.get("episodeNumber"), "ParentIndexNumber": e.get("seasonNumber")}
        elif i["Type"] == "Movie":
            m = movie_by_dir.get(os.path.dirname(i.get("Path") or ""))
            if m:
                src = {"Overview": m.get("overview"),
                       "PremiereDate": m.get("inCinemas") or m.get("digitalRelease") or m.get("physicalRelease")}
        if not src:
            continue
        full = c.jf(f"/Items/{i['Id']}", userId=user)
        change = {}
        if "placeholder title" in b["problems"] and src.get("Name") and "Name" not in locked \
                and not re.fullmatch(r"(Episode|TBA)\s*\d*", src["Name"], re.I):
            change["Name"] = src["Name"]
        ov = (full.get("Overview") or "").strip()
        if "Overview" not in locked:
            if not ov and src.get("Overview"):
                change["Overview"] = src["Overview"]
            elif ov and HTML.search(ov):
                change["Overview"] = html.unescape(re.sub(r"<[^>]+>", " ", ov)).strip()
        if full.get("IndexNumber") is None and src.get("IndexNumber") is not None:
            change["IndexNumber"] = src["IndexNumber"]
            change["ParentIndexNumber"] = src["ParentIndexNumber"]
        if not full.get("PremiereDate") and src.get("PremiereDate"):
            change["PremiereDate"] = src["PremiereDate"]
            change["ProductionYear"] = int(src["PremiereDate"][:4])
        if change:
            log.append(f"fill {label(i)}: {', '.join(change)} from {'Sonarr' if i['Type'] == 'Episode' else 'Radarr'}")
            if not dry:
                full.update(change)
                try:
                    c.jf(f"/Items/{i['Id']}", "POST", full)
                except urllib.error.HTTPError as e:
                    log.append(f"  failed: HTTP {e.code}")


# ── run ──

def count(bad):
    return collections.Counter(p for b in bad for p in b["problems"])


def run(c, dry, report_path, verbose):
    users = c.jf("/Users")
    user = next((u["Id"] for u in users if u.get("Policy", {}).get("IsAdministrator")), users[0]["Id"])
    log = []
    items, bad, movies = scan(c)
    before = count(bad)
    print(f"{len(items)} films, shows and episodes; {len(bad)} with problems: "
          + (", ".join(f"{n} {p}" for p, n in before.most_common()) or "none"))
    if dry or verbose:
        for b in bad:
            print(f"  {label(b['item'])}: {', '.join(b['problems'])}")
    if bad:
        fix_matches(c, bad, dry, log)
        renamed = fix_names(c, bad, dry, log)
        if not dry and (renamed or any({"wrong match", "no match"} & set(b["problems"]) for b in bad)):
            if renamed:
                c.jf("/Library/Refresh", "POST")
            time.sleep(c.settle)
            items, bad, movies = scan(c)
        fix_refresh(c, bad, dry, log)
        if not dry and bad:
            time.sleep(c.settle)
            items, bad, movies = scan(c)
        fill_from_arrs(c, bad, movies, user, dry, log)
        if not dry and bad:
            time.sleep(10)
            items, bad, movies = scan(c)
    for line in log:
        print(" ", line)
    if dry:
        return
    after = count(bad)
    report = {
        "made": datetime.datetime.now().isoformat(timespec="seconds"), "version": __version__,
        "checked": len(items), "before": dict(before), "after": dict(after), "done": log,
        "still_wrong": [{"item": label(b["item"]), "id": b["item"]["Id"], "path": b["item"].get("Path"),
                         "problems": b["problems"]} for b in bad],
    }
    if report_path:
        with open(report_path + ".tmp", "w", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=1)
        os.replace(report_path + ".tmp", report_path)
    print(f"{sum(before.values())} problems before, {sum(after.values())} after; "
          f"{len(bad)} items still have some" + (f" (see {report_path})" if report_path else "") + ".")


def main(argv=None):
    e = os.environ.get
    ap = argparse.ArgumentParser(prog="jellymend", description="Find and fix bad metadata in Jellyfin.")
    ap.add_argument("command", choices=["check", "fix"], help="check: report only; fix: report and fix")
    ap.add_argument("--jellyfin-url", default=e("JELLYFIN_URL", "http://localhost:8096"))
    ap.add_argument("--jellyfin-api-key", default=e("JELLYFIN_API_KEY"))
    ap.add_argument("--sonarr-url", default=e("SONARR_URL"))
    ap.add_argument("--sonarr-api-key", default=e("SONARR_API_KEY"))
    ap.add_argument("--radarr-url", default=e("RADARR_URL"))
    ap.add_argument("--radarr-api-key", default=e("RADARR_API_KEY"))
    ap.add_argument("--path-map", action="append", metavar="ARR_PATH=JELLYFIN_PATH",
                    help="map an arr path prefix to Jellyfin's (repeatable)")
    ap.add_argument("--rename", action="store_true",
                    help="let Sonarr rename episode files Jellyfin can't number (needs renaming on in Sonarr)")
    ap.add_argument("--report", default="jellymend-report.json", help="where to write the report ('' for none)")
    ap.add_argument("--settle", type=int, default=90, help="seconds to let Jellyfin finish refreshing (default 90)")
    ap.add_argument("-v", "--verbose", action="store_true", help="list every problem found")
    ap.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    args = ap.parse_args(argv)
    if not args.jellyfin_api_key:
        ap.error("a Jellyfin API key is needed (JELLYFIN_API_KEY or --jellyfin-api-key)")
    try:
        run(Ctx(args), args.command == "check", args.report, args.verbose)
    except urllib.error.URLError as err:
        sys.exit(f"Can't reach {getattr(err, 'url', '') or 'a server'}: {err}")


if __name__ == "__main__":
    main()
