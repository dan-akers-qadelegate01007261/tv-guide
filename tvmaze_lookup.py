"""Serve an interactive TVmaze guide locally using Python's built-in HTTP server."""

import datetime
import difflib
import json
import math
import random
import re
import time
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

import requests

import tvmaze_config as config


_response_cache = {}


def fetch_tvmaze(path, params=None):
    """Fetch and cache a TVmaze response, retrying bounded rate-limit responses."""
    cache_key = (path, json.dumps(params or {}, sort_keys=True, separators=(",", ":")))
    now = time.time()
    for expired_key, (created_at, _) in list(_response_cache.items()):
        if now - created_at >= config.CACHE_TTL_SECONDS:
            del _response_cache[expired_key]
    cached = _response_cache.get(cache_key)
    if cached and now - cached[0] < config.CACHE_TTL_SECONDS:
        return cached[1]

    url = f"{config.API_ROOT}{path}"
    for attempt in range(config.RATE_LIMIT_RETRIES + 1):
        try:
            response = requests.get(
                url, params=params, timeout=config.REQUEST_TIMEOUT_SECONDS
            )
            if response.status_code == 429 and attempt < config.RATE_LIMIT_RETRIES:
                try:
                    delay = min(
                        max(float(response.headers.get("Retry-After", config.RETRY_AFTER_DEFAULT_SECONDS)),
                            config.RETRY_AFTER_MIN_SECONDS),
                        config.RETRY_AFTER_MAX_SECONDS,
                    )
                except (TypeError, ValueError):
                    delay = config.RETRY_AFTER_DEFAULT_SECONDS
                time.sleep(delay)
                continue
            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, (dict, list)):
                raise ValueError("TVmaze returned an unexpected response.")
            _response_cache[cache_key] = (time.time(), payload)
            return payload
        except requests.exceptions.Timeout as error:
            raise UpstreamError("TVmaze request timed out. Please try again.", 504) from error
        except requests.exceptions.ConnectionError as error:
            raise UpstreamError("Could not connect to TVmaze. Check your internet connection.", 502) from error
        except requests.exceptions.HTTPError as error:
            status = error.response.status_code if error.response is not None else 502
            if status == 429:
                raise UpstreamError("TVmaze is rate-limiting requests. Wait a moment and retry.", 429) from error
            raise UpstreamError(f"TVmaze returned HTTP {status}.", 502) from error
        except (requests.exceptions.RequestException, ValueError) as error:
            raise UpstreamError(f"Could not read the TVmaze response: {error}", 502) from error
    raise UpstreamError("TVmaze could not complete the request.", 502)


class UpstreamError(Exception):
    """Carry a user-safe TVmaze error and its HTTP status to the local API."""

    def __init__(self, message, status):
        """Store the user-facing message and status code for an upstream failure."""
        super().__init__(message)
        self.status = status


def as_dict(value):
    """Return a dictionary for valid objects, or an empty dictionary for missing data."""
    return value if isinstance(value, dict) else {}


def as_list(value):
    """Return a list for valid arrays, or an empty list for missing data."""
    return value if isinstance(value, list) else []


def country_label(show):
    """Find a show country through its network or web-channel metadata."""
    for source in (as_dict(show.get("network")), as_dict(show.get("webChannel"))):
        country = as_dict(source.get("country"))
        if country.get("name"):
            return str(country["name"])
    return "Country unknown"


def channel_label(show):
    """Return the network or streaming-channel name without assuming either exists."""
    network = as_dict(show.get("network"))
    web_channel = as_dict(show.get("webChannel"))
    return str(network.get("name") or web_channel.get("name") or "Channel unknown")


def show_year(show):
    """Extract a premiere year for compact cards and comparison pills."""
    premiered = show.get("premiered")
    return premiered[:4] if isinstance(premiered, str) and len(premiered) >= 4 else "Year unknown"


def normalize_query(query):
    """Remove years, season labels, punctuation, and generic words for fallback searches."""
    cleaned = re.sub(r"\b(?:19|20)\d{2}\b", " ", query.casefold())
    cleaned = re.sub(r"\bseason\s+\d+\b", " ", cleaned)
    cleaned = re.sub(r"[^\w\s]", " ", cleaned)
    words = [
        word for word in re.sub(r"\s+", " ", cleaned).split()
        if word not in config.SEARCH_STOP_WORDS
    ]
    return words


def score_match(query, show):
    """Calculate fuzzy title similarity between the user's query and a show."""
    title = str(as_dict(show).get("name") or "")
    return difflib.SequenceMatcher(
        None, re.sub(r"\W+", "", query.casefold()), re.sub(r"\W+", "", title.casefold())
    ).ratio()


def detect_external_id(query):
    """Recognize IMDb, TVmaze, and TheTVDB identifiers in plain text or URLs."""
    value = query.strip()
    parsed = urlparse(value if "://" in value else "")
    value = unquote(f"{parsed.netloc}{parsed.path}" if parsed.netloc else value)

    imdb = re.search(r"\btt\d+\b", value, re.IGNORECASE)
    if imdb:
        return "imdb", imdb.group(0).lower()
    tvdb = re.search(r"(?:tvdb\s*:\s*|thetvdb\.com/(?:series|shows?)/)(\d+)", value, re.IGNORECASE)
    if tvdb:
        return "thetvdb", tvdb.group(1)
    tvmaze = re.search(r"tvmaze\.com/shows/(\d+)", value, re.IGNORECASE)
    if tvmaze:
        return "tvmaze", tvmaze.group(1)
    return None


def show_lookup_by_id(kind, identifier):
    """Resolve an external identifier directly to its TVmaze show record."""
    if kind == "tvmaze":
        return fetch_tvmaze(f"/shows/{identifier}")
    parameter = "imdb" if kind == "imdb" else "thetvdb"
    return fetch_tvmaze("/lookup/shows", {parameter: identifier})


def unique_shows(results, excluded_ids=()):
    """Extract unique show objects from TVmaze search results, preserving rank."""
    seen = set(excluded_ids)
    shows = []
    for result in as_list(results):
        show = as_dict(as_dict(result).get("show"))
        show_id = show.get("id")
        if show and show_id is not None and show_id not in seen:
            seen.add(show_id)
            shows.append(show)
    return shows


def search_people(query):
    """Search TVmaze people and return compact matches for linked cast credits."""
    payload = fetch_tvmaze("/search/people", {"q": query})
    people = []
    for result in as_list(payload)[:config.MAX_PEOPLE_RESULTS]:
        person = as_dict(as_dict(result).get("person"))
        if person.get("id") is not None:
            people.append(person)
    return people


def search_tvmaze(query, typeahead=False):
    """Search titles, resolve IDs, rank fuzzy suggestions, and search people in parallel."""
    query = query.strip()
    if not query:
        return {"query": query, "results": [], "did_you_mean": [], "people": []}

    identifier = detect_external_id(query)
    if identifier:
        try:
            show = show_lookup_by_id(*identifier)
            return {"query": query, "results": [show], "did_you_mean": [], "people": []}
        except UpstreamError as error:
            if error.status != 404:
                raise

    # Keep autocomplete light; full people and fuzzy searches run on submission.
    if typeahead:
        return {
            "query": query,
            "results": unique_shows(fetch_tvmaze("/search/shows", {"q": query}))[
                :config.MAX_SEARCH_RESULTS
            ],
            "did_you_mean": [],
            "people": [],
        }

    # Fetch title and people matches concurrently to keep actor-name searches responsive.
    with ThreadPoolExecutor(max_workers=2) as executor:
        shows_future = executor.submit(fetch_tvmaze, "/search/shows", {"q": query})
        people_future = executor.submit(search_people, query)
        show_payload = shows_future.result()
        people = people_future.result()

    direct_results = unique_shows(show_payload)
    if direct_results:
        return {
            "query": query,
            "results": direct_results[:config.MAX_SEARCH_RESULTS],
            "did_you_mean": [],
            "people": people,
        }

    words = normalize_query(query)
    fallback_shows = []
    fallback_terms = list(dict.fromkeys([" ".join(words), *words]))
    for term in fallback_terms[:config.MAX_FALLBACK_TERMS]:
        if not term or term.casefold() == query.casefold():
            continue
        fallback_shows.extend(
            unique_shows(fetch_tvmaze("/search/shows", {"q": term}),
                         (show.get("id") for show in fallback_shows))
        )

    # Rank broader TVmaze hits against the original phrase, not the fallback term.
    ranked = sorted(
        ((score_match(query, show), show) for show in fallback_shows),
        key=lambda item: (-item[0], str(item[1].get("name") or "").casefold()),
    )
    suggestions = [
        {"show": show, "similarity": round(score, 3)}
        for score, show in ranked[:config.MAX_SUGGESTIONS]
    ]
    return {
        "query": query,
        "results": [],
        "did_you_mean": suggestions,
        "people": people,
    }


def show_details(show_id):
    """Fetch show metadata, embedded episodes/cast, and alternate titles."""
    show = fetch_tvmaze(
        f"/shows/{show_id}", {"embed[]": ["episodes", "cast"]}
    )
    if not isinstance(show, dict):
        raise UpstreamError("TVmaze returned invalid show details.", 502)
    show["_akas"] = fetch_tvmaze(f"/shows/{show_id}/akas")
    return show


def person_details(person_id):
    """Fetch a person's profile and cast credits with embedded show information."""
    person = fetch_tvmaze(f"/people/{person_id}")
    credits = fetch_tvmaze(
        f"/people/{person_id}/castcredits", {"embed": "show"}
    )
    return {"person": person, "credits": credits}


def tonight_schedule(country, date):
    """Fetch broadcast and streaming schedules for the selected country and date."""
    broadcast = fetch_tvmaze("/schedule", {"country": country, "date": date})
    streaming = fetch_tvmaze("/schedule/web", {"date": date})
    return {"country": country, "date": date, "broadcast": broadcast, "streaming": streaming}


