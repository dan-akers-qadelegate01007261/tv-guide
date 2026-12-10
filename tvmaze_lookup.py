"""Search TVmaze from the console and print show details and recommendations."""

import datetime
import html
import math
import re
import time

import requests
import tvmaze_config as config


# API access and safe handling of optional TVmaze fields.
def request_json(url, params=None):
    """Fetch a JSON object or list, handling network failures and one rate-limit retry.

    Returns ``None`` after a failed request so callers can report an actionable
    message and continue the interactive search instead of crashing.
    """
    for attempt in range(config.RATE_LIMIT_RETRIES + 1):
        try:
            response = requests.get(
                url, params=params, timeout=config.REQUEST_TIMEOUT_SECONDS
            )
            if (
                response.status_code == 429
                and attempt < config.RATE_LIMIT_RETRIES
            ):
                retry_after = response.headers.get(
                    "Retry-After", str(config.RETRY_AFTER_DEFAULT_SECONDS)
                )
                try:
                    delay = min(
                        max(float(retry_after), config.RETRY_AFTER_MIN_SECONDS),
                        config.RETRY_AFTER_MAX_SECONDS,
                    )
                except ValueError:
                    delay = config.RETRY_AFTER_DEFAULT_SECONDS
                print(f"TVmaze rate limit reached; retrying in {delay:g} seconds.")
                time.sleep(delay)
                continue
            response.raise_for_status()
            payload = response.json()
            if isinstance(payload, (dict, list)):
                return payload
            print("TVmaze returned an unexpected response.")
            return None
        except requests.exceptions.Timeout:
            print("The TVmaze request timed out. Please try again.")
            return None
        except requests.exceptions.ConnectionError:
            print("Could not connect to TVmaze. Check your internet connection.")
            return None
        except requests.exceptions.HTTPError as error:
            status = error.response.status_code if error.response is not None else "unknown"
            if status == 429:
                print("TVmaze is rate-limiting requests. Please wait a moment and retry.")
            else:
                print(f"TVmaze returned an HTTP error ({status}).")
            return None
        except (requests.exceptions.RequestException, ValueError) as error:
            print(f"Could not read the TVmaze response: {error}")
            return None
    return None


def as_dict(value):
    """Normalize optional API objects to dictionaries before accessing fields."""
    return value if isinstance(value, dict) else {}


def as_list(value):
    """Normalize optional API arrays to lists before iterating over them."""
    return value if isinstance(value, list) else []


def display_text(value, fallback="Not available"):
    """Convert an optional API value to display text with a readable fallback."""
    if value is None or value == "":
        return fallback
    return str(value)


def is_uk_country(country):
    """Return whether a TVmaze country object identifies the United Kingdom."""
    country = as_dict(country)
    code = str(country.get("code") or "").upper()
    name = str(country.get("name") or "").casefold()
    return code in config.UK_COUNTRY_CODES or name in config.UK_COUNTRY_NAMES


def has_uk_availability(show):
    """Keep shows with a UK broadcast network or a UK-based streaming channel."""
    show = as_dict(show)
    return any(
        is_uk_country(as_dict(show.get(field)).get("country"))
        for field in ("network", "webChannel")
    )


def on_demand_availability(show):
    """Describe TVmaze's web-channel listing without assuming unprovided rights."""
    channel = as_dict(as_dict(show).get("webChannel"))
    if not channel.get("name"):
        return "No on-demand platform listed by TVmaze"
    country = as_dict(channel.get("country"))
    if is_uk_country(country):
        territory = "UK"
    elif country.get("name"):
        territory = f"territory listed as {country['name']}"
    else:
        territory = "territory not specified by TVmaze"
    return f"{channel['name']} ({territory}; TVmaze web-channel listing)"


def plain_summary(value):
    """Strip synopsis markup, decode entities, and normalize its whitespace."""
    if not isinstance(value, str) or not value:
        return "No synopsis is available."
    text = re.sub(r"</?(?:p|div|br|li|h[1-6])\b[^>]*>", " ", value, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]*>", "", text)
    text = html.unescape(text)
    text = re.sub(r"\s+", " ", text).strip()
    text = re.sub(r"\s+([,.;:!?])", r"\1", text)
    return text or "No synopsis is available."


