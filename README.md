# TVmaze CLI Lookup

`tvmaze_lookup.py` searches the public, keyless TVmaze API and prints details
for television programs, series, and specials in the console. Search results,
fallback suggestions, and recommendations are restricted to shows whose
network or web channel has UK country metadata.

## Features

- Search titles and choose among matching UK-listed shows.
- Get broader UK suggestions when no UK-available result matches.
- View show details, ratings, runtime, broadcast schedule, on-demand listing,
  top-billed cast, episode counts, previous/next episodes, and synopsis.
- Choose recommendations based on shared genres, the same UK channel, similar
  runtime, both channel and runtime, or a custom genre/runtime such as Comedy
  around 30 minutes.

Runtime recommendations match within five minutes by default. TVmaze's
`webChannel` field is displayed as an on-demand listing; it does not guarantee
current streaming rights or availability. UK filtering depends on the country
metadata TVmaze provides. A show with no UK country listing is excluded; that
does not prove it is unavailable in the UK, since TVmaze does not provide
complete regional streaming-rights data.

## Run

From this directory, install the dependency and start the CLI:

```powershell
python -m pip install -r requirements.txt
python .\tvmaze_lookup.py
```

Enter a title when prompted. If several UK-available shows match, choose a
result number or press Enter to inspect the first one. After the details load,
choose `C` for the same UK channel, `R` for similar runtime, `B` for both, or
`T` to enter a genre and runtime. Press Enter for genre-based recommendations
or `N` to skip them. At the next title prompt, enter `q` to quit.

TVmaze focuses on television programs and specials; theatrical films may not
have results.

## Configuration

Edit `tvmaze_config.py` to change API endpoints, request timeouts and retry
limits, result limits, UK country metadata, fallback-search stop words, and
the runtime matching tolerance.
