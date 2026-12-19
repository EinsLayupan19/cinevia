import unittest
from datetime import date, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from cinevia.data import catalog, http, itunes, tvmaze
from cinevia.data.catalog import OLDER, Filters, apply_filters, buckets_of, matches_query, merge_titles, year_options
from cinevia.data.itunes import artwork, parse_lookup_movie, parse_movie_entry
from cinevia.data.models import Title
from cinevia.data.tvmaze import parse_show
from cinevia.data.util import format_runtime, format_when, normalize_name, strip_html, today_iso

ART = "https://is1-ssl.mzstatic.com/image/thumb/Video211/v4/f3/a5/2000x3000_Verity.jpg/115x170bb.png"

RSS_ENTRY = {
    "im:name": {"label": "Verity"},
    "im:image": [{"label": ART.replace("115x170", "40x60")}, {"label": ART}],
    "summary": {"label": "A ghostwriter finds a chilling manuscript."},
    "link": [
        {"attributes": {"rel": "alternate", "type": "text/html", "href": "https://itunes.apple.com/us/movie/verity/id1"}},
        {
            "attributes": {
                "rel": "enclosure",
                "type": "video/x-m4v",
                "href": "https://video-ssl.itunes.apple.com/trailer.m4v",
                "im:assetType": "preview",
            }
        },
    ],
    "id": {"label": "https://itunes.apple.com/us/movie/verity/id6808034868", "attributes": {"im:id": "6808034868"}},
    "im:artist": {"label": "Michael Showalter"},
    "category": {"attributes": {"term": "Thriller", "label": "Thriller"}},
    "im:releaseDate": {"label": "2026-10-02T00:00:00-07:00"},
}

MAZE_SHOW = {
    "id": 54723,
    "url": "https://www.tvmaze.com/shows/54723/from",
    "name": "FROM",
    "genres": ["Drama", "Horror", "Science-Fiction"],
    "premiered": "2022-02-20",
    "averageRuntime": 51,
    "rating": {"average": 7.8},
    "weight": 100,
    "network": None,
    "webChannel": {"name": "MGM+"},
    "image": {"medium": "https://static.tvmaze.com/m.jpg", "original": "https://static.tvmaze.com/o.jpg"},
    "summary": "<p>Unravel the mystery of a <b>nightmarish</b> town &amp; its rules.</p>",
}


class UtilTests(unittest.TestCase):
    def test_cross_source_title_matching_keeps_letters_and_normalizes_accents(self):
        self.assertEqual(normalize_name("Café & Thé"), normalize_name("Cafe and The"))
        self.assertEqual(normalize_name("東京・ドラマ"), "東京トラマ")
        self.assertNotEqual(normalize_name("東京"), normalize_name("大阪"))

    def test_tv_schedule_uses_calendar_offsets(self):
        with patch("cinevia.data.util.date") as calendar:
            calendar.today.return_value = date(2028, 3, 1)
            self.assertEqual(today_iso(-1), "2028-02-29")
            self.assertEqual(today_iso(), "2028-03-01")
            self.assertEqual(today_iso(1), "2028-03-02")

    def test_strip_html(self):
        self.assertEqual(strip_html("<p>Tom &amp; Jerry&#39;s <i>chase</i></p>"), "Tom & Jerry's chase")
        self.assertEqual(strip_html(None), "")

    def test_normalize_name(self):
        self.assertEqual(normalize_name("FROM"), normalize_name("From"))
        self.assertEqual(normalize_name("The Bear"), "bear")
        self.assertEqual(normalize_name("Law & Order"), normalize_name("Law and Order"))

    def test_format_runtime(self):
        self.assertEqual(format_runtime(138), "2h 18m")
        self.assertEqual(format_runtime(45), "45m")
        self.assertEqual(format_runtime(120), "2h")
        self.assertIsNone(format_runtime(None))

    def test_format_when(self):
        now = datetime(2026, 11, 2, 20, 0)
        self.assertEqual(format_when(datetime(2026, 11, 2, 10, 2).timestamp(), now), "Today, 10:02 AM")
        self.assertEqual(format_when(datetime(2026, 11, 1, 21, 41).timestamp(), now), "Yesterday, 9:41 PM")
        self.assertEqual(format_when(datetime(2026, 3, 18, 18, 10).timestamp(), now), "Mar 18, 6:10 PM")


