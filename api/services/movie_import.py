import csv
import io
import json
import logging
import os
import re
import time
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import urlsplit

import boto3

from services.movies import (
    BATCH_SIZE,
    CHECKPOINT_EVERY_BATCHES,
    SEARCHING_DELAY,
    _executor,
    _get_cached_item,
    _parse_film_page,
    _save_movies,
    canonical_film_url,
    make_request,
)


logger = logging.getLogger(__name__)

imports_bucket_name = os.environ.get("MOVIES_CACHE_BUCKET_NAME")
s3 = boto3.client("s3")

MAX_IMPORT_MOVIES = 5000
URI_COLUMN = "Letterboxd URI"
SHORT_LINK_PATTERN = re.compile(r"^/[A-Za-z0-9]+/?$")


def _normalize_import_uri(raw_uri: str) -> Optional[str]:
    """
    Accept only Letterboxd film pages and boxd.it short links, so an import can
    never make the worker fetch an arbitrary URL.
    """
    parts = urlsplit((raw_uri or "").strip())
    if parts.scheme not in ("http", "https"):
        return None
    if parts.netloc.lower() == "boxd.it" and SHORT_LINK_PATTERN.match(parts.path):
        return f"https://boxd.it/{parts.path.strip('/')}"
    return canonical_film_url(raw_uri.strip())


def _rating_to_stars(raw_rating: Optional[str]) -> Optional[str]:
    """
    Convert an export rating ("3.5") to the star format used by the scraper ("★★★½").
    """
    try:
        rating = float((raw_rating or "").strip())
    except ValueError:
        return None
    if not 0.5 <= rating <= 5:
        return None
    return "★" * int(rating) + ("½" if rating % 1 else "")


def parse_letterboxd_csv(csv_text: str) -> List[Dict[str, Any]]:
    """
    Parse watched.csv or ratings.csv from a Letterboxd data export.
    Only the "Letterboxd URI" column is required. Returns unique entries, newest
    first when the file has dates and in file order when it doesn't.
    Raises ValueError with a readable message when the file can't be used.
    """
    reader = csv.DictReader(io.StringIO(csv_text.lstrip("\ufeff").strip()))
    if URI_COLUMN not in (reader.fieldnames or []):
        raise ValueError(f'CSV must have a "{URI_COLUMN}" column (use watched.csv from a Letterboxd export)')

    entries: List[Dict[str, Any]] = []
    for row in reader:
        uri = _normalize_import_uri(row.get(URI_COLUMN) or "")
        if not uri:
            logger.warning("Skipping CSV line %s: not a Letterboxd film link", reader.line_num)
            continue
        entries.append(
            {
                "uri": uri,
                "date": (row.get("Date") or "").strip(),
                "rating": _rating_to_stars(row.get("Rating")),
            }
        )

    if any(entry["date"] for entry in entries):
        # Exports are oldest first; reversing keeps same-day films newest first too.
        entries.reverse()
        entries.sort(key=lambda entry: entry["date"], reverse=True)

    unique: Dict[str, Dict[str, Any]] = {}
    for entry in entries:
        unique.setdefault(entry["uri"], {"uri": entry["uri"], "rating": entry["rating"]})

    if not unique:
        raise ValueError("CSV has no Letterboxd film links")
    if len(unique) > MAX_IMPORT_MOVIES:
        raise ValueError(f"CSV has {len(unique)} films; the limit is {MAX_IMPORT_MOVIES}")
    return list(unique.values())


def store_import(job_id: str, entries: List[Dict[str, Any]]) -> str:
    """
    Save the parsed list to S3 (it can exceed the SQS message limit) and return its key.
    """
    if not imports_bucket_name:
        raise RuntimeError("MOVIES_CACHE_BUCKET_NAME is not configured")
    key = f"imports/{job_id}.json"
    s3.put_object(
        Bucket=imports_bucket_name,
        Key=key,
        Body=json.dumps(entries).encode("utf-8"),
        ContentType="application/json",
    )
    return key


def load_import(key: str) -> List[Dict[str, Any]]:
    if not imports_bucket_name:
        raise RuntimeError("MOVIES_CACHE_BUCKET_NAME is not configured")
    return json.loads(s3.get_object(Bucket=imports_bucket_name, Key=key)["Body"].read())


