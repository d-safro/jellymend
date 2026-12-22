# Jellymend

Find and fix bad metadata in [Jellyfin](https://jellyfin.org), using Sonarr and Radarr as the source of truth.

Jellymend checks every film, show and episode in your Jellyfin libraries and fixes what it can:

| Problem | Fix |
|---|---|
| Film or show matched to the wrong title (its TMDB/TVDB id differs from the one Radarr/Sonarr has for that folder), or not matched at all | Re-identified in Jellyfin with the arr's id |
| Episode Jellyfin can't number (raw release file names like `[Group]Show_-_Arc_05_[1080p].mkv`) | Episode number taken from Sonarr; with `--rename`, Sonarr also renames the files to its naming format |
| No description, no date, no poster, or HTML in the description | Jellyfin re-fetches the item (filling gaps only) |
| Placeholder episode title (`Episode 5`, a file name, the show's name) | Real title from Sonarr, unless the TV database really calls it that |
| Still missing after a re-fetch | Title, description and date copied from Sonarr/Radarr |

It never deletes anything, never replaces metadata Jellyfin already has, and leaves locked items and locked
fields alone. Whatever it can't fix is listed in a JSON report with the reason.

## Requirements

- Python 3.9 or newer (standard library only, nothing to install)
- A Jellyfin API key (Dashboard → API Keys)
- Optional: Sonarr and/or Radarr (v3 API) with API keys. Without them, Jellymend still finds problems and
  re-fetches metadata, but can't check matches or fill gaps.

## Usage

```sh
export JELLYFIN_URL=http://localhost:8096 JELLYFIN_API_KEY=...
export SONARR_URL=http://localhost:8989   SONARR_API_KEY=...
export RADARR_URL=http://localhost:7878   RADARR_API_KEY=...

python3 jellymend.py check      # list what's wrong and what would be done; changes nothing
python3 jellymend.py fix        # fix it, and write jellymend-report.json
```

Run `check` first and read what it would do.

| Option | |
|---|---|
| `--path-map ARR=JELLYFIN` | Jellyfin sees your media under a different path than the arrs (e.g. `--path-map /tv=/media/tv`). Repeatable. |
| `--rename` | Let Sonarr rename episode files Jellyfin can't number. Renaming must be enabled in Sonarr (Settings → Media Management). Off by default because it renames your files. |
| `--report FILE` | Where to write the report (default `jellymend-report.json`; `''` for none). |
| `--settle SECONDS` | How long to let Jellyfin finish refreshing before re-checking (default 90). |
| `-v` | List every problem found. |

Every setting can also be passed as a flag (`--jellyfin-api-key`, `--sonarr-url`, ...); flags override
environment variables.

## Running it regularly

A weekly cron job is enough:

```cron
30 4 * * 0  cd /path/to/jellymend && JELLYFIN_API_KEY=... SONARR_URL=... SONARR_API_KEY=... python3 jellymend.py fix
```

## How it decides

- **Matches**: a show's folder is matched to the Sonarr series with the same path, a film's folder to the Radarr
  movie with the same path. Only items Sonarr/Radarr know about are checked for matches.
- **Episodes**: an episode file is matched to the Sonarr episode(s) using that file. Numbers and titles are only
  copied when the file holds exactly one episode.
- **Order**: re-identify, rename, re-fetch, then fill from the arrs; the library is re-scanned between steps so
  each step only handles what the previous one didn't fix.

## License

[MIT](LICENSE)