class HttpTests(unittest.TestCase):
    def test_catalog_cache_evicts_its_oldest_entry_at_capacity(self):
        with patch.object(http, "_cache", {}), patch.object(http, "MAX_MEMORY_CACHE", 2):
            for key in ("older", "middle", "recent"):
                self.assertEqual(http.cached(key, lambda: key), key)
            self.assertEqual(list(http._cache), ["middle", "recent"])
            self.assertEqual(http.cached("older", lambda: "reloaded"), "reloaded")

    def test_memory_cache_expires_even_when_wall_clock_goes_back(self):
        with patch.object(http, "_cache", {}), patch.object(http.time, "monotonic") as elapsed, \
             patch.object(http.time, "time") as clock:
            elapsed.return_value = 10
            clock.return_value = 100000
            self.assertEqual(http.cached("catalog", lambda: "first"), "first")
            elapsed.return_value += http.TTL_SECONDS + 1
            clock.return_value -= 3600
            self.assertEqual(http.cached("catalog", lambda: "new"), "new")

    def test_failed_cache_replacement_preserves_the_last_complete_file(self):
        url = "https://example.test/catalog"
        with TemporaryDirectory() as folder, patch.object(http, "DISK_DIR", Path(folder)):
            http._write_disk(url, {"version": 1})
            with patch.object(Path, "replace", side_effect=OSError("interrupted")):
                http._write_disk(url, {"version": 2})
            self.assertEqual(http._read_disk(url), {"version": 1})
            self.assertEqual(list(Path(folder).iterdir()), [http._disk_path(url)])

    def test_preview_probes_only_treat_missing_responses_as_absent(self):
        url = "https://example.test/preview.webm"
        missing = http.urllib.error.HTTPError(url, 404, "Not found", {}, None)
        busy = http.urllib.error.HTTPError(url, 503, "Unavailable", {}, None)
        with patch.object(http.urllib.request, "urlopen", side_effect=[missing, busy]):
            self.assertFalse(http.url_exists(url))
            with self.assertRaisesRegex(http.FetchError, "503"):
                http.url_exists(url)

    def test_corrupt_gzip_stream_becomes_a_fetch_error(self):
        with patch.object(http, "_read_disk", return_value=None), \
             patch.object(http.urllib.request, "urlopen") as open_url, \
             patch.object(http.gzip, "decompress", side_effect=http.zlib.error("bad deflate stream")) as unzip:
            response = open_url.return_value.__enter__.return_value
            response.headers = {"Content-Encoding": "GZip"}
            response.read.return_value = b"compressed bytes"
            with self.assertRaisesRegex(http.FetchError, "unreadable data"):
                http.get_json("https://example.test/compressed")
            unzip.assert_called_once()

    def test_get_json_wraps_invalid_text_and_gzip(self):
        for encoding, body in [("", bytes([255])), ("gzip", b"bad gzip"), ("", b"{")]:
            with self.subTest(encoding=encoding, body=body), \
                 patch.object(http, "_read_disk", return_value=None), \
                 patch.object(http.urllib.request, "urlopen") as open_url:
                response = open_url.return_value.__enter__.return_value
                response.headers = {"Content-Encoding": encoding}
                response.read.return_value = body
                with self.assertRaisesRegex(http.FetchError, "unreadable data"):
                    http.get_json("https://example.test/catalog")


