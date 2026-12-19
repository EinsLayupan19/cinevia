"""TVmaze: open TV metadata (CC BY-SA), no key. https://www.tvmaze.com/api"""

from __future__ import annotations

from datetime import date, timedelta
from urllib.parse import quote

from .http import FetchError, cached, get_json, map_limit
from .itunes import top_tv_seasons
from .models import Title
from .util import normalize_name, strip_html, today_iso, unique_by, year_of

BASE = "https://api.tvmaze.com"


def parse_show(show: dict, itunes_collection_id: int | None = None) -> Title:
    image = show.get("image") or {}
    network = show.get("network") or show.get("webChannel") or {}
    return Title(
        id=f"t:{show['id']}",
        kind="tv",
        source_id=int(show["id"]),
        title=show.get("name") or "",
        year=year_of(show.get("premiered")),
        genres=list(show.get("genres") or []),
        summary=strip_html(show.get("summary")),
        poster=image.get("medium") or "",
        poster_large=image.get("original") or image.get("medium") or "",
        rating=(show.get("rating") or {}).get("average"),
        runtime_min=show.get("averageRuntime") or show.get("runtime"),
        credit=network.get("name"),
        popularity=show.get("weight") or 0,
        itunes_collection_id=itunes_collection_id,
        link=show.get("url"),
    )


def _has_poster(show: dict | None) -> bool:
    return bool(show and show.get("image"))


def trending_shows(limit: int = 16) -> list[Title]:
    """What sells on Apple TV right now, matched to TVmaze for posters and ratings."""

    def load() -> list[Title]:
        chart = unique_by(top_tv_seasons(40), lambda e: normalize_name(e.show_name))[:limit]

        def match(entry):
            try:
                show = get_json(f"{BASE}/singlesearch/shows?q={quote(entry.show_name)}")
            except FetchError:
                return None  # unmatched chart entries are simply skipped
            if not isinstance(show, dict) or not _has_poster(show):
                return None
            name = show.get("name")
            if not isinstance(name, str) or normalize_name(name) != normalize_name(entry.show_name):
                return None
            try:
                return parse_show(show, entry.collection_id)
            except (KeyError, TypeError, ValueError, AttributeError):
                return None

        return [t for t in map_limit(chart, 6, match) if t]

    return cached(f"tv-trending:{limit}", load)


def scheduled_shows(date: str) -> list[Title]:
    """Shows with an episode out on ``date`` (US networks plus worldwide streaming), most-followed first."""

    def load() -> list[Title]:
        def fetch_feed(url: str) -> object:
            try:
                return get_json(url)
            except FetchError:
                return None

        feeds = map_limit(
            [f"{BASE}/schedule?country=US&date={date}", f"{BASE}/schedule/web?date={date}"], 2, fetch_feed,
        )
        schedules = [feed for feed in feeds if isinstance(feed, list)]
        if not schedules:
            raise FetchError("Couldn't reach the TV schedules. Check your connection.")
        shows = []
        for entry in (item for schedule in schedules for item in schedule if isinstance(item, dict)):
            embedded = entry.get("_embedded")
            show = entry.get("show") or (embedded.get("show") if isinstance(embedded, dict) else None)
            if isinstance(show, dict) and type(show.get("id")) is int and isinstance(show.get("image"), dict) and _has_poster(show):
                shows.append(show)
        shows = unique_by(shows, lambda show: str(show["id"]))
        shows.sort(key=lambda s: s.get("weight") or 0, reverse=True)
        return [parse_show(s) for s in shows]

    return cached(f"tv-schedule:{date}", load)


def airing_today(limit: int = 30) -> list[Title]:
    return scheduled_shows(today_iso())[:limit]


def show_library() -> list[Title]:
    """Trending shows plus everything that aired yesterday or today, minus obscure entries."""

    today = today_iso()
    yesterday = (date.fromisoformat(today) - timedelta(days=1)).isoformat()

    def load() -> list[Title]:
        lists = []
        for fn in (trending_shows, lambda: scheduled_shows(today), lambda: scheduled_shows(yesterday)):
            try:
                lists.append(fn())
            except FetchError:
                continue
        if not lists:
            raise FetchError("Couldn't reach TVmaze. Check your connection.")
        pool = unique_by([t for lst in lists for t in lst], lambda t: t.id)
        return sorted([t for t in pool if t.popularity >= 60], key=lambda t: t.popularity, reverse=True)

    return cached(f"tv-library:{today}", load)


def search_shows(query: str) -> list[Title]:
    q = query.strip().lower()

    def load() -> list[Title]:
        data = get_json(f"{BASE}/search/shows?q={quote(q)}")
        if not isinstance(data, list):
            raise FetchError("TV search did not return a list of results.")
        titles = []
        for row in data:
            show = row.get("show") if isinstance(row, dict) else None
            name = show.get("name") if isinstance(show, dict) else None
            if not isinstance(name, str) or not name.strip():
                continue
            try:
                title = parse_show(show)
            except (KeyError, TypeError, ValueError, AttributeError):
                continue
            title.from_search = True
            titles.append(title)
        return titles

    return cached(f"tv-search:{q}", load)


def show_by_id(show_id: int) -> Title | None:
    def load() -> Title | None:
        show = get_json(f"{BASE}/shows/{show_id}")
        return parse_show(show) if show else None

    return cached(f"tv-by-id:{show_id}", load)


def show_details(show_id: int) -> dict:
    """Wide background art plus the top-billed cast."""

    def load() -> dict:
        show = get_json(f"{BASE}/shows/{show_id}?embed[]=images&embed[]=cast") or {}
        embedded = show.get("_embedded") if isinstance(show, dict) else None
        if not isinstance(embedded, dict):
            return {"backdrop": None, "cast": []}

        backdrop = None
        images = embedded.get("images")
        for image in images if isinstance(images, list) else []:
            if not isinstance(image, dict) or image.get("type") != "background":
                continue
            resolutions = image.get("resolutions")
            original = resolutions.get("original") if isinstance(resolutions, dict) else None
            url = original.get("url") if isinstance(original, dict) else None
            if isinstance(url, str) and url.strip():
                backdrop = url.strip()
                break

        cast = []
        credits = embedded.get("cast")
        for credit in credits if isinstance(credits, list) else []:
            person = credit.get("person") if isinstance(credit, dict) else None
            name = person.get("name") if isinstance(person, dict) else None
            if isinstance(name, str) and name.strip():
                cast.append(name.strip())
                if len(cast) == 6:
                    break
        return {"backdrop": backdrop, "cast": cast}

    return cached(f"tv-details:{show_id}", load)