# Console formatting for show, cast, episode, and search-result details.
def show_network(show):
    """Format the broadcast network or online channel, including its country."""
    network = as_dict(show.get("network"))
    channel = as_dict(show.get("webChannel"))
    source = (
        network if is_uk_country(network.get("country"))
        else channel if is_uk_country(channel.get("country"))
        else network or channel
    )
    if not source:
        return "Not available"
    name = display_text(source.get("name"), "")
    country = as_dict(source.get("country"))
    country_name = country.get("name")
    if name and country_name:
        return f"{name} ({country_name})"
    return name or "Not available"


def episode_label(episode):
    """Format an episode's season/number code, title, and air date for display."""
    season = episode.get("season")
    number = episode.get("number")
    if season is None or number is None:
        code = "Special / number unavailable"
    else:
        code = f"S{int(season):02d}E{int(number):02d}"
    title = display_text(episode.get("name"))
    airdate = display_text(episode.get("airdate"))
    return f"{code} - {title} ({airdate})"


def select_episode(episodes, upcoming=False):
    """Choose the closest upcoming or most recent past episode with a valid date.

    Episodes without an ISO-formatted air date are ignored. If no matching
    episode exists, return ``None``.
    """
    today = datetime.date.today().isoformat()
    dated = [
        episode for episode in episodes
        if isinstance(episode.get("airdate"), str)
        and re.fullmatch(r"\d{4}-\d{2}-\d{2}", episode["airdate"])
    ]
    candidates = [
        episode for episode in dated
        if (episode["airdate"] > today if upcoming else episode["airdate"] <= today)
    ]
    if not candidates:
        return None
    return min(candidates, key=lambda episode: episode["airdate"]) if upcoming else max(
        candidates, key=lambda episode: episode["airdate"]
    )