class ParserTests(unittest.TestCase):
    def test_tv_search_keeps_good_matches_after_invalid_rows(self):
        good = {"id": 43, "name": "Example", "image": {"medium": "https://example.test/poster"}}
        invalid = {**good, "id": "unknown"}
        rows = [None, {"show": []}, {"show": invalid}, {"show": good}]
        with patch.object(tvmaze, "get_json", side_effect=[{"error": "down"}, rows]):
            with self.assertRaises(tvmaze.FetchError):
                tvmaze.search_shows("partial TV results")
            results = tvmaze.search_shows("partial TV results")
        self.assertEqual([title.id for title in results], ["t:43"])
        self.assertTrue(results[0].from_search)

    def test_tv_search_includes_named_shows_without_poster_art(self):
        rows = [{"show": {"id": 843, "name": "No cover yet", "image": None}},
                {"show": {"id": 844, "name": " "}}]
        with patch.object(tvmaze, "get_json", return_value=rows):
            results = tvmaze.search_shows("no cover yet")
        self.assertEqual([(title.id, title.title, title.poster) for title in results],
                         [("t:843", "No cover yet", "")])
        self.assertTrue(results[0].from_search)

    def test_movie_charts_retry_unavailable_feeds_and_keep_valid_rows(self):
        rows = [None, {"im:name": {"label": "Missing ID"}}, RSS_ENTRY]
        replies = [{"error": "down"}, {"feed": {"entry": rows}}]
        with patch.object(itunes, "get_json", side_effect=replies):
            with self.assertRaises(itunes.FetchError):
                itunes.top_movies(4321)
            movies = itunes.top_movies(4321)
        self.assertEqual([film.title for film in movies], ["Verity"])
        self.assertEqual(movies[0].popularity, 998)

    def test_trending_tv_keeps_valid_matches_after_incomplete_lookup_rows(self):
        chart = [itunes.TvChartEntry(i, name, i + 500) for i, name in enumerate(
            ["Missing", "Broken", "Example"]
        )]
        replies = {
            "Missing": [],
            "Broken": {"name": "Broken", "image": {"medium": "broken-poster"}},
            "Example": dict(MAZE_SHOW, id=804, name="Example"),
        }
        with (patch.object(http, "_cache", {}),
              patch.object(tvmaze, "top_tv_seasons", return_value=chart),
              patch.object(tvmaze, "get_json", side_effect=lambda url: replies[url.rsplit("=", 1)[-1]])):
            results = tvmaze.trending_shows()
        self.assertEqual([title.id for title in results], ["t:804"])
        self.assertEqual(results[0].itunes_collection_id, 502)

    def test_tv_library_fetches_dates_from_the_same_calendar_day_as_its_cache_key(self):
        with patch.object(tvmaze, "today_iso", side_effect=["2099-03-01", "2099-03-02"]) as calendar, \
             patch.object(tvmaze, "trending_shows", return_value=[]), \
             patch.object(tvmaze, "scheduled_shows", return_value=[]) as schedule:
            self.assertEqual(tvmaze.show_library(), [])
            calendar.assert_called_once_with()
            self.assertEqual([args.args[0] for args in schedule.call_args_list], ["2099-03-01", "2099-02-28"])

    def test_tv_schedule_skips_incomplete_rows_without_hiding_other_shows(self):
        show = {"id": 666, "name": "Example", "image": {"medium": "https://example.test/poster"}}
        rows = [None, {"_embedded": []}, {"show": {"image": "not an image record"}},
                {"_embedded": {"show": show}}]
        with patch.object(tvmaze, "get_json", return_value=rows):
            self.assertEqual([title.id for title in tvmaze.scheduled_shows("2099-02-02")], ["t:666"])

    def test_tv_schedule_keeps_successful_feed_when_the_other_raises(self):
        episode = {"_embedded": {"show": {
            "id": 520, "name": "Example", "image": {"medium": "https://example.test/poster"},
        }}}

        def fetch(url):
            if "country=US" in url:
                raise tvmaze.FetchError("network unavailable")
            return [episode]

        with patch.object(tvmaze, "get_json", side_effect=fetch):
            self.assertEqual([title.id for title in tvmaze.scheduled_shows("2099-02-01")], ["t:520"])

    def test_tv_schedule_retries_after_a_complete_outage(self):
        with patch.object(tvmaze, "map_limit", side_effect=[[None, None], [[], None]]) as fetch:
            with self.assertRaises(tvmaze.FetchError):
                tvmaze.scheduled_shows("2099-01-01")
            self.assertEqual(tvmaze.scheduled_shows("2099-01-01"), [])
            self.assertEqual(fetch.call_count, 2)

    def test_show_details_uses_available_art_and_cast(self):
        reply = {"_embedded": {
            "images": [
                {"type": "background", "resolutions": {}},
                {"type": "background", "resolutions": {"original": {"url": "https://example.test/art"}}},
            ],
            "cast": [{"person": None}, {"person": {"name": "Lead Actor"}}],
        }}
        with patch.object(tvmaze, "get_json", return_value=reply):
            self.assertEqual(tvmaze.show_details(10001), {
                "backdrop": "https://example.test/art", "cast": ["Lead Actor"],
            })


    def test_show_details_keeps_usable_rows_after_malformed_metadata(self):
        reply = {"_embedded": {
            "images": [
                None,
                {"type": "background", "resolutions": ["original"]},
                {"type": "background", "resolutions": {"original": {"url": " "}}},
                {"type": "background", "resolutions": {"original": {"url": "https://example.test/art"}}},
            ],
            "cast": [None, {"person": "unknown"}, {"person": {"name": " "}},
                     {"person": {"name": "Lead Actor"}}],
        }}
        with patch.object(tvmaze, "get_json", return_value=reply):
            self.assertEqual(tvmaze.show_details(10003), {
                "backdrop": "https://example.test/art", "cast": ["Lead Actor"],
            })

    def test_show_details_lists_cast_without_a_usable_backdrop(self):
        reply = {"_embedded": {"images": None, "cast": [{"person": {"name": "Lead Actor"}}]}}
        with patch.object(tvmaze, "get_json", return_value=reply):
            self.assertEqual(tvmaze.show_details(10002), {"backdrop": None, "cast": ["Lead Actor"]})

    def test_artwork_resize(self):
        self.assertTrue(artwork(ART, 400, 600).endswith("2000x3000_Verity.jpg/400x600bb.jpg"))
        self.assertTrue(artwork(ART, 1600, 900, "cc").endswith("/1600x900cc.jpg"))

    def test_chart_entry_with_trailer(self):
        t = parse_movie_entry(RSS_ENTRY, 0)
        self.assertEqual(t.id, "m:6808034868")
        self.assertEqual((t.title, t.year, t.genres), ("Verity", 2026, ["Thriller"]))
        self.assertEqual(t.trailer, "https://video-ssl.itunes.apple.com/trailer.m4v")
        self.assertEqual(t.credit, "Michael Showalter")
        self.assertTrue(t.poster.endswith("400x600bb.jpg"))

    def test_chart_entry_with_single_link(self):
        entry = dict(RSS_ENTRY, link={"attributes": {"rel": "alternate", "href": "https://x"}})
        self.assertIsNone(parse_movie_entry(entry, 3).trailer)

    def test_lookup_movie(self):
        t = parse_lookup_movie(
            {
                "kind": "feature-movie",
                "trackId": 6808034868,
                "trackName": "Verity",
                "artworkUrl100": ART.replace("115x170bb.png", "100x100bb.jpg"),
                "releaseDate": "2026-10-02T07:00:00Z",
                "trackTimeMillis": 7030834,
                "contentAdvisoryRating": "R",
                "primaryGenreName": "Thriller",
                "shortDescription": "Short.",
            }
        )
        self.assertEqual((t.id, t.year, t.runtime_min, t.certification, t.summary), ("m:6808034868", 2026, 117, "R", "Short."))
        self.assertIsNone(parse_lookup_movie({"kind": "tv-episode", "trackId": 1, "trackName": "x"}))

    def test_show(self):
        t = parse_show(MAZE_SHOW, 42)
        self.assertEqual((t.id, t.kind, t.year, t.rating, t.runtime_min), ("t:54723", "tv", 2022, 7.8, 51))
        self.assertEqual(t.credit, "MGM+")
        self.assertEqual(t.itunes_collection_id, 42)
        self.assertEqual(t.summary, "Unravel the mystery of a nightmarish town & its rules.")

    def test_round_trip_through_dict(self):
        t = parse_show(MAZE_SHOW)
        self.assertEqual(Title.from_dict(t.to_dict()), t)
        self.assertEqual(t.with_details({"backdrop": "b.jpg", "cast": []}).backdrop, "b.jpg")


