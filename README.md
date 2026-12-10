# TVmaze Local Guide

`tvmaze_lookup.py` starts a local, interactive TVmaze web app at
`http://127.0.0.1:8765` and opens it in your default browser. It uses TVmaze's
public API without an API key; Python serves the UI and proxies/caches API
requests so the browser does not call TVmaze directly.

## Run

```powershell
python -m pip install -r requirements.txt
python .\tvmaze_lookup.py
```

The app starts without CLI prompts. The PyCharm console prints the local URL.
Press `Ctrl+C` in that console to stop the server.

## Features

- Search shows with live suggestions; look up IMDb/TheTVDB IDs and TVmaze or
  IMDb URLs; get fuzzy title suggestions and matching people/credits.
- Compare alternate show versions, then filter and sort results by status,
  genre, type, and rating.
- Open a show dashboard with cast, alternate titles, episode guide, season
  rating chart, episode countdown, Markdown copy, and CSV export.
- Keep recent searches and a pinned watchlist in browser local storage.
- Explore cast credits and today's broadcast or streaming schedule.
- Pick a random show with optional genre and minimum-rating filters.

TVmaze's `webChannel` field describes its own streaming-channel listing; it
does not guarantee current regional streaming rights or catalog availability.
Regional availability depends on the country metadata TVmaze provides.

The app links show, person, episode, and schedule entries to their TVmaze
records, and labels locally calculated values such as title similarity,
season-rating averages, and episode countdowns. TVmaze is the app's data
source, not an independent fact-check: attribution does not verify that its
records are complete, current, or accurate. Missing fields are omitted or
identified as not listed by TVmaze.

The interface uses a System 7 and NCSA Mosaic-inspired browser frame, a
textured early-web portal with an original rainbow television emblem, classic
menu-bar navigation, and retro episode and schedule tables. Search, schedule,
random discovery, filters, source links, cast details, and exports remain
available from the Mosaic toolbar, menus, and portal links. This is a new
front-end treatment; the Python API proxy, cache, search, and TVmaze endpoints
are unchanged.

## Configuration

Edit `tvmaze_config.py` to change the server address, API timeout/retry behavior,
10-minute response-cache lifetime, result limits, and schedule countries.