def print_show_summary(show, recommendations=(), recommendation_filters=None):
    """Print aligned show details, broadcast data, cast, episodes, and suggestions."""
    show = as_dict(show)
    rating = as_dict(show.get("rating")).get("average")
    status = display_text(show.get("status"))
    if isinstance(show.get("status"), str) and show["status"].casefold() == "running":
        status = "Running"
    elif isinstance(show.get("status"), str) and show["status"].casefold() == "ended":
        status = "Ended"

    schedule = as_dict(show.get("schedule"))
    days = ", ".join(str(day) for day in as_list(schedule.get("days"))) or "Not available"
    air_time = display_text(schedule.get("time"))
    runtime = show.get("averageRuntime") or show.get("runtime")
    runtime_text = f"{runtime} minutes" if runtime else "Not available"
    rating_text = f"{rating} / 10" if rating is not None else "Not available"
    show_type = display_text(show.get("type"))
    language = display_text(show.get("language"))
    show_url = show.get("officialSite") or show.get("url")

    print("\n" + "=" * 76)
    print(f"PROGRAM: {display_text(show.get('name'))}")
    print("=" * 76)
    # Keep the overview as label/value pairs so every field aligns in the console.
    overview = [
        ("Type", show_type),
        ("Language", language),
        ("Status", status),
        ("Premiered", display_text(show.get("premiered"))),
        ("Ended", display_text(show.get("ended"))),
        ("Official site / TVmaze", display_text(show_url)),
    ]
    for label, value in overview:
        print(f"{label:<24} {value}")

    print("\nRATINGS & TIMINGS")
    print(f"{'Average rating':<24} {rating_text}")
    print(f"{'Typical runtime':<24} {runtime_text}")
    print(f"{'Network / channel':<24} {show_network(show)}")
    print(f"{'On-demand':<24} {on_demand_availability(show)}")
    print(f"{'Schedule':<24} {days} at {air_time}")

    # TVmaze nests cast and episodes under _embedded when the show is fetched.
    embedded = as_dict(show.get("_embedded"))
    cast = as_list(embedded.get("cast"))
    print("\nTOP-BILLED CAST")
    if cast:
        for item in cast[:config.MAX_RESULTS]:
            item = as_dict(item)
            person = as_dict(item.get("person"))
            character = as_dict(item.get("character"))
            print(f"  {display_text(person.get('name'))} -> "
                  f"{display_text(character.get('name'))}")
    else:
        print("  No cast information is available.")

    episodes = [as_dict(item) for item in as_list(embedded.get("episodes"))]
    seasons = {
        episode.get("season") for episode in episodes
        if episode.get("season") is not None
    }
    print(f"\nEPISODES: {len(seasons)} seasons, {len(episodes)} episodes")
    previous = select_episode(episodes)
    upcoming = select_episode(episodes, upcoming=True)
    print(f"{'Previous episode':<24} "
          f"{episode_label(previous) if previous else 'Not available'}")
    print(f"{'Next upcoming episode':<24} "
          f"{episode_label(upcoming) if upcoming else 'Not available'}")

    print("\nSUMMARY")
    print(plain_summary(show.get("summary")))
    if recommendation_filters is None:
        print("\nRECOMMENDATIONS: skipped")
    else:
        criteria = []
        if recommendation_filters.get("channel"):
            criteria.append(f"same UK channel: {recommendation_filters['channel']}")
        if recommendation_filters.get("runtime") is not None:
            criteria.append(
                f"runtime around {recommendation_filters['runtime']} min "
                f"(±{config.RUNTIME_TOLERANCE_MINUTES} min)"
            )
        if recommendation_filters.get("genre"):
            criteria.append(f"genre: {recommendation_filters['genre']}")
        heading = ", ".join(criteria) or "shared genres"
        print(f"\nRECOMMENDATIONS ({heading})")
        if recommendations:
            for index, recommendation in enumerate(recommendations, 1):
                recommendation_runtime = (
                    recommendation.get("averageRuntime") or recommendation.get("runtime")
                )
                runtime_label = (
                    f"{recommendation_runtime} min"
                    if recommendation_runtime is not None
                    else "Runtime unknown"
                )
                print(
                    f"  {index}. {display_text(recommendation.get('name'))} "
                    f"({year_of(recommendation)}) | {show_network(recommendation)} | "
                    f"{runtime_label}"
                )
        else:
            print("  No UK shows matched those criteria.")
    print("=" * 76)


def year_of(show):
    """Return the premiere year or a clear placeholder if it is missing."""
    premiered = show.get("premiered")
    return premiered[:4] if isinstance(premiered, str) and len(premiered) >= 4 else "Year unknown"


def print_candidates(results, heading="SEARCH RESULTS"):
    """Show at most five matches with year, broadcaster, status, and rating."""
    print(f"\n{heading}")
    for index, result in enumerate(results[:config.MAX_RESULTS], 1):
        show = as_dict(as_dict(result).get("show"))
        if not show:
            show = as_dict(result)
        rating = as_dict(show.get("rating")).get("average")
        rating_text = f"{rating}/10" if rating is not None else "Not rated"
        print(
            f"  {index}. {display_text(show.get('name'))} "
            f"({year_of(show)}) | {show_network(show)} | "
            f"{display_text(show.get('status'))} | {rating_text} | "
            f"On-demand: {on_demand_availability(show)}"
        )


def explain_non_uk_matches(candidates):
    """Identify title matches excluded by the UK filter without implying rights data."""
    print(
        "\nTVmaze found title matches, but none list a UK network or channel:"
    )
    for show in candidates[:config.MAX_RESULTS]:
        print(
            f"  {display_text(show.get('name'))} | "
            f"Listed channel: {show_network(show)}"
        )
    print(
        "This does not confirm the shows are unavailable in the UK; "
        "TVmaze does not provide complete UK streaming-rights data."
    )