def movie(id_: str, genres: list[str], popularity: float) -> Title:
    return Title(id=id_, kind="movie", source_id=1, title=f"Movie {id_}", genres=genres, popularity=popularity)


class CatalogTests(unittest.TestCase):
    def test_saved_song_related_titles_do_not_request_tv_data(self):
        song = Title(id="s:12", kind="song", source_id=12, title="Example")
        with patch.object(catalog.tvmaze, "show_library") as shows:
            self.assertEqual(catalog.more_like_this(song), [])
            shows.assert_not_called()

    def test_query_matches_unicode_titles_and_credits(self):
        title = Title(id="m:1", kind="movie", source_id=1, title="Die Straße", credit="Groß")
        self.assertTrue(matches_query(title, "STRASSE"))
        self.assertTrue(matches_query(title, "gross"))
        self.assertFalse(matches_query(title, "other"))

    def test_discover_search_survives_a_catalog_outage(self):
        show = Title(id="t:1", kind="tv", source_id=1, title="Example")
        with patch.object(catalog, "everything", side_effect=catalog.FetchError("offline")), \
             patch.object(catalog.tvmaze, "search_shows", return_value=[show]) as search:
            self.assertEqual(catalog.discover_pool(" Example "), [show])
            search.assert_called_once_with("Example")

    def test_discover_search_reports_a_complete_outage(self):
        with patch.object(catalog, "everything", side_effect=catalog.FetchError("offline")), \
             patch.object(catalog.tvmaze, "search_shows", side_effect=catalog.FetchError("offline")):
            with self.assertRaises(catalog.FetchError):
                catalog.discover_pool("Example")

    def test_merge_keeps_genres_and_best_rank(self):
        merged = merge_titles([[movie("m:1", ["Drama"], 990)], [movie("m:1", ["Thriller"], 999), movie("m:2", [], 1)]])
        self.assertEqual(len(merged), 2)
        self.assertEqual((merged[0].genres, merged[0].popularity), (["Drama", "Thriller"], 999))

    def test_buckets(self):
        self.assertEqual(buckets_of(parse_show(MAZE_SHOW)), ["Drama", "Horror", "Science Fiction"])
        self.assertEqual(buckets_of(movie("m:3", ["Sci-Fi & Fantasy"], 0)), ["Fantasy", "Science Fiction"])

    def test_query_match(self):
        t = parse_movie_entry(RSS_ENTRY, 0)
        self.assertTrue(matches_query(t, "veri"))
        self.assertTrue(matches_query(t, "showalter"))
        self.assertFalse(matches_query(t, "dune"))
        self.assertFalse(matches_query(t, "  "))