def _fetch_import_entry(entry: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    uri = entry["uri"]
    try:
        response = make_request(uri)
        if response is None or response.status_code != 200:
            logger.error("Import could not load %s (status: %s)", uri, getattr(response, "status_code", None))
            return None

        # Short links redirect to the film page, so the final URL is the film's real one.
        film_url = canonical_film_url(str(response.url))
        if not film_url:
            logger.error("Import link %s does not lead to a film page", uri)
            return None

        film = _parse_film_page(response.content)
        return {
            "title": film["title"],
            "letterboxd_url": film_url,
            "poster_url": film["poster_url"],
            "rating": entry.get("rating"),
            "director": film["director"],
            "review": None,
            "release_year": film["release_year"],
            "review_date": None,
            "review_url": None,
            "import_uri": uri,
        }
    except Exception as exc:
        logger.error("Import failed for %s: %s", uri, exc)
        return None


def _merge_import(
    entries: List[Dict[str, Any]],
    movies_by_uri: Dict[str, Dict[str, Any]],
    cached_movies: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """
    Imported films in list order, then any other cached films. Cached ratings and
    reviews are kept where the import has none.
    """
    cached_by_url: Dict[str, Dict[str, Any]] = {}
    for movie in cached_movies:
        film_url = canonical_film_url(movie.get("letterboxd_url") or "")
        if film_url:
            cached_by_url.setdefault(film_url, {**movie, "letterboxd_url": film_url})

    merged: Dict[str, Dict[str, Any]] = {}
    for entry in entries:
        movie = movies_by_uri.get(entry["uri"])
        if not movie or movie["letterboxd_url"] in merged:
            continue
        combined = dict(cached_by_url.pop(movie["letterboxd_url"], {}))
        combined.update({key: value for key, value in movie.items() if value is not None})
        merged[movie["letterboxd_url"]] = combined

    return list(merged.values()) + list(cached_by_url.values())


def import_movies(
    username: str,
    entries: List[Dict[str, Any]],
    progress_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
) -> Dict[str, Any]:
    """
    Fill a user's movie cache from an uploaded list instead of their film listing.
    Films that are already cached with a poster are not fetched again, so a
    repeated or interrupted import only fetches what is still missing.
    """
    cached_movies = (_get_cached_item(username) or {}).get("movies", [])
    movies_by_uri: Dict[str, Dict[str, Any]] = {}
    for movie in cached_movies:
        film_url = canonical_film_url(movie.get("letterboxd_url") or "")
        if not film_url or not movie.get("poster_url"):
            continue
        known = {**movie, "letterboxd_url": film_url}
        movies_by_uri[film_url] = known
        if movie.get("import_uri"):
            movies_by_uri[movie["import_uri"]] = known

    # The file may carry newer ratings than the cache.
    for entry in entries:
        if entry.get("rating") and entry["uri"] in movies_by_uri:
            movies_by_uri[entry["uri"]] = {**movies_by_uri[entry["uri"]], "rating": entry["rating"]}

    pending = [entry for entry in entries if entry["uri"] not in movies_by_uri]
    total = len(entries)
    processed = total - len(pending)
    failed = 0

    def report(phase: str, message: str) -> None:
        if progress_callback:
            progress_callback(
                {"phase": phase, "message": message, "processed_movies": processed, "total_movies": total}
            )

    report("importing_movies", "Importing films")

    batches = [pending[i:i + BATCH_SIZE] for i in range(0, len(pending), BATCH_SIZE)]
    for batch_number, batch in enumerate(batches, start=1):
        for entry, movie in zip(batch, _executor.map(_fetch_import_entry, batch)):
            processed += 1
            if movie:
                movies_by_uri[entry["uri"]] = movie
            else:
                failed += 1
        report("importing_movies", "Importing films")

        if batch_number < len(batches):
            if batch_number % CHECKPOINT_EVERY_BATCHES == 0:
                _save_movies(username, _merge_import(entries, movies_by_uri, cached_movies), is_complete=False)
            time.sleep(SEARCHING_DELAY)

    movies = _merge_import(entries, movies_by_uri, cached_movies)
    if failed == total:
        return {"success": False, "message": "None of the films in the list could be loaded", "count": 0}

    _save_movies(username, movies, is_complete=failed == 0)
    message = f"Imported {total - failed} of {total} films for {username}"
    report("completed", message)
    return {"success": True, "message": message, "count": len(movies)}