def fallback_queries(query):
    """Build deduplicated shorter terms by removing years and generic words."""
    cleaned = re.sub(r"\b(?:19|20)\d{2}\b", " ", query)
    cleaned = re.sub(r"[^\w\s'-]", " ", cleaned, flags=re.UNICODE)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    words = [
        word for word in cleaned.split()
        if word.casefold() not in config.STOP_WORDS
    ]
    candidates = []
    if cleaned and cleaned.casefold() != query.casefold():
        candidates.append(cleaned)
    reduced = " ".join(words)
    if reduced and reduced.casefold() != query.casefold():
        candidates.append(reduced)
    candidates.extend(word for word in words if len(word) > 2)
    unique = []
    for candidate in candidates:
        if candidate.casefold() not in {item.casefold() for item in unique}:
            unique.append(candidate)
    return unique[:config.MAX_FALLBACK_QUERIES]


# UK-only recommendation discovery and interactive criteria.
def find_suggestions(query):
    """Search fallback terms and collect up to five unique alternative shows."""
    suggestions = []
    seen_ids = set()
    for alternative in fallback_queries(query):
        matches = request_json(
            f"{config.API_ROOT}{config.SEARCH_PATH}", {"q": alternative}
        )
        if not isinstance(matches, list):
            continue
        for match in matches:
            show = as_dict(as_dict(match).get("show"))
            show_id = show.get("id")
            if show and has_uk_availability(show) and show_id not in seen_ids:
                seen_ids.add(show_id)
                suggestions.append(match)
        if len(suggestions) >= config.MAX_RESULTS:
            break
    return suggestions[:config.MAX_RESULTS]


def recommendation_channel_matches(candidate, channel_name):
    """Return whether a candidate lists the selected UK broadcaster or channel."""
    candidate = as_dict(candidate)
    target = str(channel_name or "").casefold()
    if not target:
        return False
    return any(
        str(channel.get("name") or "").casefold() == target
        and is_uk_country(channel.get("country"))
        for channel in (
            as_dict(candidate.get("network")),
            as_dict(candidate.get("webChannel")),
        )
    )


def uk_channel_name(show):
    """Return the name of the show's UK-listed network or web channel."""
    show = as_dict(show)
    for field in ("network", "webChannel"):
        channel = as_dict(show.get(field))
        if is_uk_country(channel.get("country")) and channel.get("name"):
            return str(channel["name"])
    return ""


def choose_recommendation_filters(show):
    """Prompt for CLI recommendation criteria, including a custom genre/runtime."""
    show = as_dict(show)
    runtime = show.get("averageRuntime") or show.get("runtime")
    channel_name = uk_channel_name(show)
    channel_label = show_network(show)
    print("\nRECOMMENDATION OPTIONS")
    print("  [G] Genre-based similar shows (default)")
    print(f"  [C] Same UK channel ({channel_label})")
    print(f"  [R] Similar runtime ({runtime} min)" if runtime else "  [R] Similar runtime")
    print("  [B] Same UK channel and similar runtime")
    print("  [T] Custom genre and runtime (for example, Comedy around 30 min)")
    print("  [N] Skip recommendations")
    while True:
        try:
            choice = input("Choose an option [G]: ").strip().casefold()
        except EOFError:
            return None
        if choice in ("", "g"):
            return {}
        if choice in ("n", "q"):
            return None
        if choice == "c":
            if not channel_name:
                print("TVmaze has no UK channel listed for this show.")
                continue
            return {"channel": channel_name}
        if choice == "r":
            if not isinstance(runtime, (int, float)) or runtime <= 0:
                print("TVmaze has no typical runtime listed for this show.")
                continue
            return {"runtime": runtime}
        if choice == "b":
            if not channel_name or not isinstance(runtime, (int, float)) or runtime <= 0:
                print("Both a UK channel and typical runtime are needed for this option.")
                continue
            return {"channel": channel_name, "runtime": runtime}
        if choice == "t":
            try:
                genre = input("Genre (for example, Comedy) [Comedy]: ").strip() or "Comedy"
                if genre.casefold() in ("q", "quit"):
                    return None
                runtime_input = input(
                    f"Typical runtime in minutes [{runtime if runtime else 30}]: "
                ).strip()
                if runtime_input.casefold() in ("q", "quit"):
                    return None
            except EOFError:
                return None
            if not runtime_input:
                runtime_input = str(runtime if runtime else 30)
            try:
                target_runtime = float(runtime_input)
            except ValueError:
                print("Enter a runtime in minutes, such as 30.")
                continue
            if not math.isfinite(target_runtime) or target_runtime <= 0:
                print("Runtime must be greater than zero.")
                continue
            return {"genre": genre, "runtime": target_runtime}
        print("Choose G, C, R, B, T, or N.")


