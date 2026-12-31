"""
Run from the repo root: python -m pytest test
(needs api/requirements.txt and pytest; no AWS or network access is used)
"""
import io
import os
import sys
from pathlib import Path

import pytest

os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
os.environ.setdefault("AWS_ACCESS_KEY_ID", "test")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "test")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "api"))

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from PIL import Image  # noqa: E402

import poster_worker  # noqa: E402
from routes import movies as movie_routes  # noqa: E402
from services import movie_import, movie_jobs, movies  # noqa: E402

FILM = "https://letterboxd.com/film/{}/"


class FakeResponse:
    def __init__(self, url, content=b"", status_code=200):
        self.url, self.content, self.status_code = url, content, status_code


def film_page(title):
    return (
        f'<meta property="og:title" content="{title}">'
        f'<script type="application/ld+json">{{"@type":"Movie","image":"https://img/{title}.jpg",'
        f'"director":[{{"name":"Someone"}}]}}</script>'
    ).encode()


@pytest.fixture
def cache(monkeypatch):
    store = {}
    monkeypatch.setattr(movie_import, "_get_cached_item", lambda username: store.get(username))
    monkeypatch.setattr(
        movie_import,
        "_save_movies",
        lambda username, items, is_complete: store.update({username: {"movies": items, "is_complete": is_complete}}),
    )
    monkeypatch.setattr(movie_import.time, "sleep", lambda seconds: None)
    return store


@pytest.mark.parametrize(
    "url, expected",
    [
        ("https://letterboxd.com/film/the-holiday/", FILM.format("the-holiday")),
        ("https://letterboxd.com/hannasun/film/the-holiday/1/", FILM.format("the-holiday")),
        ("https://letterboxd.com/hannasun/list/best-of-2026/", None),
        ("https://evil.example/film/the-holiday/", None),
        ("https://letterboxd.com.evil.example/film/x/", None),
        ("", None),
    ],
)
def test_canonical_film_url(url, expected):
    assert movies.canonical_film_url(url) == expected


def test_parse_export_is_newest_first_and_unique():
    entries = movie_import.parse_letterboxd_csv(
        "\ufeffDate,Name,Year,Letterboxd URI,Rating\n"
        "2024-01-01,Old,2000,https://boxd.it/aaa,3.5\n"
        "2025-01-01,First that day,2001,https://boxd.it/bbb,\n"
        "2025-01-01,Second that day,2002,https://boxd.it/ccc,5\n"
        "2025-01-01,Repeat,2002,https://boxd.it/ccc,5\n"
        "2025-02-01,Not Letterboxd,2002,http://169.254.169.254/latest/meta-data,5\n"
    )
    assert entries == [
        {"uri": "https://boxd.it/ccc", "rating": "★★★★★"},
        {"uri": "https://boxd.it/bbb", "rating": None},
        {"uri": "https://boxd.it/aaa", "rating": "★★★½"},
    ]


@pytest.mark.parametrize("text", ["", "Name,Year\nX,2000\n", "Letterboxd URI\nhttps://example.com/\n"])
def test_parse_rejects_unusable_files(text):
    with pytest.raises(ValueError):
        movie_import.parse_letterboxd_csv(text)


def test_import_resolves_short_links_and_keeps_cached_details(cache, monkeypatch):
    cache["u"] = {
        "movies": [
            {"title": "A", "letterboxd_url": "https://letterboxd.com/film/a/1/", "poster_url": "p", "review": "nice"},
            {"title": "A list", "letterboxd_url": "https://letterboxd.com/u/list/x/", "poster_url": None},
            {"title": "Other", "letterboxd_url": FILM.format("other"), "poster_url": "o"},
        ]
    }
    requested = []

    def fake_request(url):
        requested.append(url)
        return {
            "https://boxd.it/b": FakeResponse(FILM.format("b"), film_page("B")),
            "https://boxd.it/user": FakeResponse("https://letterboxd.com/someone/"),
            FILM.format("gone"): FakeResponse(FILM.format("gone"), status_code=404),
        }[url]

    monkeypatch.setattr(movie_import, "make_request", fake_request)
    entries = [
        {"uri": uri, "rating": None}
        for uri in ("https://boxd.it/b", FILM.format("a"), "https://boxd.it/user", FILM.format("gone"))
    ]

    result = movie_import.import_movies("u", entries)

    assert result == {"success": True, "message": "Imported 2 of 4 films for u", "count": 3}
    assert [m["letterboxd_url"] for m in cache["u"]["movies"]] == [FILM.format(s) for s in ("b", "a", "other")]
    assert cache["u"]["movies"][0]["poster_url"] == "https://img/B.jpg"
    assert cache["u"]["movies"][1]["review"] == "nice"
    assert cache["u"]["is_complete"] is False
    assert FILM.format("a") not in requested

    # A second import only retries what is still missing.
    requested.clear()
    movie_import.import_movies("u", entries)
    assert sorted(requested) == ["https://boxd.it/user", FILM.format("gone")]


def test_import_that_loads_nothing_fails_and_keeps_the_cache(cache, monkeypatch):
    monkeypatch.setattr(movie_import, "make_request", lambda url: None)
    result = movie_import.import_movies("u", [{"uri": FILM.format("a"), "rating": None}])
    assert result["success"] is False
    assert cache == {}


def test_import_checkpoints_large_lists(cache, monkeypatch):
    saves = []
    monkeypatch.setattr(movie_import, "make_request", lambda url: FakeResponse(url, film_page("X")))
    monkeypatch.setattr(
        movie_import, "_save_movies", lambda username, items, is_complete: saves.append((len(items), is_complete))
    )
    movie_import.import_movies("u", [{"uri": FILM.format(f"film-{i}"), "rating": None} for i in range(407)])
    assert saves[0] == (50, False)
    assert saves[-1] == (407, True)