class FilterTests(unittest.TestCase):
    def test_discover_filters_keep_casefolded_catalog_results(self):
        film = Title(id="m:202", kind="movie", source_id=202, title="Die Straße")
        self.assertEqual(apply_filters([film], Filters(query="STRASSE")), [film])

    today = date(2026, 11, 2)

    def setUp(self):
        self.film = parse_movie_entry(RSS_ENTRY, 0)
        self.show = parse_show(MAZE_SHOW)
        self.old = parse_show(dict(MAZE_SHOW, id=9, name="Twin Peaks", premiered="1990-04-08", rating={"average": 8.6}, weight=99))
        self.all = [self.film, self.show, self.old]

    def names(self, f: Filters) -> list[str]:
        return [t.title for t in apply_filters(self.all, f, self.today)]

    def test_default_is_popularity(self):
        self.assertEqual(self.names(Filters()), ["Verity", "FROM", "Twin Peaks"])

    def test_filters(self):
        self.assertEqual(len(self.names(Filters(type="TV Shows"))), 2)
        self.assertEqual(self.names(Filters(genre="Thriller")), ["Verity"])
        self.assertEqual(self.names(Filters(year="2022")), ["FROM"])
        self.assertEqual(self.names(Filters(year=OLDER)), ["Twin Peaks"])
        self.assertEqual(self.names(Filters(rating="8+")), ["Twin Peaks"])

    def test_query_and_sort(self):
        self.assertEqual(self.names(Filters(query="peaks")), ["Twin Peaks"])
        self.assertEqual(self.names(Filters(sort="Oldest First"))[0], "Twin Peaks")
        self.assertEqual(self.names(Filters(sort="Alphabetical (A-Z)"))[0], "FROM")

    def test_year_options(self):
        self.assertEqual(year_options(self.today), ["All Years", "2026", "2025", "2024", "2023", "2022", OLDER])

    def test_genre_options_match_buckets(self):
        self.assertEqual(catalog.GENRE_OPTIONS[1:], list(catalog.GENRE_BUCKETS))


