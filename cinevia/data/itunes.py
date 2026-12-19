"""Apple's public iTunes Store feeds: current movie charts with official trailers,
and TV seasons whose episodes carry short preview clips. No key needed."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from urllib.parse import quote

from .http import FetchError, cached, get_json
from .models import Title
from .util import normalize_name, year_of

BASE = "https://itunes.apple.com"

MOVIE_GENRES = [
    (4401, "Action & Adventure"),
    (4413, "Sci-Fi & Fantasy"),
    (4404, "Comedy"),
    (4406, "Drama"),
    (4416, "Thriller"),
    (4408, "Horror"),
    (4412, "Romance"),
    (4410, "Kids & Family"),
    (4402, "Anime"),
    (4405, "Documentary"),
]


def artwork(url: str, w: int, h: int, mode: str = "bb") -> str:
    """Rewrites an mzstatic artwork URL to a size (``bb`` fit, ``cc`` center crop)."""
    return re.sub(r"/\d+x\d+[a-z]*\.(?:jpg|png|webp)$", f"/{w}x{h}{mode}.jpg", url, flags=re.I)


def _as_list(v) -> list:
    if v is None:
        return []
    return v if isinstance(v, list) else [v]


def _label(entry: dict, key: str) -> str | None:
    v = entry.get(key)
    return v.get("label") if isinstance(v, dict) else None


def parse_movie_entry(entry: dict, rank: int) -> Title:
    source_id = int(entry["id"]["attributes"]["im:id"])
    art = (entry.get("im:image") or [{}])[-1].get("label", "")
    links = _as_list(entry.get("link"))
    trailer = next(
        (
            l["attributes"]["href"]
            for l in links
            if l["attributes"].get("rel") == "enclosure" and l["attributes"].get("im:assetType") == "preview"
        ),
        None,
    )
    page = next((l["attributes"]["href"] for l in links if l["attributes"].get("rel") == "alternate"), None)
    genre = entry.get("category", {}).get("attributes", {}).get("label")
    return Title(
        id=f"m:{source_id}",
        kind="movie",
        source_id=source_id,
        title=_label(entry, "im:name") or "",
        year=year_of(_label(entry, "im:releaseDate")),
        genres=[genre] if genre else [],
        summary=_label(entry, "summary") or "",
        poster=artwork(art, 400, 600),
        poster_large=artwork(art, 1000, 1500),
        trailer=trailer,
        credit=_label(entry, "im:artist"),
        popularity=1000 - rank,
        link=page,
    )


def _parse_chart(data: object, parse: Callable[[dict, int], Title | None], unavailable: str) -> list[Title]:
    if not isinstance(data, dict) or not isinstance(data.get("feed"), dict):
        raise FetchError(unavailable)
    titles = []
    for rank, entry in enumerate(_as_list(data["feed"].get("entry"))):
        if not isinstance(entry, dict):
            continue
        try:
            title = parse(entry, rank)
        except (KeyError, TypeError, ValueError, AttributeError):
            continue
        if title is not None and title.title:
            titles.append(title)
    return titles


def top_movies(genre_id: int | None = None, limit: int = 50) -> list[Title]:
    genre = f"genre={genre_id}/" if genre_id else ""

    def load() -> list[Title]:
        data = get_json(f"{BASE}/us/rss/topmovies/limit={limit}/{genre}json")
        return _parse_chart(data, parse_movie_entry, "The movie chart was not available.")

    return cached(f"movies:{genre_id or 'all'}:{limit}", load)


def _runtime_minutes(milliseconds: object) -> int | None:
    if not isinstance(milliseconds, (int, float)) or isinstance(milliseconds, bool) or milliseconds <= 0:
        return None
    try:
        return round(milliseconds / 60000)
    except (OverflowError, ValueError):
        return None


def parse_lookup_movie(m: dict) -> Title | None:
    if m.get("kind") != "feature-movie" or not m.get("trackId") or not m.get("trackName"):
        return None
    art = m.get("artworkUrl100", "")
    return Title(
        id=f"m:{m['trackId']}",
        kind="movie",
        source_id=int(m["trackId"]),
        title=m["trackName"],
        year=year_of(m.get("releaseDate")),
        genres=[m["primaryGenreName"]] if m.get("primaryGenreName") else [],
        summary=m.get("shortDescription") or m.get("longDescription") or "",
        poster=artwork(art, 400, 600) if art else "",
        poster_large=artwork(art, 1000, 1500) if art else "",
        trailer=m.get("previewUrl"),
        credit=m.get("artistName"),
        certification=m.get("contentAdvisoryRating"),
        runtime_min=_runtime_minutes(m.get("trackTimeMillis")),
        link=m.get("trackViewUrl"),
    )


def movie_details(source_id: int) -> dict:
    """Runtime, rating and the long synopsis the chart feed leaves out."""

    def load() -> dict:
        data = get_json(f"{BASE}/lookup?id={source_id}&country=us") or {}
        results = data.get("results") if isinstance(data, dict) else None
        if not isinstance(results, list):
            return {}
        m = next(
            (row for row in results if isinstance(row, dict)
             and row.get("kind") == "feature-movie" and row.get("trackId") == source_id),
            None,
        )
        if m is None:
            return {}
        return {
            "runtime_min": _runtime_minutes(m.get("trackTimeMillis")),
            "certification": m.get("contentAdvisoryRating"),
            "summary": m.get("longDescription"),
            "trailer": m.get("previewUrl"),
        }

    return cached(f"movie-details:{source_id}", load)


@dataclass(frozen=True)
class TvChartEntry:
    rank: int
    show_name: str
    collection_id: int


def top_tv_seasons(limit: int = 40) -> list[TvChartEntry]:
    """Apple TV's best-selling TV seasons right now: our "trending" signal for TV."""

    def load() -> list[TvChartEntry]:
        data = get_json(f"{BASE}/us/rss/toptvseasons/limit={limit}/json")
        if not isinstance(data, dict) or not isinstance(data.get("feed"), dict):
            raise FetchError("The Apple TV chart was not available.")
        seasons = []
        for rank, entry in enumerate(_as_list(data["feed"].get("entry"))):
            if not isinstance(entry, dict):
                continue
            show_name = _label(entry, "im:artist") or _label(entry, "im:name")
            if not isinstance(show_name, str) or not show_name.strip():
                continue
            try:
                collection_id = int(entry["id"]["attributes"]["im:id"])
            except (KeyError, TypeError, ValueError, OverflowError):
                continue
            if collection_id > 0:
                seasons.append(TvChartEntry(rank, show_name, collection_id))
        return seasons

    return cached(f"tv-chart:{limit}", load)