def random_show(genre="", minimum_rating=0):
    """Pick a random show from TVmaze's paged catalogue using optional filters."""
    genre = str(genre or "").strip().casefold()
    try:
        minimum_rating = max(0.0, min(10.0, float(minimum_rating or 0)))
    except (TypeError, ValueError):
        minimum_rating = 0.0
    if not math.isfinite(minimum_rating):
        minimum_rating = 0.0
    for _ in range(config.RANDOM_PAGE_ATTEMPTS):
        page = random.randint(0, config.RANDOM_MAX_PAGE)
        shows = as_list(fetch_tvmaze("/shows", {"page": page}))
        matching = []
        for show in shows:
            rating = as_dict(as_dict(show).get("rating")).get("average")
            try:
                rating = float(rating) if rating is not None else None
            except (TypeError, ValueError):
                rating = None
            genres = [str(item).casefold() for item in as_list(show.get("genres"))]
            if rating is not None and rating < minimum_rating:
                continue
            if genre and genre not in genres:
                continue
            matching.append(show)
        if matching:
            return random.choice(matching)
    raise UpstreamError("No shows matched those random-show filters. Try a lower rating or another genre.", 404)


def json_bytes(payload):
    """Serialize a local API response as UTF-8 JSON."""
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


class TVmazeHandler(BaseHTTPRequestHandler):
    """Serve the single-page app and local JSON proxy endpoints."""

    server_version = "TVmazeLocal/1.0"

    def do_GET(self):
        """Route browser requests to the app or the matching TVmaze proxy."""
        parsed = urlparse(self.path)
        if parsed.path == "/":
            self.send_html(APP_HTML)
            return
        if not parsed.path.startswith("/api/"):
            self.send_error(404, "Not found")
            return
        try:
            result = self.route_api(parsed.path, parse_qs(parsed.query))
            self.send_json(result)
        except UpstreamError as error:
            self.send_json({"error": str(error)}, error.status)
        except (TypeError, ValueError) as error:
            self.send_json({"error": f"Invalid request: {error}"}, 400)

    def route_api(self, path, query):
        """Dispatch a local API path to its TVmaze-backed service function."""
        if path == "/api/search":
            return search_tvmaze(
                first(query, "q"),
                typeahead=first(query, "typeahead") == "1",
            )
        if path == "/api/random":
            return random_show(first(query, "genre"), first(query, "min_rating"))
        if path == "/api/schedule":
            country = first(query, "country", "GB").upper()
            if country not in config.SCHEDULE_COUNTRIES:
                raise ValueError("Unsupported schedule country.")
            date = first(query, "date", datetime.date.today().isoformat())
            try:
                datetime.date.fromisoformat(date)
            except ValueError:
                raise ValueError("Date must use YYYY-MM-DD.")
            return tonight_schedule(country, date)
        if path.startswith("/api/show/"):
            show_id = path.rsplit("/", 1)[-1]
            if not show_id.isdigit():
                raise ValueError("Show ID must be numeric.")
            return show_details(show_id)
        if path.startswith("/api/person/"):
            person_id = path.rsplit("/", 1)[-1]
            if not person_id.isdigit():
                raise ValueError("Person ID must be numeric.")
            return person_details(person_id)
        raise UpstreamError("Unknown API endpoint.", 404)

    def send_json(self, payload, status=200):
        """Write a JSON API response with local CORS-independent caching headers."""
        body = json_bytes(payload)
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def send_html(self, page):
        """Serve the self-contained frontend page."""
        body = page.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format_string, *args):
        """Keep server logs concise and suppress noisy successful asset/API reads."""
        if len(args) >= 3 and str(args[2]).startswith(("4", "5")):
            super().log_message(format_string, *args)


def first(query, key, fallback=""):
    """Read the first value for a query key or return a default."""
    values = query.get(key, [])
    return values[0] if values else fallback


