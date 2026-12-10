"""Settings used by the TVmaze command-line lookup."""


# TVmaze API endpoint paths are joined to the API root by the lookup script.
API_ROOT = "https://api.tvmaze.com"
SEARCH_PATH = "/search/shows"
SHOW_PATH = "/shows"
SHOW_EMBED_PARAMS = {"embed[]": ["episodes", "cast"]}

# Keep API waits and rate-limit retries bounded.
REQUEST_TIMEOUT_SECONDS = 10
RATE_LIMIT_RETRIES = 1
RETRY_AFTER_DEFAULT_SECONDS = 2
RETRY_AFTER_MIN_SECONDS = 1
RETRY_AFTER_MAX_SECONDS = 5

# Limit output and API searches so results stay useful and requests modest.
MAX_RESULTS = 5
MAX_GENRE_SEARCHES = 3
MAX_FALLBACK_QUERIES = 3
RUNTIME_TOLERANCE_MINUTES = 5
UK_COUNTRY_CODES = frozenset({"GB", "UK"})
UK_COUNTRY_NAMES = frozenset({"united kingdom", "uk", "great britain"})
STOP_WORDS = frozenset({"a", "an", "and", "for", "of", "the", "tv", "show", "series"})