def recommend_similar_shows(show, limit=config.MAX_RESULTS, filters=None):
    """Find and rank UK shows matching genre and optional CLI criteria.

    TVmaze does not provide a recommendation endpoint, so its public genre
    search is used to gather candidates. Optional filters can require a
    broadcaster, genre, or runtime within the configured tolerance.
    """
    show = as_dict(show)
    filters = filters or {}
    genres = [
        genre for genre in as_list(show.get("genres"))
        if isinstance(genre, str) and genre.strip()
    ]
    target_genre = str(filters.get("genre") or "").strip()
    search_terms = [target_genre] if target_genre else genres[:config.MAX_GENRE_SEARCHES]
    target_channel = str(filters.get("channel") or "").strip()
    target_runtime = filters.get("runtime")
    if target_runtime is not None:
        try:
            target_runtime = float(target_runtime)
        except (TypeError, ValueError):
            return []
        if not math.isfinite(target_runtime) or target_runtime <= 0:
            return []
    if target_channel:
        search_terms.append(target_channel)
    if not search_terms:
        return []

    original_id = show.get("id")
    source_runtime = target_runtime
    if source_runtime is None:
        source_runtime = show.get("averageRuntime") or show.get("runtime")
    candidates = {}
    for term in dict.fromkeys(search_terms):
        matches = request_json(
            f"{config.API_ROOT}{config.SEARCH_PATH}", {"q": term}
        )
        if not isinstance(matches, list):
            continue
        for match in matches:
            candidate = as_dict(as_dict(match).get("show"))
            candidate_id = candidate.get("id")
            candidate_genres = {
                item.casefold() for item in as_list(candidate.get("genres"))
                if isinstance(item, str)
            }
            shared_genres = candidate_genres.intersection(
                item.casefold() for item in genres
            )
            candidate_runtime = candidate.get("averageRuntime") or candidate.get("runtime")
            if target_genre and target_genre.casefold() not in candidate_genres:
                continue
            if target_channel and not recommendation_channel_matches(candidate, target_channel):
                continue
            if target_runtime is not None:
                if (
                    not isinstance(candidate_runtime, (int, float))
                    or not math.isfinite(candidate_runtime)
                ):
                    continue
                if abs(candidate_runtime - target_runtime) > config.RUNTIME_TOLERANCE_MINUTES:
                    continue
            if (
                candidate_id is None
                or candidate_id == original_id
                or not has_uk_availability(candidate)
                or (not target_channel and not target_genre and not shared_genres)
                or (
                    not target_genre
                    and show.get("type")
                    and candidate.get("type")
                    and str(show["type"]).casefold() != str(candidate["type"]).casefold()
                )
            ):
                continue
            same_language = bool(
                show.get("language")
                and candidate.get("language")
                and str(show["language"]).casefold() == str(candidate["language"]).casefold()
            )
            runtime_gap = (
                abs(source_runtime - candidate_runtime)
                if isinstance(source_runtime, (int, float))
                and isinstance(candidate_runtime, (int, float))
                else float("inf")
            )
            candidates[candidate_id] = (
                len(shared_genres),
                same_language,
                runtime_gap,
                candidate,
            )

    # Sort using the same relevance signals described above, then title for a
    # stable, predictable order when candidates otherwise tie.
    ranked = sorted(
        candidates.values(),
        key=lambda item: (
            -item[0],
            -item[1],
            item[2],
            display_text(item[3].get("name")).casefold(),
        ),
    )
    return [candidate for _, _, _, candidate in ranked[:limit]]