APP_HTML = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>TVmaze Guide</title>
<style>
:root{color-scheme:light;font:14px Geneva,Charcoal,"Courier New",monospace;color:#111;background:#b8b8b8}
*{box-sizing:border-box}body{margin:0;min-height:100vh;padding-top:27px;background:repeating-linear-gradient(135deg,#dedede 0,#e6e6e6 3px,#d8d8d8 6px,#e2e2e2 9px);color:#111}button,input,select{font:13px Geneva,Charcoal,"Courier New",monospace}button{cursor:pointer}
body.crt::after{content:"";position:fixed;inset:0;z-index:1000;pointer-events:none;background:repeating-linear-gradient(0deg,#0000 0 2px,#0002 3px 4px);opacity:.16}
a{color:#00e;text-decoration:underline}a:visited{color:#551a8b}hr{border:0;height:4px;background:linear-gradient(#777,#fff 40%,#888 60%,#eee);margin:14px 0}
.system-menu{position:fixed;z-index:80;top:0;left:0;right:0;height:27px;background:#fff;border-bottom:2px solid #000;display:flex;align-items:center;gap:0;padding:0 6px;font-size:13px;font-weight:bold;box-shadow:0 1px #777}
.rainbow-mark{width:27px;height:20px;display:inline-block;margin-right:4px;background:linear-gradient(0deg,#1e73be 0 16%,#b8298f 16% 32%,#e02424 32% 48%,#f37021 48% 64%,#f7d417 64% 80%,#4db848 80%);clip-path:polygon(15% 4%,84% 4%,100% 20%,100% 80%,84% 96%,15% 96%,0 80%,0 20%);border:1px solid #000}
.mac-menu{height:100%;padding:0 8px;border:0;background:transparent;font-weight:bold}.mac-menu:hover,.mac-menu[aria-expanded=true]{background:#000;color:#fff}.mac-menu-spacer{flex:1}.menu-clock{padding:0 7px;white-space:nowrap}.help-button{font-weight:bold;border:1px solid #000;border-radius:50%;width:18px;height:18px;padding:0;line-height:15px;background:#fff}
.menu-popover{position:fixed;z-index:90;top:26px;min-width:190px;background:#fff;border:1px solid #000;box-shadow:3px 3px #0006;padding:4px}.menu-popover button{display:block;width:100%;border:0;background:#fff;text-align:left;padding:6px}.menu-popover button:hover{background:#000;color:#fff}
.shell{width:min(1040px,calc(100% - 24px));height:calc(100vh - 45px);min-height:480px;margin:8px auto 10px;background:#c8c8c8;border:2px solid #111;box-shadow:2px 2px #777;display:flex;flex-direction:column;overflow:hidden}
.window-titlebar{height:25px;flex:none;position:relative;display:flex;align-items:center;justify-content:center;background:repeating-linear-gradient(0deg,#fff 0 1px,#b8b8b8 1px 2px);border-bottom:1px solid #111;font-weight:bold;user-select:none}.window-titlebar::before{content:"";position:absolute;left:5px;width:14px;height:14px;background:#eee;border:1px solid #111;box-shadow:inset 1px 1px #fff}.window-titlebar::after{content:"";position:absolute;right:5px;width:14px;height:14px;background:#eee;border:1px solid #111;box-shadow:inset 1px 1px #fff}.window-icon,.window-controls{display:none}.window-caption{background:#d0d0d0;padding:0 8px;position:relative;z-index:1}
.mosaic-toolbar{display:flex;align-items:center;gap:5px;min-height:39px;padding:4px;background:#d8d8d8;border-bottom:1px solid #777;flex:none}.activity-emblem{font-size:22px;width:32px;text-align:center;color:#164b91}.activity-emblem.busy{animation:globe-spin .8s linear infinite}@keyframes globe-spin{to{transform:rotate(360deg)}}
.mosaic-button,.primary,.secondary,.chip,.tab,.iconbtn,.version,.suggestion,.result,.schedule-item,.seasonbtn{border:2px outset #fff;border-right-color:#555;border-bottom-color:#555;border-radius:0;background:#d8d8d8;color:#111;padding:4px 8px;min-height:25px}.mosaic-button:active,.primary:active,.secondary:active,.chip:active,.tab:active,.version:active,.suggestion:active,.seasonbtn:active{border-style:inset}
button:focus-visible{outline:1px dotted #000;outline-offset:-4px}.mosaic-button{min-width:31px;font-size:16px}.quick-jump{max-width:145px;background:#fff;border:2px inset #777;padding:4px}.toolbar-search{display:flex;gap:4px;align-items:center;margin-left:auto;position:relative;min-width:220px}.toolbar-search input{width:min(240px,32vw);min-width:70px;height:25px;background:#fff;border:2px inset #777;padding:3px 6px}.toolbar-search .primary{min-width:55px}.suggestions{position:absolute;z-index:20;top:25px;right:0;left:0;background:#fff;border:2px groove #888;max-height:320px;overflow:auto}
.suggestion{width:100%;display:flex;gap:9px;align-items:center;text-align:left;padding:5px;background:#fff;border:0}.suggestion:hover{background:#e6e6ff}.suggestion img,.thumb{width:42px;height:56px;object-fit:cover;background:#eee;border:1px solid #000}.suggestion b,.suggestion small{display:block}.suggestion small{margin-top:3px}
.urlbar{display:flex;align-items:center;gap:6px;padding:3px 8px;background:#eee;border-bottom:1px solid #777;font-size:12px;flex:none}.urlbar strong{font-weight:bold}.url-text{white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.viewport{position:relative;flex:1;min-height:0;margin:4px;background:#aaa;border:2px inset #777;overflow:auto;scrollbar-color:#b8b8b8 #eee;scrollbar-width:auto}.canvas{min-height:100%;padding:14px;background:repeating-linear-gradient(135deg,#e1e1e1 0,#e8e8e8 2px,#dcdcdc 4px,#e6e6e6 6px);font:16px "Times New Roman",Garamond,Georgia,serif}
.portal{display:grid;grid-template-columns:minmax(155px,30%) 1fr;gap:14px;max-width:850px;margin:2px auto 18px;align-items:stretch}.portal-emblem{display:flex;justify-content:center;align-items:center;min-height:255px}.tv-logo{width:min(100%,240px);height:auto;filter:drop-shadow(3px 4px 1px #555)}.portal-bars{display:grid;grid-template-rows:repeat(6,1fr);gap:3px;padding:3px 0}.rainbow-bar{display:flex;align-items:center;min-height:36px;padding:3px 15px 3px 22px;color:#111;font:bold clamp(18px,3vw,27px) "Times New Roman",Garamond,serif;text-shadow:1px 1px 0 #fff,-1px -1px 0 #0006;clip-path:polygon(0 5%,97% 0,100% 17%,96% 26%,100% 41%,96% 54%,100% 69%,96% 83%,99% 100%,2% 94%,0 80%,3% 66%,0 50%,3% 35%,0 19%);box-shadow:inset 0 1px #fff8,inset 0 -2px #0003}.rainbow-bar:first-child{font-size:clamp(23px,3.8vw,34px);color:#004500}.rainbow-bar:nth-child(1){background:repeating-linear-gradient(175deg,#4db848,#4db848 11px,#5fca54 14px,#3a9c39 17px)}.rainbow-bar:nth-child(2){background:repeating-linear-gradient(177deg,#f7d417,#f7d417 11px,#ffe84d 14px,#e8b916 17px)}.rainbow-bar:nth-child(3){background:repeating-linear-gradient(178deg,#f37021,#f37021 11px,#ff8a35 14px,#d85a16 17px)}.rainbow-bar:nth-child(4){background:repeating-linear-gradient(177deg,#e02424,#e02424 11px,#f13f3f 14px,#ba1717 17px)}.rainbow-bar:nth-child(5){background:repeating-linear-gradient(178deg,#b8298f,#b8298f 11px,#d345aa 14px,#9e1d78 17px)}.rainbow-bar:nth-child(6){background:repeating-linear-gradient(177deg,#1e73be,#1e73be 11px,#398bd1 14px,#155a9a 17px)}.rainbow-bar.action{cursor:pointer}.rainbow-bar.action:hover{filter:brightness(1.12);text-decoration:underline}
.brand{font:bold 20px "Times New Roman",Georgia,serif;color:#111}.title{font:bold 25px "Times New Roman",Georgia,serif;margin:8px 0}.source-note{font:13px "Times New Roman",Georgia,serif;margin:8px 0}.muted{color:#444}.small{font-size:12px}.hidden{display:none!important}
.searchbox{position:relative;display:flex;gap:5px;max-width:650px;margin:8px 0;padding:5px;background:#ddd;border:1px solid #777}.searchbox input,.filters select,.filters input,.tools select,.tools input{background:#fff;border:2px inset #777;padding:4px;color:#111}.searchbox input{flex:1;min-width:0}.tools,.chips,.filters,.nav,.tagrow{display:flex;align-items:center;gap:6px;flex-wrap:wrap;margin:9px 0}.filters,.tools{background:#ddd;border:1px solid #888;padding:6px}.message{min-height:18px;font:13px "Courier New",monospace}
.card{margin:12px 0;padding:10px;border:1px solid #777;background:#e5e5e5;box-shadow:inset 1px 1px #fff}.card>h2,.card>h3{font:bold 21px "Times New Roman",Georgia,serif;margin:2px 0 9px}.versionstrip,.results,.grid,.episode-list,.schedule-list{display:grid;gap:8px}.versionstrip{grid-template-columns:repeat(auto-fit,minmax(210px,1fr))}.version{text-align:left}.results{grid-template-columns:repeat(auto-fit,minmax(230px,1fr))}
.sourced-card{border:1px solid #000;background:#fff;padding:7px}.result,.credit,.schedule-item{display:flex;width:100%;gap:9px;padding:4px;text-align:left;align-items:center}.result{border:0;background:transparent}button.result{border:1px solid #888;background:#eee;padding:5px}.source-link{display:inline-block;margin:5px;font:12px "Times New Roman",serif}.hero{display:grid;grid-template-columns:190px 1fr;gap:12px}.poster{width:100%;min-height:220px;max-height:300px;object-fit:cover;background:#eee;border:1px solid #000;padding:2px}.hero h2{font:bold 25px "Times New Roman",Georgia,serif;margin:0 0 9px}.pill{display:inline-block;border:1px solid #888;background:#eee;padding:3px 6px;margin:2px;font:13px "Times New Roman",serif}.rating{background:#ffffc8}.status{background:#d8f0d8}.facts{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:9px;margin:10px 0}.fact{border-top:2px groove #fff;padding-top:6px}.fact span,.fact strong{display:block}.fact span{font-size:12px;color:#444}.fact strong{margin-top:3px;overflow-wrap:anywhere}
.nav{border-bottom:2px groove #fff;padding-bottom:6px}.tab[aria-selected=true],.seasonbtn.active{background:#d5d5ff}.grid{grid-template-columns:repeat(auto-fit,minmax(170px,1fr))}.cast img{width:58px;height:58px;object-fit:cover;border:1px solid #000}.seasons{display:flex;gap:5px;flex-wrap:wrap;margin:9px 0}
.episode{background:#fff;border:1px solid #000}.episode:nth-child(even){background:#e8e8e8}.episode summary{padding:6px;cursor:pointer;font-weight:bold}.episodebody{padding:7px;color:#111}.chart{width:100%;height:160px;border:1px solid #000;background:#fff}#episodeList,#scheduleList{overflow-x:auto}.retro-table{width:100%;border-collapse:separate;border-spacing:1px;background:#555;font:15px "Times New Roman",Georgia,serif}.retro-table th{background:#d4d4d4;text-align:left;padding:6px;border:1px solid #fff}.retro-table td{padding:6px;border:1px solid #fff;background:#fff;vertical-align:top}.retro-table tbody tr:nth-child(even) td{background:#e8e8e8}
.drawer{position:fixed;z-index:50;top:50%;left:50%;transform:translate(-50%,-50%);width:min(680px,calc(100% - 24px));max-height:75vh;overflow:auto;background:#fff;border:2px solid #000;box-shadow:inset 0 0 0 2px #fff,inset 0 0 0 4px #000,4px 4px 0 #000;padding:14px}.drawer.open{display:block}.drawer:not(.open){display:none}.drawer>button#closeDrawer{float:right;border:3px double #000;background:#fff}.drawer h2{font:bold 20px "Times New Roman",serif}.shade{position:fixed;inset:0;background:#0005;z-index:49}
.status-progress{display:none;padding:3px;margin:3px 0;font:12px "Courier New",monospace}.status-progress.active{display:block;cursor:wait}.progress-track{display:inline-block}.retro-dialog{position:fixed;z-index:101;left:50%;top:50%;transform:translate(-50%,-50%);width:min(510px,calc(100% - 24px));max-height:80vh;overflow:auto;background:#fff;border:2px solid #000;box-shadow:inset 0 0 0 2px #fff,inset 0 0 0 4px #000,4px 4px 0 #000;padding:14px}.retro-dialog h2{font:bold 18px "Times New Roman",serif;text-align:center;border-bottom:1px solid #000;padding:0 0 7px}.dialog-content{padding:8px}.dialog-icon{font-size:29px;float:left;margin:0 12px 8px 0}.dialog-actions{display:flex;justify-content:center;gap:8px;clear:both;padding-top:10px}.dialog-actions button{min-width:78px;background:#fff;border:2px outset #fff}.dialog-actions button.default-button{border:3px double #000}
#dialogHost{position:fixed;inset:0;z-index:100;pointer-events:none}#dialogHost:not(:empty)::before{content:"";position:fixed;inset:0;background:#0005;pointer-events:auto}.portal-ad{width:min(450px,calc(100% - 24px))}.under-construction{display:flex;gap:10px;align-items:center;justify-content:space-between;flex-wrap:wrap;border-top:2px groove #fff;margin-top:12px;padding-top:7px;font:12px "Times New Roman",serif}.construction-badge{font-weight:bold;color:#0000ee;text-decoration:underline}.counter{display:flex;gap:2px}.counter span{background:#000;color:#0f0;font-weight:bold;padding:3px 4px;font-family:"Courier New",monospace}
.legacy-scrollbars{position:absolute;right:0;top:0;bottom:17px;width:17px;background:#d8d8d8;border-left:1px solid #777;display:flex;flex-direction:column;justify-content:space-between;align-items:center;color:#111;pointer-events:none}.legacy-scrollbars span{height:16px;width:15px;background:#ddd;border:2px outset #fff;text-align:center;font:12px monospace}.legacy-scrollbar-bottom{height:17px;background:#d8d8d8;border-top:1px solid #777;position:absolute;left:0;right:17px;bottom:0;color:#111;font:12px monospace;pointer-events:none}.canvas{padding-bottom:28px}
.menu-hotlist{max-height:65vh;overflow:auto}.menu-hotlist h3{margin:4px 0}.menu-hotlist button{display:block;width:100%;text-align:left;margin:3px 0}.help-mark{font:bold 17px Georgia}
@media(max-width:680px){.shell{width:calc(100% - 8px);height:calc(100vh - 36px);margin:4px auto}.mosaic-toolbar{flex-wrap:wrap}.toolbar-search{margin-left:0;flex:1 1 100%;min-width:0}.toolbar-search input{width:100%;flex:1}.portal{grid-template-columns:1fr;gap:5px}.portal-emblem{min-height:135px}.tv-logo{height:135px;width:auto}.portal-bars{gap:1px}.rainbow-bar{min-height:30px;font-size:19px}.rainbow-bar:first-child{font-size:24px}.canvas{padding:8px}.hero{grid-template-columns:1fr}.poster{max-width:210px}.system-menu{gap:0;padding:0 2px}.mac-menu{padding:0 4px;font-size:11px}.menu-clock{font-size:11px;padding:0 3px}.urlbar{font-size:10px}}
</style>
</head>
<body>
<header class="system-menu">
  <button class="rainbow-mark" id="appleMenu" aria-label="TVmaze menu" title="TVmaze"></button>
  <button class="mac-menu" data-menu="File">File</button><button class="mac-menu" data-menu="Edit">Edit</button><button class="mac-menu" data-menu="Options">Options</button><button class="mac-menu" data-menu="Navigate">Navigate</button><button class="mac-menu" data-menu="Annotate">Annotate</button><button class="mac-menu" data-menu="Hotlist">Hotlist</button>
  <span class="mac-menu-spacer"></span><span id="clock" class="menu-clock" aria-label="System clock">7:18 PM</span><button id="helpButton" class="help-button" aria-label="Help">?</button>
</header>
<div id="menuPopover" class="menu-popover hidden"></div>
<main class="shell">
  <div class="window-titlebar"><span class="window-caption">TVmaze Computer, Inc. — Mosaic</span></div>
  <div class="mosaic-toolbar">
    <span id="activityEmblem" class="activity-emblem" aria-label="Network activity">🌐</span>
    <button id="backButton" class="mosaic-button" title="Back" aria-label="Back">←</button><button id="forwardButton" class="mosaic-button" title="Forward" aria-label="Forward">→</button><button id="homeButton" class="mosaic-button" title="Home" aria-label="Home">⌂</button>
    <select id="quickJump" class="quick-jump" aria-label="Saved Watchlist / Recent Searches"><option value="">Hotlist / Recent...</option><optgroup label="Saved Hotlist" id="jumpWatchlist"></optgroup><optgroup label="Recent Searches" id="jumpRecent"></optgroup></select>
    <div class="toolbar-search">
      <button id="searchBtn" class="primary">Search</button><input id="query" type="search" placeholder="keyword" autocomplete="off" aria-label="Search a show, person, IMDb ID, or TVmaze URL">
      <div id="autocomplete" class="suggestions hidden"></div>
    </div>
  </div>
  <div class="urlbar"><strong>URL:</strong><span id="urlText" class="url-text">http://www.tvmaze.com/map?232,89</span></div>
  <div id="viewport" class="viewport">
    <div class="canvas" id="canvasContent">
      <section class="portal" aria-label="TVmaze navigation">
        <div class="portal-emblem" aria-hidden="true">
          <svg class="tv-logo" viewBox="0 0 220 230" role="img" aria-label="Rainbow television">
            <defs><clipPath id="screenClip"><rect x="22" y="46" width="176" height="148" rx="25"/></clipPath><linearGradient id="glass" x2="0" y2="1"><stop stop-color="#fff" stop-opacity=".48"/><stop offset=".45" stop-color="#fff" stop-opacity=".06"/><stop offset="1" stop-color="#000" stop-opacity=".25"/></linearGradient></defs>
            <path d="M75 43 105 13M121 39l34-29" fill="none" stroke="#333" stroke-width="8" stroke-linecap="round"/><rect x="14" y="39" width="192" height="168" rx="32" fill="#222" stroke="#111" stroke-width="5"/><g clip-path="url(#screenClip)"><rect x="22" y="46" width="176" height="25" fill="#4db848"/><rect x="22" y="71" width="176" height="25" fill="#f7d417"/><rect x="22" y="96" width="176" height="25" fill="#f37021"/><rect x="22" y="121" width="176" height="25" fill="#e02424"/><rect x="22" y="146" width="176" height="25" fill="#b8298f"/><rect x="22" y="171" width="176" height="23" fill="#1e73be"/><rect x="22" y="46" width="176" height="148" fill="url(#glass)"/></g><circle cx="185" cy="199" r="3" fill="#f5f5f5"/>
          </svg>
        </div>
        <div class="portal-bars">
          <div class="rainbow-bar">TVmaze Television, Inc.</div>
          <button class="rainbow-bar action" data-portal="search">Search Programs</button>
          <button class="rainbow-bar action" data-portal="tonight">What's On Tonight</button>
          <button class="rainbow-bar action" data-portal="people">Cast &amp; Crew Directory</button>
          <button class="rainbow-bar action" data-portal="hotlist">Saved Hotlist</button>
          <button class="rainbow-bar action" data-portal="random">Smorgasbord</button>
        </div>
      </section>
      <hr>
      <p class="source-note">Show, episode, schedule, and credit data are from <a href="https://www.tvmaze.com/" target="_blank" rel="noopener noreferrer">TVmaze</a>. Attribution is not independent verification. Calculated values are labeled.</p>
      <div id="progressBar" class="status-progress" role="status">⌛ <span class="progress-track">[■■■■□□□□□□]</span> Connecting to TVmaze...</div>
      <div id="message" class="message" role="status"></div>
      <div class="tools">
        <button id="randomBtn" class="secondary">Smorgasbord</button>
        <label>Genre <select id="randomGenre" aria-label="Random genre"><option value="">Any</option><option>Comedy</option><option>Drama</option><option>Science-Fiction</option><option>Thriller</option><option>Crime</option><option>Reality</option></select></label>
        <label>Min. rating <select id="randomRating" aria-label="Minimum random-show rating"><option value="0">Any</option><option value="7">7.0+</option><option value="8">8.0+</option></select></label>
      </div>
      <div id="recent" class="chips"></div><div id="watchlist" class="chips"></div>
      <section id="searchPanel" class="card hidden">
        <h2>Search Results</h2><div id="versions" class="versionstrip"></div>
        <div id="searchFilters" class="filters">
          <select id="statusFilter"><option value="">Any status</option><option>Running</option><option>Ended</option><option>To Be Determined</option></select>
          <select id="genreFilter"><option value="">Any genre</option></select>
          <select id="typeFilter"><option value="">Any type</option><option>Scripted</option><option>Reality</option><option>Documentary</option><option>Animation</option></select>
          <select id="ratingFilter"><option value="0">Any rating</option><option value="7">7.0+</option><option value="8">8.0+</option></select>
          <select id="sortFilter"><option value="relevance">Relevance</option><option value="rating">Highest rated</option><option value="newest">Newest premiere</option></select>
        </div>
        <div id="peopleResults"></div><div id="results" class="results"></div><div id="didYouMean"></div>
      </section>
      <nav class="nav"><button class="tab" data-page="show" aria-selected="true">Home</button><button class="tab" data-page="tonight" aria-selected="false">What's On Tonight</button></nav>
      <section id="showPage"></section>
      <section id="tonightPage" class="card hidden">
        <h2>What's On Tonight</h2>
        <div class="tools"><label>Country <select id="scheduleCountry"><option value="GB">UK</option><option value="US">US</option><option value="CA">Canada</option><option value="AU">Australia</option></select></label>
          <label>Date <input id="scheduleDate" type="date"></label><button id="scheduleLoad" class="primary">Load schedule</button>
          <button id="broadcastTab" class="tab" aria-selected="true">Broadcast</button><button id="streamTab" class="tab" aria-selected="false">Web / streaming</button></div>
        <p class="source-note">Schedule entries come from TVmaze for the selected date and country; listings are not independent confirmation of broadcast or availability.</p>
        <div id="scheduleList" class="schedule-list"></div>
      </section>
      <footer class="under-construction"><span class="construction-badge">TVmaze local guide · best viewed in Mosaic</span><span>Visitor counter:</span><span class="counter" aria-label="visitor counter"><span>0</span><span>0</span><span>4</span><span>2</span><span>0</span><span>9</span></span></footer>
    </div>
    <div class="legacy-scrollbars" aria-hidden="true"><span>▲</span><span>▤</span><span>▼</span></div><div class="legacy-scrollbar-bottom" aria-hidden="true">◀ ▤　　　　　　　　　　　　　　　　　　　　　　　　　　　　　　　　　　　　　　　　　▶</div>
  </div>
</main>
<div id="shade" class="shade hidden"></div><aside id="drawer" class="drawer"><button id="closeDrawer" class="secondary">Close</button><div id="drawerContent"></div></aside>
<div id="dialogHost"></div>
<div id="quickJumpData" class="hidden"></div>
<script>
"use strict";
const $ = selector => document.querySelector(selector);
const state = {results:[],suggestions:[],selected:null,episodes:[],schedule:null,scheduleMode:"broadcast",searchTimer:null,activeSeason:null,activeRequests:0,currentView:"home",filtersHidden:false,lastQuery:""};
const escapeHtml = value => String(value ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const object = value => value && typeof value === "object" && !Array.isArray(value) ? value : {};
const array = value => Array.isArray(value) ? value : [];
const rating = show => object(show.rating).average;
const year = show => typeof show.premiered === "string" ? `Premiere year ${show.premiered.slice(0,4)}` : "Premiere year not listed";
const channel = show => object(show.network).name || object(show.webChannel).name || "Channel not listed";
const country = show => object(object(show.network).country).name || object(object(show.webChannel).country).name || "Country not listed";
const showSource = show => show.id==null?"":`https://www.tvmaze.com/shows/${encodeURIComponent(show.id)}`;
const personSource = person => person.id==null?"":`https://www.tvmaze.com/people/${encodeURIComponent(person.id)}`;
const safeUrl = value => typeof value==="string"&&/^https?:\/\//i.test(value)?value:"";
const image = (value, size="medium") => safeUrl(object(value)[size] || object(value).original || "");
const placeholder = () => `data:image/svg+xml,${encodeURIComponent(`<svg xmlns="http://www.w3.org/2000/svg" width="220" height="300"><rect width="100%" height="100%" fill="#e6e6e6"/><rect x="5" y="5" width="210" height="290" fill="none" stroke="#111"/><text x="50%" y="50%" dominant-baseline="middle" text-anchor="middle" fill="#111" font-family="serif" font-size="15">Image not listed by TVmaze</text></svg>`)}`;
function updateLocation(path){$("#urlText").textContent=`http://www.tvmaze.com${path}`}
function setMessage(text){$("#message").textContent=text||"";if(text)$("#activityEmblem").title=text;else $("#activityEmblem").title="Network activity"}
async function api(path) {
  state.activeRequests++;$("#progressBar").classList.add("active");$("#activityEmblem").classList.add("busy");setMessage("Connecting to TVmaze...");
  try{
    const response = await fetch(path);
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || `Local server returned HTTP ${response.status}`);
    return data;
  }finally{
    state.activeRequests=Math.max(0,state.activeRequests-1);
    if(!state.activeRequests){$("#progressBar").classList.remove("active");$("#activityEmblem").classList.remove("busy");setMessage("")}
  }
}
function showDialog({title="TVmaze Explorer 98",icon="ℹ️",content="",buttons=[{label:"OK"}],className=""}){
  const host=$("#dialogHost"),dialog=document.createElement("section");dialog.className=`retro-dialog ${className}`;
  dialog.setAttribute("role","dialog");dialog.setAttribute("aria-modal","true");dialog.setAttribute("aria-label",title);
  dialog.innerHTML=`<h2>${escapeHtml(title)}</h2><div class="dialog-content"><span class="dialog-icon">${icon}</span>${content}</div><div class="dialog-actions">${buttons.map((button,index)=>`<button class="secondary ${index===0?"default-button":""}" data-dialog-button="${index}">${escapeHtml(button.label)}</button>`).join("")}</div>`;
  host.replaceChildren(dialog);
  dialog.querySelectorAll("[data-dialog-button]").forEach(button=>button.onclick=()=>{const callback=buttons[Number(button.dataset.dialogButton)].onClick;host.replaceChildren();callback?.()});
  dialog.querySelector("[data-dialog-button]")?.focus();
  dialog.addEventListener("keydown",event=>{if(event.key==="Escape")host.replaceChildren()});
  return dialog;
}
function showError(error){showDialog({title:"TVmaze Explorer Alert",icon:"🛑",content:`<p>${escapeHtml(error.message||String(error))}</p>`})}
function showPortalTip(){
  showDialog({title:"Welcome to TVmaze",icon:"ℹ️",className:"portal-ad",content:"<p>Welcome to the TVmaze Television portal. Select OK to find a random program, or Cancel to browse.</p>",buttons:[{label:"OK",onClick:()=>pickRandomShow()},{label:"Cancel"}]});
}
function saveList(key, value){localStorage.setItem(key,JSON.stringify(value))}
function loadList(key){try{return JSON.parse(localStorage.getItem(key)||"[]")}catch{return []}}
function renderChips(){
  const recent=loadList("tvmazeRecent");
  $("#recent").innerHTML=recent.length?`<span class="muted small">Recent:</span>`+recent.map((item,i)=>`<button class="chip recent-chip" data-index="${i}">${escapeHtml(item)} <span class="pillbutton" data-remove-recent="${i}">×</span></button>`).join(""):"";
  $("#watchlist").innerHTML=loadList("tvmazeWatchlist").length?`<span class="muted small">Watchlist:</span>`+loadList("tvmazeWatchlist").map(show=>`<button class="chip pin-chip" data-id="${escapeHtml(show.id)}">${escapeHtml(show.name)} <span class="pillbutton" data-remove-pin="${escapeHtml(show.id)}">×</span></button>`).join(""):"";
  $("#jumpWatchlist").innerHTML=loadList("tvmazeWatchlist").map(show=>`<option value="show:${escapeHtml(show.id)}">${escapeHtml(show.name||"Saved show")}</option>`).join("");
  $("#jumpRecent").innerHTML=recent.map((query,index)=>`<option value="recent:${index}">${escapeHtml(query)}</option>`).join("");
  document.querySelectorAll(".recent-chip").forEach(button=>button.onclick=e=>{if(e.target.dataset.removeRecent!==undefined){const list=loadList("tvmazeRecent");list.splice(Number(e.target.dataset.removeRecent),1);saveList("tvmazeRecent",list);renderChips()}else search(button.textContent.replace("×","").trim())});
  document.querySelectorAll(".pin-chip").forEach(button=>button.onclick=e=>{if(e.target.dataset.removePin){saveList("tvmazeWatchlist",loadList("tvmazeWatchlist").filter(show=>String(show.id)!==e.target.dataset.removePin));renderChips()}else loadShow(button.dataset.id)});
}
function rememberQuery(query){const list=loadList("tvmazeRecent").filter(item=>item!==query);saveList("tvmazeRecent",[query,...list].slice(0,8));renderChips()}
function togglePin(show){
  let list=loadList("tvmazeWatchlist");
  if(list.some(item=>String(item.id)===String(show.id)))list=list.filter(item=>String(item.id)!==String(show.id));
  else list.unshift({id:show.id,name:show.name,image:object(show.image).medium});
  saveList("tvmazeWatchlist",list);renderChips();renderShow(show);
}
function showCard(show){
  const poster=image(show.image)||placeholder();
  return `<div class="sourced-card"><button class="result" data-show="${escapeHtml(show.id)}"><img class="thumb" src="${escapeHtml(poster)}" onerror="this.src='${placeholder()}'"><span><b>${escapeHtml(show.name||"Title not listed")}</b><small class="muted">${escapeHtml(year(show))} · ${escapeHtml(channel(show))} · ${escapeHtml(country(show))}</small><small>${rating(show)==null?"Rating not listed":`★ ${escapeHtml(rating(show))}/10`}</small></span></button>${showSource(show)?`<a class="source-link" href="${escapeHtml(showSource(show))}" target="_blank" rel="noopener noreferrer">Source: TVmaze</a>`:"<small class='muted'>TVmaze source link unavailable</small>"}</div>`;
}
function updateGenreOptions(){
  const selected=$("#genreFilter").value;
  const genres=[...new Set(state.results.flatMap(show=>array(show.genres)))].sort();
  $("#genreFilter").innerHTML=`<option value="">Any genre</option>`+genres.map(genre=>`<option>${escapeHtml(genre)}</option>`).join("");
  $("#genreFilter").value=genres.includes(selected)?selected:"";
}
function filteredResults(){
  let shows=state.results.filter(show=>{
    const status=$("#statusFilter").value.toLowerCase(), genre=$("#genreFilter").value.toLowerCase(), type=$("#typeFilter").value.toLowerCase(), min=Number($("#ratingFilter").value||0);
    const normalized=String(show.status||"").toLowerCase();
    return (!status||normalized===status.toLowerCase()||(status==="to be determined"&&normalized==="tbd"))&&(!genre||array(show.genres).some(item=>String(item).toLowerCase()===genre))&&(!type||String(show.type||"").toLowerCase()===type)&&(!min||(rating(show)!=null&&Number(rating(show))>=min));
  });
  if($("#sortFilter").value==="rating")shows.sort((a,b)=>(Number(rating(b))||0)-(Number(rating(a))||0));
  if($("#sortFilter").value==="newest")shows.sort((a,b)=>String(b.premiered||"").localeCompare(String(a.premiered||"")));
  return shows;
}
function renderSearch(){
  const all=[...state.results,...state.suggestions.map(item=>item.show)];
  const ids=new Set();const versions=all.filter(show=>show&&!ids.has(show.id)&&ids.add(show.id));
  $("#searchPanel").classList.toggle("hidden",!versions.length&&!state.people?.length);
  $("#versions").innerHTML=versions.length>1?versions.map(show=>`<button class="version ${state.selected&&String(state.selected.id)===String(show.id)?"active":""}" data-show="${escapeHtml(show.id)}">${escapeHtml(country(show))} • ${escapeHtml(channel(show))} • ${escapeHtml(year(show))} • ${rating(show)==null?"Rating not listed":`${escapeHtml(rating(show))}/10`}</button>`).join(""):"";
  updateGenreOptions();
  $("#results").innerHTML=filteredResults().map(showCard).join("")||(!versions.length?'<p class="muted">No matching shows.</p>':"");
  $("#didYouMean").innerHTML="";
  $("#peopleResults").innerHTML=state.people?.length?`<h3>People matches · open their TV credits</h3><div class="results">${state.people.map(person=>`<div class="sourced-card"><button class="result person-result" data-person="${escapeHtml(person.id)}"><img class="thumb" src="${escapeHtml(image(person.image)||placeholder())}"><span><b>${escapeHtml(person.name||"Name not listed")}</b><small class="muted">${escapeHtml(person.country?.name||"Country not listed")}</small></span></button>${personSource(person)?`<a class="source-link" href="${escapeHtml(personSource(person))}" target="_blank" rel="noopener noreferrer">Source: TVmaze</a>`:"<small class='muted'>TVmaze source link unavailable</small>"}</div>`).join("")}</div>`:"";
  document.querySelectorAll("[data-show]").forEach(button=>button.onclick=()=>loadShow(button.dataset.show));
  document.querySelectorAll("[data-person]").forEach(button=>button.onclick=()=>loadPerson(button.dataset.person));
  if(state.suggestions.length&&!state.didYouMeanShown){
    state.didYouMeanShown=true;
    const dialog=showDialog({title:"Did You Mean?",icon:"⚠️",content:`<p>TVmaze did not return an exact title match. These are similar search results:</p><div class="results">${state.suggestions.map(item=>`${showCard(item.show)}<small class="muted">Calculated title similarity: ${Math.round(item.similarity*100)}%</small>`).join("")}</div>`,buttons:[{label:"OK"}]});
    dialog.querySelectorAll("[data-show]").forEach(button=>button.onclick=()=>{$("#dialogHost").replaceChildren();loadShow(button.dataset.show)});
  }
}
async function search(query,{push=true,openSingle=true}={}){
  query=String(query||"").trim();if(!query)return;
  $("#query").value=query;state.lastQuery=query;state.currentView="search";rememberQuery(query);setMessage("Searching TVmaze...");
  if(push)history.pushState({view:"search",query}, "", `?q=${encodeURIComponent(query)}`);updateLocation(`/search?q=${encodeURIComponent(query)}`);
  $("#showPage").classList.add("hidden");$("#tonightPage").classList.add("hidden");
  try{
    state.didYouMeanShown=false;
    const data=await api(`/api/search?q=${encodeURIComponent(query)}`);
    state.results=array(data.results);state.suggestions=array(data.did_you_mean);state.people=array(data.people);
    renderSearch();setMessage(state.results.length?`${state.results.length} show match${state.results.length===1?"":"es"} found.`:state.suggestions.length?"No exact title match. Ranked alternatives are shown below.":"No title matches. Check people suggestions or try another search.");
    if(state.results.length===1&&openSingle)loadShow(state.results[0].id,{push});
    else if(!state.results.length&&!state.suggestions.length&&!state.people.length)showDialog({title:"No Matches",icon:"ℹ️",content:`<p>TVmaze returned no show or person matches for “${escapeHtml(query)}”.</p>`});
  }catch(error){setMessage(error.message);showError(error)}
  $("#autocomplete").classList.add("hidden");
}
async function autocomplete(query){
  if(query.trim().length<2){$("#autocomplete").classList.add("hidden");return}
  try{
    const data=await api(`/api/search?q=${encodeURIComponent(query)}&typeahead=1`), matches=array(data.results).slice(0,6);
    $("#autocomplete").innerHTML=matches.map(show=>`<button class="suggestion" data-show="${escapeHtml(show.id)}"><img src="${escapeHtml(image(show.image)||placeholder())}"><span><b>${escapeHtml(show.name||"Title not listed")}</b><small>${escapeHtml(year(show))} · ${escapeHtml(channel(show))}</small></span></button>`).join("");
    $("#autocomplete").classList.toggle("hidden",!matches.length);
    document.querySelectorAll(".suggestion").forEach(button=>button.onclick=()=>loadShow(button.dataset.show));
  }catch(error){$("#autocomplete").classList.add("hidden")}
}
function seasonChart(episodes){
  const groups=new Map();
  for(const ep of episodes){if(ep.season==null||object(ep.rating).average==null)continue;const score=Number(object(ep.rating).average);if(!Number.isFinite(score))continue;if(!groups.has(ep.season))groups.set(ep.season,[]);groups.get(ep.season).push(score)}
  const data=[...groups.entries()].sort((a,b)=>a[0]-b[0]).map(([season,values])=>({season,score:values.reduce((a,b)=>a+b,0)/values.length}));
  if(!data.length)return "<p class='muted'>TVmaze has no episode ratings to chart.</p>";
  const width=700,height=160,pad=34;
  const points=data.map((item,index)=>({x:pad+(data.length===1?0:index*(width-2*pad)/(data.length-1)),y:height-pad-(item.score/10)*(height-2*pad),...item}));
  const line=points.map(point=>`${point.x},${point.y}`).join(" ");
  return `<p class="source-note">Calculated average of the episode ratings listed by TVmaze for each season.</p><svg class="chart" viewBox="0 0 ${width} ${height}" role="img" aria-label="Calculated average episode rating by season"><line x1="${pad}" y1="${pad}" x2="${width-pad}" y2="${pad}" stroke="#777"/><line x1="${pad}" y1="${height-pad}" x2="${width-pad}" y2="${height-pad}" stroke="#777"/><polyline points="${line}" fill="none" stroke="#0000ee" stroke-width="3"/>${points.map(point=>`<circle cx="${point.x}" cy="${point.y}" r="5" fill="#0000ee"><title>Season ${point.season}: calculated average ${point.score.toFixed(1)}/10</title></circle><text x="${point.x}" y="${height-8}" text-anchor="middle" font-size="11" fill="#111">S${point.season}</text>`).join("")}</svg>`;
}
function formatCountdown(airStamp){
  const target=Date.parse(airStamp);if(!Number.isFinite(target))return "Air time unavailable";
  const delta=target-Date.now();if(delta<=0)return "Airing now / recently aired";
  const days=Math.floor(delta/86400000),hours=Math.floor(delta%86400000/3600000),minutes=Math.floor(delta%3600000/60000);
  return `Airs in ${days}d ${hours}h ${minutes}m`;
}
function nextEpisode(show,episodes){
  const linked=object(object(show._links).nextepisode).href;
  const id=linked&&linked.match(/episodes\/(\d+)/)?.[1];
  if(id){const match=episodes.find(ep=>String(ep.id)===id);if(match)return match}
  const now=Date.now();return episodes.filter(ep=>ep.airstamp&&Date.parse(ep.airstamp)>now).sort((a,b)=>Date.parse(a.airstamp)-Date.parse(b.airstamp))[0]||null;
}
function renderShow(show){
  state.selected=show;state.episodes=array(object(show._embedded).episodes);
  const cast=array(object(show._embedded).cast),episodes=state.episodes;
  const next=nextEpisode(show,episodes),previous=episodes.filter(ep=>ep.airstamp&&Date.parse(ep.airstamp)<=Date.now()).sort((a,b)=>Date.parse(b.airstamp)-Date.parse(a.airstamp))[0];
  const pinned=loadList("tvmazeWatchlist").some(item=>String(item.id)===String(show.id));
  const names=[...new Set(array(show.genres))].map(genre=>`<span class="pill">${escapeHtml(genre)}</span>`).join("");
  const webChannel=object(show.webChannel);
  const akas=array(show._akas).map(aka=>aka.name).filter(Boolean);
  const links=`${showSource(show)?`<a href="${escapeHtml(showSource(show))}" target="_blank" rel="noopener noreferrer">Source: TVmaze</a>`:"TVmaze source link unavailable"} ${show.externals?.imdb?`· <a href="https://www.imdb.com/title/${escapeHtml(show.externals.imdb)}/" target="_blank" rel="noopener noreferrer">IMDb ID from TVmaze</a>`:""} ${safeUrl(show.officialSite)?`· <a href="${escapeHtml(safeUrl(show.officialSite))}" target="_blank" rel="noopener noreferrer">Official site listed by TVmaze</a>`:""}`;
  const seasons=[...new Set(episodes.map(ep=>ep.season).filter(n=>n!=null))].sort((a,b)=>a-b);
  if(state.activeSeason==null||!seasons.includes(Number(state.activeSeason)))state.activeSeason=seasons[0]??"all";
  $("#showPage").innerHTML=`<section class="card hero"><img class="poster" src="${escapeHtml(image(show.image,"original")||image(show.image)||placeholder())}" onerror="this.src='${placeholder()}'"><div><div class="pill">${escapeHtml(show.type||"Type not listed by TVmaze")}</div>${show.status?`<span class="pill status">${escapeHtml(show.status)}</span>`:""}${rating(show)!=null?`<span class="pill rating">★ ${escapeHtml(rating(show))} / 10</span>`:""}<h2>${escapeHtml(show.name||"Title not listed by TVmaze")}</h2><div class="tagrow">${object(show.network).name||webChannel.name?`<span class="pill">${escapeHtml(channel(show))}${country(show)!=="Country not listed"?` · ${escapeHtml(country(show))}`:""}</span>`:""}${webChannel.name?`<span class="pill">On-demand listing: ${escapeHtml(webChannel.name)}${webChannel.country?.name?` · ${escapeHtml(webChannel.country.name)}`:""}</span>`:""}${show.averageRuntime||show.runtime?`<span class="pill">${escapeHtml(show.averageRuntime||show.runtime)} min</span>`:""}${array(object(show.schedule).days).length||object(show.schedule).time?`<span class="pill">${escapeHtml(array(object(show.schedule).days).join(", "))} ${escapeHtml(object(show.schedule).time||"")}</span>`:""}${names}</div><button id="pinButton" class="secondary">${pinned?"★ Saved to watchlist":"☆ Save to watchlist"}</button> <button id="copyMarkdown" class="secondary">Copy Markdown</button> <button id="exportCsv" class="secondary">Export Options</button><div class="facts">${show.premiered?`<div class="fact"><span>Premiered · TVmaze</span><strong>${escapeHtml(show.premiered)}</strong></div>`:""}${show.ended?`<div class="fact"><span>Ended · TVmaze</span><strong>${escapeHtml(show.ended)}</strong></div>`:""}${show.language?`<div class="fact"><span>Language · TVmaze</span><strong>${escapeHtml(show.language)}</strong></div>`:""}<div class="fact"><span>Source</span><strong>${links}</strong></div>${akas.length?`<div class="fact"><span>Alternate titles · TVmaze</span><strong>${escapeHtml(akas.join(", "))}</strong></div>`:""}</div></div></section>
  <section class="card"><h2>About</h2>${show.summary?`<p>${escapeHtml(plain(show.summary))}</p>`:""}<div class="facts">${previous?`<div class="fact"><span>Previous episode · TVmaze</span><strong>${escapeHtml(previous.name||"Title not listed")}${previous.airdate?` · ${escapeHtml(previous.airdate)}`:""}</strong></div>`:""}${next?`<div class="fact"><span>Next episode · TVmaze air time</span><strong id="countdown">${escapeHtml(next.name||"Title not listed")} · ${formatCountdown(next.airstamp)}</strong><small class="muted">Countdown calculated from the TVmaze timestamp and this device's clock.</small></div>`:""}</div></section>
  <section class="card"><h2>Season ratings</h2>${seasonChart(episodes)}</section>
  <section class="card"><h2>Episodes · TVmaze listing</h2><div class="tools"><input id="episodeSearch" type="search" placeholder="Filter episodes"><label><input id="includeSpecials" type="checkbox"> Include Specials</label></div><div id="seasonTabs" class="seasons">${seasons.map(season=>`<button class="tab seasonbtn ${Number(state.activeSeason)===season?"active":""}" data-season="${season}">Season ${season}</button>`).join("")}${seasons.length?`<button class="tab seasonbtn ${state.activeSeason==="all"?"active":""}" data-season="all">All</button>`:""}</div><div id="episodeList" class="episode-list"></div></section>
  <section class="card"><h2>Cast · TVmaze listing</h2><div class="grid">${cast.map(item=>{const person=object(item.person),character=object(item.character);return `<div class="sourced-card"><button class="result cast" data-person="${escapeHtml(person.id)}"><img src="${escapeHtml(image(person.image)||placeholder())}" onerror="this.src='${placeholder()}'"><span><b>${escapeHtml(person.name||"Name not listed")}</b>${character.name?`<small class="muted">${escapeHtml(character.name)}</small>`:""}</span></button>${personSource(person)?`<a class="source-link" href="${escapeHtml(personSource(person))}" target="_blank" rel="noopener noreferrer">Person source: TVmaze</a>`:"<small class='muted'>TVmaze source link unavailable</small>"}</div>`}).join("")||"<p class='muted'>TVmaze lists no cast for this show.</p>"}</div></section>`;
  $("#pinButton").onclick=()=>togglePin(show);
  $("#copyMarkdown").onclick=()=>copyMarkdown(show);
  $("#exportCsv").onclick=()=>showDialog({title:"Export Options",icon:"💾",content:`<p>Choose an export format for <b>${escapeHtml(show.name)}</b>.</p>`,buttons:[{label:"Copy Markdown",onClick:()=>copyMarkdown(show)},{label:"Download CSV",onClick:()=>downloadCsv(show,episodes)},{label:"Cancel"}]});
  document.querySelectorAll(".cast[data-person]").forEach(button=>button.onclick=()=>loadPerson(button.dataset.person));
  document.querySelectorAll(".seasonbtn").forEach(button=>button.onclick=()=>{state.activeSeason=button.dataset.season==="all"?"all":Number(button.dataset.season);renderEpisodeList()});
  $("#episodeSearch").oninput=renderEpisodeList;$("#includeSpecials").onchange=renderEpisodeList;
  renderEpisodeList();state.countdownTimer&&clearInterval(state.countdownTimer);
  if(next?.airstamp)state.countdownTimer=setInterval(()=>{const node=$("#countdown");if(node)node.textContent=`${next.name} · ${formatCountdown(next.airstamp)}`},60000);
}
function plain(value){
  const doc=new DOMParser().parseFromString(String(value||""),"text/html");
  return doc.body.textContent.replace(/\s+/g," ").trim();
}
function renderEpisodeList(){
  if(!state.selected)return;
  const query=$("#episodeSearch")?.value.toLowerCase()||"",include=$("#includeSpecials")?.checked||false;
  const episodes=state.episodes.filter(ep=>(include||ep.season!=null)&&(state.activeSeason==="all"||String(ep.season)===String(state.activeSeason)||(include&&ep.season==null))&&(`${ep.name||""} ${ep.summary||""} ${ep.number||""}`.toLowerCase().includes(query)));
  $("#episodeList").innerHTML=episodes.length?`<table class="retro-table" border="1" cellpadding="6"><thead><tr><th>Season / Ep.</th><th>Episode title</th><th>Air date</th><th>Runtime</th><th>Rating</th><th>Source</th></tr></thead><tbody>${episodes.map(ep=>`<tr><td>${ep.season==null?"Special":`S${String(ep.season).padStart(2,"0")}E${String(ep.number||0).padStart(2,"0")}`}</td><td><b>${escapeHtml(ep.name||"Title not listed by TVmaze")}</b>${ep.summary?`<details><summary>Synopsis from TVmaze</summary>${escapeHtml(plain(ep.summary))}</details>`:""}</td><td>${escapeHtml(ep.airdate||"Not listed")}</td><td>${ep.runtime!=null?`${escapeHtml(ep.runtime)} min`:"Not listed"}</td><td>${object(ep.rating).average!=null?escapeHtml(object(ep.rating).average):"Not listed"}</td><td>${ep.id?`<a href="https://www.tvmaze.com/episodes/${encodeURIComponent(ep.id)}" target="_blank" rel="noopener noreferrer">TVmaze</a>`:"Not listed"}</td></tr>`).join("")}</tbody></table>`:"<p class='muted'>TVmaze lists no episodes for this selection.</p>";
}
async function loadShow(id,{push=true}={}){
  $("#autocomplete").classList.add("hidden");
  setMessage("Loading show...");
  try{const show=await api(`/api/show/${encodeURIComponent(id)}`);state.selected=show;state.activeSeason=null;renderShow(show);$("#searchPanel").classList.add("hidden");if(push)history.pushState({view:"show",id}, "", `?show=${encodeURIComponent(id)}`);setPage("show",{push:false});setMessage("");}
  catch(error){setMessage(error.message);showError(error)}
}
async function loadPerson(id){
  $("#shade").classList.remove("hidden");$("#drawer").classList.add("open");$("#drawerContent").innerHTML="<p>Loading person…</p>";
  try{
    const data=await api(`/api/person/${encodeURIComponent(id)}`),person=object(data.person),credits=array(data.credits);
    const castShows=credits.map(credit=>object(object(credit._embedded).show)).filter(show=>show.id);
    $("#drawer").setAttribute("role","dialog");$("#drawer").setAttribute("aria-modal","true");$("#drawer").setAttribute("aria-label","Cast & Crew Explorer");
    $("#drawerContent").innerHTML=`<h2><span class="dialog-icon">☺</span>Cast &amp; Crew Explorer</h2><p><b>${escapeHtml(person.name||"Name not listed by TVmaze")}</b></p><a class="source-link" href="${escapeHtml(personSource(person))}" target="_blank" rel="noopener noreferrer">Source: TVmaze person record</a><img class="poster" style="width:130px;min-height:170px" src="${escapeHtml(image(person.image)||placeholder())}" onerror="this.src='${placeholder()}'">${person.country?.name||person.birthday?`<p>${person.country?.name?escapeHtml(person.country.name):""} ${person.birthday?`· Born ${escapeHtml(person.birthday)}`:""}</p>`:""}${person.biography?`<h3>Biography · TVmaze</h3><p>${escapeHtml(plain(person.biography))}</p>`:""}<h3>TVmaze cast credits</h3><div class="results">${castShows.map(showCard).join("")||"<p class='muted'>TVmaze lists no cast credits for this person.</p>"}</div><div class="dialog-actions"><button class="secondary default-button" id="closePerson">OK</button></div>`;
    document.querySelectorAll("#drawerContent [data-show]").forEach(button=>button.onclick=()=>{closeDrawer();loadShow(button.dataset.show)});
    $("#closePerson").onclick=closeDrawer;
  }catch(error){$("#drawerContent").innerHTML=`<p class="muted">${escapeHtml(error.message)}</p>`;showError(error)}
}
function closeDrawer(){$("#shade").classList.add("hidden");$("#drawer").classList.remove("open")}
function copyMarkdown(show){
  const episodes=state.episodes;
  const fields=[["Type",show.type],["Status",show.status],["Network",object(show.network).name],["Web channel listing",object(show.webChannel).name],["Country",country(show)!=="Country not listed"?country(show):""],["Runtime (minutes)",show.averageRuntime||show.runtime],["TVmaze rating",rating(show)],["Genres",array(show.genres).join(", ")]].filter(([,value])=>value!=null&&value!=="");
  const summary=plain(show.summary);
  const text=`# ${show.name||"Title not listed by TVmaze"}\n\nSource: TVmaze${showSource(show)?` (${showSource(show)})`:""}\n\n${fields.map(([label,value])=>`- ${label}: ${value}`).join("\n")}${summary?`\n\n${summary}`:""}\n\n## Episodes listed by TVmaze (${episodes.length})\n${episodes.map(ep=>`- ${ep.season==null?"Special":`S${ep.season}E${ep.number??""}`} ${ep.name||"Title not listed"}${ep.airdate?` — ${ep.airdate}`:""}${ep.id?` (${`https://www.tvmaze.com/episodes/${encodeURIComponent(ep.id)}`})`:""}`).join("\n")}`;
  navigator.clipboard.writeText(text).then(()=>setMessage("Markdown summary copied.")).catch(()=>setMessage("Could not access the clipboard."));
}
function downloadCsv(show,episodes){
  const quoteCsv=value=>`"${String(value??"").replace(/"/g,'""')}"`;
  const rows=[["Show title","Show source","Season","Episode","Episode title","Airdate","Runtime (minutes)","TVmaze rating","Summary","Episode source"],...episodes.map(ep=>[show.name,showSource(show),ep.season??"Special",ep.number,ep.name,ep.airdate,ep.runtime,object(ep.rating).average,plain(ep.summary),ep.id?`https://www.tvmaze.com/episodes/${encodeURIComponent(ep.id)}`:""])];
  const csv=rows.map(row=>row.map(quoteCsv).join(",")).join("\r\n"),blob=new Blob([csv],{type:"text/csv;charset=utf-8"});
  const link=document.createElement("a");link.href=URL.createObjectURL(blob);link.download=`${(show.name||"show").replace(/[^\w-]+/g,"_")}_episodes.csv`;link.click();URL.revokeObjectURL(link.href);
}
async function loadSchedule(){
  const date=$("#scheduleDate").value||new Date().toISOString().slice(0,10),country=$("#scheduleCountry").value;
  $("#scheduleDate").value=date;updateLocation(`/schedule?country=${encodeURIComponent(country)}&date=${encodeURIComponent(date)}&mode=${encodeURIComponent(state.scheduleMode)}`);$("#scheduleList").innerHTML="<p>Loading schedule…</p>";
  try{state.schedule=await api(`/api/schedule?country=${encodeURIComponent(country)}&date=${encodeURIComponent(date)}`);renderSchedule()}
  catch(error){$("#scheduleList").innerHTML=`<p class="muted">${escapeHtml(error.message)}</p>`;showError(error)}
}
function renderSchedule(){
  const list=state.scheduleMode==="broadcast"?array(state.schedule.broadcast):array(state.schedule.streaming);
  list.sort((a,b)=>String(a.airtime||"").localeCompare(String(b.airtime||"")));
  $("#scheduleList").innerHTML=list.length?`<table class="retro-table" border="1" cellpadding="6"><thead><tr><th>Time</th><th>Program</th><th>Episode / channel</th><th>TVmaze source</th></tr></thead><tbody>${list.map(item=>{const show=object(item.show||item),network=object(show.network),web=object(show.webChannel),episodeInfo=[item.name,item.season&&item.number?`S${item.season}E${item.number}`:""].filter(Boolean).join(" · ");return `<tr><td>${escapeHtml(item.airtime||"Not listed")}</td><td>${show.id!=null?`<button class="secondary schedule-open" data-show="${escapeHtml(show.id)}">${escapeHtml(show.name||"Title not listed by TVmaze")}</button>`:escapeHtml(show.name||"Title not listed by TVmaze")}</td><td>${escapeHtml(episodeInfo)}${episodeInfo&&(network.name||web.name)?" · ":""}${escapeHtml(network.name||web.name||"Not listed")}</td><td>${showSource(show)?`<a href="${escapeHtml(showSource(show))}" target="_blank" rel="noopener noreferrer">TVmaze show</a>`:"Not listed"}${item.id?` · <a href="https://www.tvmaze.com/episodes/${encodeURIComponent(item.id)}" target="_blank" rel="noopener noreferrer">Episode</a>`:""}</td></tr>`}).join("")}</tbody></table>`:"<p class='muted'>TVmaze lists no programs for this schedule.</p>";
  document.querySelectorAll("#scheduleList [data-show]").forEach(button=>button.onclick=()=>loadShow(button.dataset.show));
}
async function pickRandomShow(){
  setMessage("Picking a random show...");
  try{const show=await api(`/api/random?genre=${encodeURIComponent($("#randomGenre").value)}&min_rating=${encodeURIComponent($("#randomRating").value)}`);loadShow(show.id)}
  catch(error){setMessage(error.message);showError(error)}
}
function setPage(page,{push=true}={}){
  state.currentView=page;
  const tonight=page==="tonight",show=page==="show";
  $("#tonightPage").classList.toggle("hidden",!tonight);$("#showPage").classList.toggle("hidden",!show);
  if(page==="home")$("#searchPanel").classList.add("hidden");
  if(page==="search")$("#searchPanel").classList.remove("hidden");
  document.querySelectorAll(".nav .tab").forEach(button=>button.setAttribute("aria-selected",String(button.dataset.page===page)));
  const route=page==="tonight"?`/schedule?country=${encodeURIComponent($("#scheduleCountry").value)}&date=${encodeURIComponent($("#scheduleDate").value)}&mode=${encodeURIComponent(state.scheduleMode)}`:page==="show"&&state.selected?`/shows/${state.selected.id}/${encodeURIComponent(state.selected.name||"")}`:page==="search"?`/search?q=${encodeURIComponent(state.lastQuery)}`:"/map?232,89";
  updateLocation(route);
  if(push){const params=page==="tonight"?"?view=tonight":page==="show"&&state.selected?`?show=${encodeURIComponent(state.selected.id)}`:page==="search"?`?q=${encodeURIComponent(state.lastQuery)}`:"";history.pushState({view:page,id:state.selected?.id,query:state.lastQuery}, "", params||location.pathname)}
  if(tonight&&!state.schedule)loadSchedule();
}
function openHotlist(){
  const saved=loadList("tvmazeWatchlist"),recent=loadList("tvmazeRecent");
  const content=`<h3>Saved Watchlist</h3>${saved.length?saved.map(show=>`<button class="secondary hotlist-show" data-id="${escapeHtml(show.id)}">📺 ${escapeHtml(show.name||"Saved show")}</button>`).join(""):"<p>No shows saved yet. Save a show from its details page.</p>"}<hr><h3>Recent Searches</h3>${recent.length?recent.map((query,index)=>`<button class="secondary hotlist-query" data-index="${index}">⌕ ${escapeHtml(query)}</button>`).join(""):"<p>No recent searches yet.</p>"}`;
  const dialog=showDialog({title:"Hotlist & Recent Searches",icon:"📚",content,buttons:[{label:"OK"}]});
  dialog.querySelectorAll(".hotlist-show").forEach(button=>button.onclick=()=>{const id=button.dataset.id;$("#dialogHost").replaceChildren();loadShow(id)});
  dialog.querySelectorAll(".hotlist-query").forEach(button=>button.onclick=()=>{const query=loadList("tvmazeRecent")[Number(button.dataset.index)];$("#dialogHost").replaceChildren();if(query)search(query)});
}
function openMenu(menu,button){
  if(menu==="Hotlist"){$("#menuPopover").classList.add("hidden");button.setAttribute("aria-expanded","false");openHotlist();return}
  const actions={
    File:[["Home","home"],["What's On Tonight","tonight"],["Close dialog","close-dialog"]],
    Edit:[["Copy show title","copy-title"],["Select search keyword","select-query"]],
    Options:[[state.filtersHidden?"Show search filters":"Hide search filters","filters"],[document.body.classList.contains("crt")?"Turn CRT scanlines off":"Turn CRT scanlines on","crt"]],
    Navigate:[["Search Programs","search"],["Tonight's Schedule","tonight"],["Random Show","random"]],
    Annotate:[["About TVmaze data","about"],["Show source information","sources"]]
  };
  const popover=$("#menuPopover");
  popover.innerHTML=(actions[menu]||[]).map(([label,action])=>`<button data-action="${action}">${escapeHtml(label)}</button>`).join("");
  const rect=button.getBoundingClientRect();popover.style.left=`${Math.max(4,Math.min(rect.left,innerWidth-210))}px`;popover.classList.remove("hidden");
  document.querySelectorAll(".mac-menu").forEach(item=>item.setAttribute("aria-expanded",String(item===button)));
  popover.querySelectorAll("[data-action]").forEach(item=>item.onclick=()=>{
    const action=item.dataset.action;popover.classList.add("hidden");button.setAttribute("aria-expanded","false");
    if(action==="home")setPage("home");
    if(action==="tonight")setPage("tonight");
    if(action==="search"){setPage("home");$("#query").focus()}
    if(action==="random")pickRandomShow();
    if(action==="close-dialog")$("#dialogHost").replaceChildren();
    if(action==="copy-title"&&state.selected)navigator.clipboard.writeText(state.selected.name||"").then(()=>setMessage("Show title copied.")).catch(()=>showError(new Error("Could not access the clipboard.")));
    if(action==="select-query"){$("#query").focus();$("#query").select()}
    if(action==="filters"){state.filtersHidden=!state.filtersHidden;$("#searchFilters").classList.toggle("hidden",state.filtersHidden)}
    if(action==="crt")document.body.classList.toggle("crt");
    if(action==="about"||action==="sources")showDialog({title:"About TVmaze Guide",icon:"ℹ️",content:'<p>Show, episode, schedule, and credit information is supplied by the <a href="https://www.tvmaze.com/" target="_blank" rel="noopener noreferrer">TVmaze API</a>.</p><p>Source links identify where data came from; they are not independent verification. Some displayed values are calculated locally.</p>'});
  });
}
$("#searchBtn").onclick=()=>search($("#query").value);
$("#query").addEventListener("keydown",event=>{if(event.key==="Enter")search($("#query").value);if(event.key==="Escape")$("#autocomplete").classList.add("hidden")});
$("#query").addEventListener("input",()=>{clearTimeout(state.searchTimer);state.searchTimer=setTimeout(()=>autocomplete($("#query").value),250)});
document.addEventListener("click",event=>{if(!event.target.closest(".toolbar-search"))$("#autocomplete").classList.add("hidden")});
$("#randomBtn").onclick=pickRandomShow;
["statusFilter","genreFilter","typeFilter","ratingFilter","sortFilter"].forEach(id=>$("#"+id).onchange=renderSearch);
document.querySelectorAll(".nav .tab").forEach(button=>button.onclick=()=>setPage(button.dataset.page));
$("#scheduleLoad").onclick=loadSchedule;$("#scheduleCountry").onchange=loadSchedule;
$("#closeDrawer").onclick=closeDrawer;$("#shade").onclick=closeDrawer;
$("#scheduleDate").value=new Date().toISOString().slice(0,10);renderChips();
document.querySelectorAll(".mac-menu").forEach(button=>button.onclick=event=>{event.stopPropagation();openMenu(button.dataset.menu,button)});
document.addEventListener("click",event=>{if(!event.target.closest("#menuPopover,.mac-menu")){$("#menuPopover").classList.add("hidden");document.querySelectorAll(".mac-menu").forEach(button=>button.setAttribute("aria-expanded","false"))}});
$("#appleMenu").onclick=()=>setPage("home");
$("#helpButton").onclick=()=>showDialog({title:"Mosaic Help",icon:"❔",content:"<p>Enter a show or person in the keyword field and choose Search. Use the rainbow portal links to open the schedule, cast directory, saved Hotlist, or random discovery.</p><p>Back and Forward follow the pages you have visited. Home returns to the portal. Use Options for filters and CRT scanlines.</p>"});
$("#homeButton").onclick=()=>setPage("home");
$("#backButton").onclick=()=>history.back();$("#forwardButton").onclick=()=>history.forward();
$("#quickJump").onchange=()=>{
  const [kind,value]=($("#quickJump").value||":").split(":");$("#quickJump").value="";
  if(kind==="show")loadShow(value);
  if(kind==="recent"){const query=loadList("tvmazeRecent")[Number(value)];if(query)search(query)}
};
document.querySelectorAll("[data-portal]").forEach(button=>button.onclick=()=>{
  const action=button.dataset.portal;
  if(action==="search"){$("#query").placeholder="keyword";setPage("home");$("#query").focus()}
  if(action==="tonight")setPage("tonight");
  if(action==="people"){$("#query").placeholder="Search a person, actor, or creator";$("#query").focus();setPage("home")}
  if(action==="hotlist")openHotlist();
  if(action==="random")pickRandomShow();
  updateLocation(({search:"/search",tonight:"/schedule?country=GB",people:"/search/people",hotlist:"/hotlist",random:"/random"})[action]||"/map?232,89");
});
$("#broadcastTab").onclick=()=>{state.scheduleMode="broadcast";$("#broadcastTab").setAttribute("aria-selected","true");$("#streamTab").setAttribute("aria-selected","false");updateLocation(`/schedule?country=${encodeURIComponent($("#scheduleCountry").value)}&date=${encodeURIComponent($("#scheduleDate").value)}&mode=broadcast`);if(state.schedule)renderSchedule()};
$("#streamTab").onclick=()=>{state.scheduleMode="streaming";$("#broadcastTab").setAttribute("aria-selected","false");$("#streamTab").setAttribute("aria-selected","true");updateLocation(`/schedule?country=${encodeURIComponent($("#scheduleCountry").value)}&date=${encodeURIComponent($("#scheduleDate").value)}&mode=streaming`);if(state.schedule)renderSchedule()};
$("#scheduleDate").onchange=()=>{updateLocation(`/schedule?country=${encodeURIComponent($("#scheduleCountry").value)}&date=${encodeURIComponent($("#scheduleDate").value)}`);loadSchedule()};
$("#scheduleCountry").addEventListener("change",()=>updateLocation(`/schedule?country=${encodeURIComponent($("#scheduleCountry").value)}&date=${encodeURIComponent($("#scheduleDate").value)}`));
function updateClock(){const now=new Date();$("#clock").textContent=now.toLocaleTimeString("en-US",{hour:"numeric",minute:"2-digit",hour12:true})}
history.replaceState({view:"home"},"",location.pathname);updateLocation("/map?232,89");updateClock();setInterval(updateClock,1000);
window.addEventListener("popstate",event=>{
  const page=event.state?.view||"home";
  if(page==="show"&&event.state.id!=null)loadShow(event.state.id,{push:false});
  else if(page==="search"&&event.state.query)search(event.state.query,{push:false,openSingle:false});
  else setPage(page,{push:false});
});
if(!localStorage.getItem("tvmazePortalShown")){localStorage.setItem("tvmazePortalShown","1");setTimeout(showPortalTip,500)}
</script>
</body>
</html>"""


def main():
    """Start the local guide server and open its homepage in the default browser."""
    try:
        server = ThreadingHTTPServer(
            (config.SERVER_HOST, config.SERVER_PORT), TVmazeHandler
        )
    except OSError as error:
        print(f"Could not start TVmaze Guide at {config.SERVER_HOST}:{config.SERVER_PORT}: {error}")
        return
    server.daemon_threads = True
    url = f"http://{config.SERVER_HOST}:{config.SERVER_PORT}"
    print(f"Server running at {url} — Press Ctrl+C to stop", flush=True)
    webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping TVmaze Guide.", flush=True)
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