def _season_preview(collection_id: int) -> str | None:
    data = get_json(f"{BASE}/lookup?id={collection_id}&entity=tvEpisode&country=us&limit=50") or {}
    results = data.get("results") if isinstance(data, dict) else None
    if not isinstance(results, list):
        return None

    def episode_number(row: dict) -> int | float:
        number = row.get("trackNumber")
        return number if type(number) is int and number > 0 else float("inf")

    episodes = [
        row for row in results if isinstance(row, dict) and row.get("kind") == "tv-episode"
        and isinstance(row.get("previewUrl"), str) and row["previewUrl"].strip()
    ]
    episode = min(episodes, key=episode_number, default=None)
    return episode["previewUrl"] if episode else None


def tv_teaser(show_name: str, collection_id: int | None = None) -> str | None:
    """Preview of the first episode of the show's latest Apple TV season.
    Matches by exact (normalized) name so we never play another series' clip."""

    def load() -> str | None:
        lookup_error = None

        def preview(season_id: int) -> str | None:
            nonlocal lookup_error
            try:
                return _season_preview(season_id)
            except FetchError as error:
                lookup_error = error
                return None

        if collection_id:
            url = preview(collection_id)
            if url:
                return url
        data = get_json(
            f"{BASE}/search?term={quote(show_name)}&media=tvShow&entity=tvSeason&attribute=showTerm&country=us&limit=25"
        )
        if data is None:
            if lookup_error is not None:
                raise lookup_error
            return None
        rows = data.get("results") if isinstance(data, dict) else None
        if not isinstance(rows, list):
            raise FetchError("The Apple TV search did not return a list of seasons.")

        seasons = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            season_id, artist = row.get("collectionId"), row.get("artistName")
            if type(season_id) is int and season_id > 0 and isinstance(artist, str) and normalize_name(artist) == name:
                released = row.get("releaseDate")
                seasons.append((released if isinstance(released, str) else "", season_id))
        seasons.sort(key=lambda season: season[0], reverse=True)
        season_ids = list(dict.fromkeys(season_id for _, season_id in seasons if season_id != collection_id))
        for season_id in season_ids[:3]:
            url = preview(season_id)
            if url:
                return url
        if lookup_error is not None:
            raise lookup_error
        return None

    name = normalize_name(show_name)
    key = f"collection:{collection_id}:{name}" if collection_id else f"name:{name}"
    return cached(f"tv-teaser:{key}", load)
