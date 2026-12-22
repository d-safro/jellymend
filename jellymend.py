#!/usr/bin/env python3
"""Jellymend: find and fix bad metadata in Jellyfin.

Checks every film, show and episode, and fixes in steps (each step is re-checked before the next):
  1. Wrong or missing match: a film or show whose TMDB/TVDB id isn't the one Radarr/Sonarr has for that
     folder -> re-identified in Jellyfin with the arr's id.
  2. Episodes Jellyfin can't number (raw release file names) -> with --rename, Sonarr renames the files to
     its naming format, then Jellyfin rescans.
  3. Missing description, date or poster, a placeholder title ("Episode 5", a file name, the show's name), or
     HTML in the description -> Jellyfin re-fetches the item (filling gaps only, never replacing).
  4. Still missing -> filled from the metadata databases, first one that has it: TMDB and OMDb/IMDb (with a
     free API key), TVmaze and AniList (no key needed), then Sonarr/Radarr. Episode numbers come from Sonarr,
     which knows which episode each file is. Text is only taken in the library's language.
Nothing is deleted, nothing Jellyfin already has is replaced, and locked items/fields are left alone.

Usage:
  jellymend.py check        list what's wrong and what would be done (changes nothing)
  jellymend.py fix          check and fix; writes a JSON report of what's still wrong

Configuration (environment variables or flags; everything but Jellyfin is optional):
  JELLYFIN_URL  JELLYFIN_API_KEY   (required)
  SONARR_URL    SONARR_API_KEY
  RADARR_URL    RADARR_API_KEY
  TMDB_API_KEY                     themoviedb.org (v3 key or v4 read token)
  OMDB_API_KEY                     omdbapi.com (IMDb data)
  --no-tvmaze / --no-anilist       don't ask these (they need no key)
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

__version__ = "1.1.0"

FIELDS = ("Overview,ProviderIds,Path,PremiereDate,ProductionYear,ImageTags,SeriesName,SeriesId,"
          "IndexNumber,ParentIndexNumber,LockedFields,LockData")
HTML = re.compile(r"<[a-z/!][^>]*>|&(#\d+|[a-z]+);", re.I)
UA = f"jellymend/{__version__} (+https://github.com/d-safro/jellymend)"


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
        self.src = Sources(args)

    def jfpath(self, p):
        """An arr path as Jellyfin sees it."""
        p = (p or "").rstrip("/")
        for a, j in self.maps:
            if p == a or p.startswith(a + "/"):
                return j + p[len(a):]
        return p


# ── metadata databases ──

def strip_html(t):
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", t or ""))).strip()


def fits_language(text, lang):
    """Is this text written in the library's language's script? (No Japanese titles in an English library.)"""
    letters = [ch for ch in text or "" if ch.isalpha()]
    if not letters:
        return False
    lang = (lang or "en").lower()[:2]
    if lang in ("ja", "zh", "ko"):
        return True
    if lang in ("ru", "uk", "be", "bg", "sr", "mk", "kk"):
        ok = sum("\u0400" <= ch <= "\u04ff" for ch in letters)
    elif lang in ("el",):
        ok = sum("\u0370" <= ch <= "\u03ff" for ch in letters)
    else:  # Latin-script languages
        ok = sum(ch < "\u0250" for ch in letters)
    return ok / len(letters) >= 0.8


class Web:
    """GET JSON from a public API, politely (a short pause between calls, a few retries on rate limits)."""

    def __init__(self, gap=0.6):
        self.gap, self.last, self.cache = gap, 0.0, {}

    def get(self, url, headers=None, body=None):
        key = (url, json.dumps(body) if body else None)
        if key in self.cache:
            return self.cache[key]
        out = None
        for attempt in range(3):
            wait = self.last + self.gap - time.time()
            if wait > 0:
                time.sleep(wait)
            self.last = time.time()
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json",
                                                       **({"Content-Type": "application/json"} if body else {}),
                                                       **(headers or {})},
                                         data=json.dumps(body).encode() if body else None)
            try:
                with urllib.request.urlopen(req, timeout=30) as r:
                    out = json.loads(r.read() or b"null")
                break
            except urllib.error.HTTPError as e:
                if e.code == 429:
                    time.sleep(10 * (attempt + 1))
                    continue
                break
            except (urllib.error.URLError, TimeoutError, ValueError):
                break
        self.cache[key] = out
        return out


class Sources:
    """The metadata databases, asked in order; each field comes from the first that has it."""

    def __init__(self, args):
        self.web = Web()
        self.tmdb_key = args.tmdb_api_key
        self.omdb_key = args.omdb_api_key
        self.tvmaze = not args.no_tvmaze
        self.anilist = not args.no_anilist
        self.names = [n for n, on in (("TMDB", self.tmdb_key), ("OMDb", self.omdb_key),
                                      ("TVmaze", self.tvmaze), ("AniList", self.anilist)) if on]
        self._maze = {}

    # TMDB
    def _tmdb(self, path, lang, **q):
        if not self.tmdb_key:
            return None
        hdr = {}
        if len(self.tmdb_key) > 40:  # v4 read access token
            hdr["Authorization"] = f"Bearer {self.tmdb_key}"
        else:
            q["api_key"] = self.tmdb_key
        q["language"] = lang
        return self.web.get(f"https://api.themoviedb.org/3{path}?{urllib.parse.urlencode(q)}", hdr)

    def _tmdb_tv_id(self, ids, lang):
        if ids.get("Tmdb"):
            return ids["Tmdb"]
        for src, ext in (("Tvdb", "tvdb_id"), ("Imdb", "imdb_id")):
            if ids.get(src):
                r = self._tmdb(f"/find/{ids[src]}", lang, external_source=ext) or {}
                if r.get("tv_results"):
                    return r["tv_results"][0]["id"]
        return None

    # OMDb (IMDb data)
    def _omdb(self, **q):
        if not self.omdb_key:
            return None
        r = self.web.get("https://www.omdbapi.com/?" + urllib.parse.urlencode({**q, "apikey": self.omdb_key}))
        return r if r and r.get("Response") == "True" else None

    @staticmethod
    def _omdb_date(d):
        try:
            return datetime.datetime.strptime(d, "%d %b %Y").strftime("%Y-%m-%dT00:00:00Z")
        except (TypeError, ValueError):
            return None

    # TVmaze
    def _maze_show(self, ids):
        k = (ids.get("Tvdb"), ids.get("Imdb"))
        if k not in self._maze:
            show = None
            if self.tvmaze:
                if ids.get("Tvdb"):
                    show = self.web.get(f"https://api.tvmaze.com/lookup/shows?thetvdb={ids['Tvdb']}")
                if not show and ids.get("Imdb"):
                    show = self.web.get(f"https://api.tvmaze.com/lookup/shows?imdb={ids['Imdb']}")
            self._maze[k] = show
        return self._maze[k]

    # AniList (anime): by title and year only, so it's only used when they both match
    def _anilist(self, title, year, movie):
        if not self.anilist or not title:
            return None
        q = ("query($s:String,$f:MediaFormat){Media(search:$s,type:ANIME,format:$f){title{romaji english native}"
             " synonyms seasonYear startDate{year month day} description(asHtml:false)}}")
        r = self.web.get("https://graphql.anilist.co", body={"query": q, "variables": {
            "s": title, "f": "MOVIE" if movie else None}})
        m = ((r or {}).get("data") or {}).get("Media")
        if not m or not year:
            return None
        start = (m.get("startDate") or {}).get("year") or m.get("seasonYear")
        names = {(m["title"].get(k) or "").lower() for k in ("romaji", "english", "native")} | \
                {x.lower() for x in m.get("synonyms") or []}
        if start != year or title.lower() not in names:
            return None
        return m

    # what each kind of item can get
    def episode(self, ids, season, number, lang):
        """Candidates for one episode: [(source, {"Name", "Overview", "PremiereDate"}), ...]"""
        out = []
        if season is None or number is None:
            return out
        tv = self._tmdb_tv_id(ids, lang) if self.tmdb_key else None
        if tv:
            e = self._tmdb(f"/tv/{tv}/season/{season}/episode/{number}", lang)
            if e and e.get("id"):
                out.append(("TMDB", {"Name": e.get("name"), "Overview": e.get("overview"),
                                     "PremiereDate": e.get("air_date")}))
        if ids.get("Imdb") and self.omdb_key:
            e = self._omdb(i=ids["Imdb"], Season=season, Episode=number, plot="full")
            if e:
                out.append(("OMDb", {"Name": e.get("Title"), "Overview": e.get("Plot") if e.get("Plot") != "N/A"
                                     else None, "PremiereDate": self._omdb_date(e.get("Released"))}))
        show = self._maze_show(ids)
        if show and show.get("id"):
            e = self.web.get(f"https://api.tvmaze.com/shows/{show['id']}/episodebynumber?"
                             f"season={season}&number={number}")
            if e and e.get("id"):
                out.append(("TVmaze", {"Name": e.get("name"), "Overview": strip_html(e.get("summary")),
                                       "PremiereDate": e.get("airdate")}))
        return out

    def title(self, kind, ids, name, year, lang):
        """Candidates for a film or a show."""
        out = []
        if self.tmdb_key:
            if kind == "Movie":
                tid = ids.get("Tmdb")
                if not tid and ids.get("Imdb"):
                    r = self._tmdb(f"/find/{ids['Imdb']}", lang, external_source="imdb_id") or {}
                    tid = (r.get("movie_results") or [{}])[0].get("id")
                m = self._tmdb(f"/movie/{tid}", lang) if tid else None
                if m and m.get("id"):
                    out.append(("TMDB", {"Overview": m.get("overview"), "PremiereDate": m.get("release_date")}))
            else:
                tv = self._tmdb_tv_id(ids, lang)
                m = self._tmdb(f"/tv/{tv}", lang) if tv else None
                if m and m.get("id"):
                    out.append(("TMDB", {"Overview": m.get("overview"), "PremiereDate": m.get("first_air_date")}))
        if ids.get("Imdb") and self.omdb_key:
            m = self._omdb(i=ids["Imdb"], plot="full")
            if m:
                out.append(("OMDb", {"Overview": m.get("Plot") if m.get("Plot") != "N/A" else None,
                                     "PremiereDate": self._omdb_date(m.get("Released"))}))
        if kind == "Series":
            show = self._maze_show(ids)
            if show:
                out.append(("TVmaze", {"Overview": strip_html(show.get("summary")),
                                       "PremiereDate": show.get("premiered")}))
        a = self._anilist(name, year, kind == "Movie")
        if a:
            d = a.get("startDate") or {}
            date = f"{d['year']:04d}-{d['month']:02d}-{d['day']:02d}" if d.get("year") and d.get("month") \
                and d.get("day") else None
            out.append(("AniList", {"Overview": strip_html((a.get("description") or "").replace("<br>", " ")),
                                    "PremiereDate": date}))
        return out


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


def library_languages(c):
    """[(folder, metadata language)] for each Jellyfin library, longest folder first."""
    default = "en"
    try:
        default = c.jf("/System/Configuration").get("PreferredMetadataLanguage") or "en"
    except urllib.error.HTTPError:
        pass
    out = []
    for lib in c.jf("/Library/VirtualFolders"):
        lang = (lib.get("LibraryOptions") or {}).get("PreferredMetadataLanguage") or default
        out += [(loc.rstrip("/"), lang) for loc in lib.get("Locations") or []]
    return sorted(out, key=lambda x: -len(x[0])), default


def language_of(path, langs):
    libs, default = langs
    return next((lang for loc, lang in libs if (path or "").startswith(loc + "/")), default)


def usable_date(d):
    return bool(d) and bool(re.match(r"\d{4}-\d{2}-\d{2}", d)) and d[:4] > "1800"


def fill_missing(c, bad, movie_by_dir, user, dry, log):
    """Fill what's still missing from the metadata databases, then from Sonarr/Radarr."""
    langs = library_languages(c)
    series_ids = {}
    for b in bad:
        i = b["item"]
        if i.get("LockData"):
            continue
        locked = set(i.get("LockedFields") or [])
        lang = language_of(i.get("Path"), langs)
        cands, number = [], {}
        arr = None
        if i["Type"] == "Episode":
            if b["sonarr_series"]:
                eps = sonarr_episodes(c, b["sonarr_series"]).get((i.get("Path") or "").rstrip("/"), [])
                if len(eps) == 1:
                    e = eps[0]
                    number = {"IndexNumber": e.get("episodeNumber"), "ParentIndexNumber": e.get("seasonNumber")}
                    arr = {"Name": e.get("title"), "Overview": e.get("overview"), "PremiereDate": e.get("airDateUtc")}
            season = i.get("ParentIndexNumber") if i.get("IndexNumber") is not None else number.get("ParentIndexNumber")
            num = i.get("IndexNumber") if i.get("IndexNumber") is not None else number.get("IndexNumber")
            sid = i.get("SeriesId")
            if sid and sid not in series_ids:
                series_ids[sid] = (c.jf("/Items", Ids=sid, Fields="ProviderIds")["Items"] or [{}])[0].get("ProviderIds") or {}
            cands = c.src.episode(series_ids.get(sid) or {}, season, num, lang)
            if arr:
                cands.append(("Sonarr", arr))
        else:
            cands = c.src.title(i["Type"], i.get("ProviderIds") or {}, i.get("Name"), i.get("ProductionYear"), lang)
            if i["Type"] == "Movie":
                m = movie_by_dir.get(os.path.dirname(i.get("Path") or ""))
                if m:
                    cands.append(("Radarr", {"Overview": m.get("overview"),
                                             "PremiereDate": m.get("inCinemas") or m.get("digitalRelease")
                                             or m.get("physicalRelease")}))
        if not cands and not number:
            continue
        full = c.jf(f"/Items/{i['Id']}", userId=user)
        change, used = {}, []

        def first(field, ok):
            for name, d in cands:
                v = (d.get(field) or "").strip() if isinstance(d.get(field), str) else d.get(field)
                if v and ok(v):
                    used.append(name)
                    return v
            return None

        if "placeholder title" in b["problems"] and "Name" not in locked:
            v = first("Name", lambda t: fits_language(t, lang) and not re.fullmatch(
                r"(Episode|TBA|TBD)\s*#?\d*", t, re.I) and t.lower() != (i.get("SeriesName") or "").lower())
            if v:
                change["Name"] = v
        ov = (full.get("Overview") or "").strip()
        if "Overview" not in locked:
            if not ov:
                v = first("Overview", lambda t: len(t) > 15 and fits_language(t, lang))
                if v:
                    change["Overview"] = v
            elif HTML.search(ov):
                change["Overview"] = strip_html(ov)
        if full.get("IndexNumber") is None and number.get("IndexNumber") is not None:
            change.update(number)
            used.append("Sonarr")
        if not full.get("PremiereDate"):
            v = first("PremiereDate", usable_date)
            if v:
                change["PremiereDate"] = v[:10] + "T00:00:00.0000000Z" if len(v) == 10 else v
                change["ProductionYear"] = int(v[:4])
        if change:
            log.append(f"fill {label(i)}: {', '.join(change)} from {', '.join(dict.fromkeys(used)) or 'cleanup'}")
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
    print("Sources: " + ", ".join(c.src.names + [n for n, on in (("Sonarr", c.son), ("Radarr", c.rad)) if on]))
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
        fill_missing(c, bad, movies, user, dry, log)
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
    ap.add_argument("--tmdb-api-key", default=e("TMDB_API_KEY"), help="themoviedb.org key (v3 key or v4 token)")
    ap.add_argument("--omdb-api-key", default=e("OMDB_API_KEY"), help="omdbapi.com key (IMDb data)")
    ap.add_argument("--no-tvmaze", action="store_true", help="don't ask TVmaze")
    ap.add_argument("--no-anilist", action="store_true", help="don't ask AniList")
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