def test_rss_fallback_skips_lists_and_rewatches(monkeypatch):
    feed = """<rss><channel>
      <item><title>Heat, 1995 - ★★★★</title><link>https://letterboxd.com/u/film/heat/1/</link></item>
      <item><title>Heat, 1995 - ★★★</title><link>https://letterboxd.com/u/film/heat/</link></item>
      <item><title>Best of 2026</title><link>https://letterboxd.com/u/list/best-of-2026/</link></item>
    </channel></rss>"""
    monkeypatch.setattr(movies, "make_request", lambda url: FakeResponse(url, feed.encode()))
    monkeypatch.setattr(movies, "_fetch_movie_page_metadata", lambda url: {})
    found = movies._extract_movies_from_rss("u")
    assert [(m["letterboxd_url"], m["rating"]) for m in found] == [(FILM.format("heat"), "★★★★")]


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(movie_routes.router, prefix="/movies")
    return TestClient(app)


def test_import_route_queues_the_parsed_list(client, monkeypatch):
    calls = {}
    monkeypatch.setattr(movie_jobs, "scrape_queue_url", "queue")
    monkeypatch.setattr(movie_jobs, "_find_active_job_for_username", lambda username: None)
    monkeypatch.setattr(movie_jobs, "store_import", lambda job_id, entries: calls.update(entries=entries) or "imports/k")
    monkeypatch.setattr(movie_jobs, "jobs_table", type("T", (), {"put_item": lambda self, **kw: None})())
    monkeypatch.setattr(
        movie_jobs, "sqs", type("Q", (), {"send_message": lambda self, **kw: calls.update(body=kw["MessageBody"])})()
    )
    response = client.post(
        "/movies/import?username=u",
        content="Letterboxd URI\nhttps://letterboxd.com/film/heat/\n",
        headers={"Content-Type": "text/csv"},
    )
    assert response.status_code == 202, response.text
    assert calls["entries"] == [{"uri": FILM.format("heat"), "rating": None}]
    assert '"import_key": "imports/k"' in calls["body"]


def test_import_route_errors(client, monkeypatch):
    headers = {"Content-Type": "text/csv"}
    good = "Letterboxd URI\nhttps://letterboxd.com/film/heat/\n"
    assert client.post("/movies/import?username=u", content="nope", headers=headers).status_code == 422
    assert client.post("/movies/import?username=../x", content=good, headers=headers).status_code == 422

    monkeypatch.setattr(movie_jobs, "scrape_queue_url", "queue")
    monkeypatch.setattr(movie_jobs, "_find_active_job_for_username", lambda username: {"job_id": "busy"})
    assert client.post("/movies/import?username=u", content=good, headers=headers).status_code == 409


def test_worker_runs_import_jobs(monkeypatch):
    updates = []
    table = type("T", (), {"get_item": lambda self, Key: {"Item": {"job_id": "j", "status": "PENDING"}}})()
    monkeypatch.setattr(movie_jobs, "jobs_table", table)
    monkeypatch.setattr(movie_jobs, "_update_job", lambda job_id, attrs: updates.append(attrs))
    monkeypatch.setattr(movie_jobs, "load_import", lambda key: [key])
    monkeypatch.setattr(
        movie_jobs,
        "import_movies",
        lambda username, entries, progress_callback: {"success": entries == ["k"], "message": "ok", "count": 1},
    )
    movie_jobs.process_sqs_record({"body": '{"job_id": "j", "username": "u", "import_key": "k"}'})
    assert updates[-1]["status"] == "SUCCEEDED"


def test_grid_for_all_fits_every_tile():
    assert poster_worker._grid_for_all(407) == {"columns": 23, "rows": 18}
    for count in range(1, 1500):
        grid = poster_worker._grid_for_all(count)
        blank = grid["columns"] * grid["rows"] - count
        assert 0 <= blank < grid["columns"], (count, grid)
        assert grid["rows"] <= grid["columns"] <= grid["rows"] + max(1, grid["rows"] // 3)


@pytest.mark.parametrize("include_all, size, shown, blank", [(True, (23, 18), 407, 7), (False, (20, 20), 400, 0)])
def test_render_counts(monkeypatch, include_all, size, shown, blank):
    tile = io.BytesIO()
    Image.new("RGB", (poster_worker.TILE_WIDTH, poster_worker.TILE_HEIGHT), (200, 30, 30)).save(tile, "JPEG")
    keys = [{"Key": f"jobs/j/tiles/{i}.jpg"} for i in range(407)]
    saved = {}

    class FakeS3:
        def get_paginator(self, name):
            return type("P", (), {"paginate": lambda self, **kw: [{"Contents": keys}]})()

        def get_object(self, **kw):
            return {"Body": io.BytesIO(tile.getvalue())}

        def put_object(self, **kw):
            saved["size"] = Image.open(io.BytesIO(kw["Body"])).size

    monkeypatch.setattr(poster_worker, "s3", FakeS3())
    monkeypatch.setattr(poster_worker, "poster_temp_bucket_name", "t")
    monkeypatch.setattr(poster_worker, "poster_output_bucket_name", "o")
    monkeypatch.setattr(poster_worker, "poster_job_includes_all", lambda job_id: include_all)
    monkeypatch.setattr(poster_worker, "mark_movie_poster_job_succeeded", lambda **kw: saved.update(kw))

    poster_worker.render_poster_handler({"job_id": "j"}, None)

    assert saved["size"] == (size[0] * poster_worker.TILE_WIDTH, size[1] * poster_worker.TILE_HEIGHT)
    assert (saved["result_count"], saved["blank_tiles"]) == (shown, blank)