class AppleMetadataTests(unittest.TestCase):
    def setUp(self):
        cache = patch.object(http, "_cache", {})
        cache.start()
        self.addCleanup(cache.stop)

    def test_movie_details_only_use_the_requested_movie(self):
        unrelated = {"kind": "feature-movie", "trackId": 20, "previewUrl": "unrelated"}
        matching = {"kind": "feature-movie", "trackId": 21, "previewUrl": "requested",
                    "trackTimeMillis": 6000000}
        with patch.object(itunes, "get_json", return_value={"results": [None, unrelated, matching]}):
            self.assertEqual(itunes.movie_details(21)["trailer"], "requested")
            self.assertEqual(itunes.movie_details(21)["runtime_min"], 100)
            self.assertEqual(itunes.movie_details(22), {})

    def test_movie_details_keep_usable_fields_when_runtime_is_invalid(self):
        for source_id, runtime in enumerate(["unknown", -1, True, float("inf")], start=101):
            movie = {
                "kind": "feature-movie", "trackId": source_id, "trackName": "Example",
                "trackTimeMillis": runtime, "previewUrl": "preview", "longDescription": "Synopsis",
            }
            with self.subTest(runtime=runtime), patch.object(itunes, "get_json", return_value={"results": [movie]}):
                details = itunes.movie_details(source_id)
                self.assertEqual(details["trailer"], "preview")
                self.assertEqual(details["summary"], "Synopsis")
                self.assertIsNone(details["runtime_min"])
                self.assertIsNone(itunes.parse_lookup_movie(movie).runtime_min)

    def test_season_preview_prioritizes_numbered_episodes_with_usable_previews(self):
        def episode(url, number):
            return {"kind": "tv-episode", "previewUrl": url, "trackNumber": number}

        rows = [None, episode("unnumbered", None), episode("malformed", "1"),
                episode(" \t ", 1), episode("third", 3), episode("second", 2)]
        with patch.object(itunes, "get_json", return_value={"results": rows}):
            self.assertEqual(itunes._season_preview(25), "second")
        with patch.object(itunes, "get_json", return_value={"results": rows[:4]}):
            self.assertEqual(itunes._season_preview(25), "unnumbered")

    def test_numeric_show_names_and_collection_ids_do_not_share_teasers(self):
        season = {"collectionId": 99, "artistName": "24"}
        with (patch.object(itunes, "get_json", return_value={"results": [season]}),
              patch.object(itunes, "_season_preview", side_effect=lambda cid: f"preview-{cid}")):
            self.assertEqual(itunes.tv_teaser("24"), "preview-99")
            self.assertEqual(itunes.tv_teaser("Other Show", 24), "preview-24")
            self.assertEqual(itunes.tv_teaser("24"), "preview-99")

    def test_tv_teaser_skips_malformed_and_duplicate_seasons(self):
        latest = {"collectionId": 44, "artistName": "Example", "releaseDate": "2025-01-01"}
        earlier = {"collectionId": 23, "artistName": "EXAMPLE", "releaseDate": 2024}
        wrong_show = {"collectionId": 78, "artistName": "Another show", "releaseDate": "2026-01-01"}
        malformed = {"collectionId": 37, "artistName": ["Example"]}
        rows = [None, malformed, earlier, latest, latest, latest, wrong_show]
        with (patch.object(itunes, "get_json", return_value={"results": rows}),
              patch.object(itunes, "_season_preview", side_effect=[None, "preview"]) as lookup):
            self.assertEqual(itunes.tv_teaser("Example"), "preview")
            self.assertEqual([call.args[0] for call in lookup.call_args_list], [44, 23])

    def test_tv_teaser_tries_another_season_after_a_lookup_error(self):
        rows = [{"collectionId": cid, "artistName": "Example"} for cid in (88, 89, 90)]
        with (patch.object(itunes, "get_json", return_value={"results": rows}),
              patch.object(itunes, "_season_preview",
                           side_effect=[itunes.FetchError("down"), itunes.FetchError("busy"), "playable"]) as lookup):
            self.assertEqual(itunes.tv_teaser("Example", 88), "playable")
            self.assertEqual([call.args[0] for call in lookup.call_args_list], [88, 89, 90])

    def test_tv_teaser_does_not_cache_lookup_errors_as_missing_previews(self):
        rows = [{"collectionId": 91, "artistName": "Example"}]
        with (patch.object(itunes, "get_json", return_value={"results": rows}),
              patch.object(itunes, "_season_preview", side_effect=[itunes.FetchError("down"), "recovered"])):
            with self.assertRaises(itunes.FetchError):
                itunes.tv_teaser("Example")
            self.assertEqual(itunes.tv_teaser("Example"), "recovered")

    def test_tv_teaser_retries_malformed_search_response(self):
        season = {"collectionId": 11, "artistName": "Another Example"}
        with (patch.object(itunes, "get_json", side_effect=[{"results": "bad"}, {"results": [season]}]),
              patch.object(itunes, "_season_preview", return_value="preview")):
            with self.assertRaises(itunes.FetchError):
                itunes.tv_teaser("Another Example")
            self.assertEqual(itunes.tv_teaser("Another Example"), "preview")

    def test_tv_chart_skips_bad_rows_without_changing_valid_rank(self):
        valid = {"im:artist": {"label": "Example"}, "id": {"attributes": {"im:id": "27"}}}
        missing_id = {"im:name": {"label": "Missing ID"}}
        unnamed = {"id": {"attributes": {"im:id": "11"}}}
        with patch.object(itunes, "get_json", return_value={"feed": {"entry": [None, missing_id, unnamed, valid]}}):
            self.assertEqual(itunes.top_tv_seasons(), [itunes.TvChartEntry(3, "Example", 27)])

    def test_tv_chart_reports_an_invalid_feed(self):
        with patch.object(itunes, "get_json", return_value={"feed": None}):
            with self.assertRaises(itunes.FetchError):
                itunes.top_tv_seasons()


if __name__ == "__main__":
    unittest.main()