def choose_candidate(results, allow_default=True):
    """Prompt for a displayed result, optionally accepting the first by default.

    Returns ``None`` when the user chooses to search again.
    """
    choices = results[:config.MAX_RESULTS]
    while True:
        default = " [1]" if allow_default else ""
        entered = input(
            f"Choose a result number{default}, or press q to search again: "
        ).strip().casefold()
        if entered == "q":
            return None
        if not entered and allow_default:
            return as_dict(as_dict(choices[0]).get("show")) or as_dict(choices[0])
        if entered.isdigit() and 1 <= int(entered) <= len(choices):
            result = as_dict(choices[int(entered) - 1])
            return as_dict(result.get("show")) or result
        print(f"Enter a number from 1 to {len(choices)}, or q.")


# Main prompt loop and application entry point.
def search_loop():
    """Run the interactive console search, selection, and recommendation flow.

    A blank query retries the prompt, while ``q`` and end-of-input exit cleanly.
    """
    while True:
        # Read a title, allowing blank input to retry and q to exit.
        try:
            query = input("\nEnter a TV program or title to search (q to quit): ").strip()
        except EOFError:
            print("\nGoodbye.")
            return
        if query.casefold() == "q":
            print("Goodbye.")
            return
        if not query:
            print("Please enter a title.")
            continue

        # Preserve TVmaze's relevance order so users can choose among versions.
        results = request_json(
            f"{config.API_ROOT}{config.SEARCH_PATH}", {"q": query}
        )
        if results is None:
            continue
        if not isinstance(results, list):
            print("TVmaze returned an unexpected search response.")
            continue
        if not results:
            # Broaden a zero-result search into UK-only suggestions.
            print("No exact matches found.")
            suggestions = find_suggestions(query)
            if not suggestions:
                print(
                    "No alternatives were found. TVmaze focuses on TV programs, "
                    "series, and TV specials rather than theatrical feature films."
                )
                continue
            print_candidates(suggestions, "DID YOU MEAN?")
            selected = choose_candidate(suggestions, allow_default=False)
            if selected is None:
                continue
        else:
            # Ignore matches without UK network or web-channel country metadata.
            candidates = [as_dict(result).get("show") for result in results]
            candidates = [as_dict(show) for show in candidates if isinstance(show, dict)]
            if not candidates:
                print("TVmaze returned search results without show details.")
                continue
            uk_candidates = [show for show in candidates if has_uk_availability(show)]
            if not uk_candidates:
                # Explain which matches were filtered before offering UK alternatives.
                explain_non_uk_matches(candidates)
                suggestions = find_suggestions(query)
                if not suggestions:
                    print("No UK-listed alternatives were found. Try another title.")
                    continue
                print_candidates(suggestions, "UK-LISTED ALTERNATIVES")
                selected = choose_candidate(suggestions, allow_default=False)
                if selected is None:
                    continue
            else:
                if len(uk_candidates) > 1:
                    print_candidates(uk_candidates)
                    selected = choose_candidate(uk_candidates)
                    if selected is None:
                        continue
                else:
                    selected = uk_candidates[0]
                    print_candidates(uk_candidates, "MATCH")

        # Fetch embedded cast and episode details for the selected program.
        show_id = as_dict(selected).get("id")
        if show_id is None:
            print("The selected search result did not include a show ID.")
            continue
        show = request_json(
            f"{config.API_ROOT}{config.SHOW_PATH}/{show_id}",
            config.SHOW_EMBED_PARAMS,
        )
        if show is None:
            continue
        if not isinstance(show, dict):
            print("TVmaze returned unexpected show details.")
            continue

        # Let the user select recommendation criteria before printing the summary.
        recommendation_filters = choose_recommendation_filters(show)
        recommendations = (
            recommend_similar_shows(show, filters=recommendation_filters)
            if recommendation_filters is not None
            else []
        )
        print_show_summary(show, recommendations, recommendation_filters)


def main():
    """Start the lookup and handle Ctrl+C as a normal interactive exit."""
    try:
        search_loop()
    except KeyboardInterrupt:
        print("\nGoodbye.")


if __name__ == "__main__":
    main()
