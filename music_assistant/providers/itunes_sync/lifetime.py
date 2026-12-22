"""Lifetime play counts: the full play count kept in the library, including plays from iTunes."""

from __future__ import annotations

from typing import TYPE_CHECKING

from music_assistant_models.enums import MediaType
from music_assistant_models.errors import InvalidDataError
from music_assistant_models.media_items import ItemMapping, MediaItemImage
from music_assistant_models.statistics import TopItemResult

from music_assistant.constants import (
    DB_TABLE_ALBUM_TRACKS,
    DB_TABLE_ALBUMS,
    DB_TABLE_ARTISTS,
    DB_TABLE_TRACK_ARTISTS,
    DB_TABLE_TRACKS,
)
from music_assistant.helpers.json import json_loads

if TYPE_CHECKING:
    from music_assistant.helpers.database import DatabaseConnection

MAX_PLAY_COUNT_IDS = 1000
MAX_TOP_ITEMS = 500


async def get_track_play_counts(
    database: DatabaseConnection, item_ids: list[str]
) -> dict[str, int]:
    """
    Return the lifetime play count of each given library track.

    :param database: The library database.
    :param item_ids: Library ids of the tracks to look up.
    """
    ids = [int(item_id) for item_id in item_ids[:MAX_PLAY_COUNT_IDS] if str(item_id).isdigit()]
    if not ids:
        return {}
    rows = await database.get_rows_from_query(
        f"SELECT item_id, play_count FROM {DB_TABLE_TRACKS} WHERE item_id IN :ids",
        {"ids": ids},
        limit=0,
    )
    return {str(row["item_id"]): int(row["play_count"] or 0) for row in rows}


async def get_top_items(
    database: DatabaseConnection, media_type: MediaType, limit: int = 50
) -> list[TopItemResult]:
    """
    Return the most played library items of all time, by their lifetime play counts.

    Albums and artists add up the play counts of their tracks.

    :param database: The library database.
    :param media_type: Track, album or artist.
    :param limit: Maximum number of items to return.
    """
    limit = max(1, min(int(limit), MAX_TOP_ITEMS))
    if media_type == MediaType.TRACK:
        query = f"""
            SELECT tracks.item_id, tracks.name, tracks.play_count,
                COALESCE(
                    json_extract(tracks.metadata, '$.images[0]'),
                    (SELECT json_extract(albums.metadata, '$.images[0]')
                     FROM {DB_TABLE_ALBUM_TRACKS} AS album_tracks
                     JOIN {DB_TABLE_ALBUMS} AS albums ON albums.item_id = album_tracks.album_id
                     WHERE album_tracks.track_id = tracks.item_id LIMIT 1)
                ) AS image
            FROM {DB_TABLE_TRACKS} AS tracks
            WHERE tracks.play_count > 0
            ORDER BY tracks.play_count DESC, tracks.item_id
        """
    elif media_type == MediaType.ALBUM:
        query = f"""
            SELECT albums.item_id, albums.name, SUM(tracks.play_count) AS play_count,
                json_extract(albums.metadata, '$.images[0]') AS image
            FROM {DB_TABLE_ALBUM_TRACKS} AS album_tracks
            JOIN {DB_TABLE_TRACKS} AS tracks ON tracks.item_id = album_tracks.track_id
            JOIN {DB_TABLE_ALBUMS} AS albums ON albums.item_id = album_tracks.album_id
            WHERE tracks.play_count > 0
            GROUP BY albums.item_id
            ORDER BY play_count DESC, albums.item_id
        """
    elif media_type == MediaType.ARTIST:
        query = f"""
            SELECT artists.item_id, artists.name, SUM(tracks.play_count) AS play_count,
                json_extract(artists.metadata, '$.images[0]') AS image
            FROM {DB_TABLE_TRACK_ARTISTS} AS track_artists
            JOIN {DB_TABLE_TRACKS} AS tracks ON tracks.item_id = track_artists.track_id
            JOIN {DB_TABLE_ARTISTS} AS artists ON artists.item_id = track_artists.artist_id
            WHERE tracks.play_count > 0
            GROUP BY artists.item_id
            ORDER BY play_count DESC, artists.item_id
        """
    else:
        raise InvalidDataError(f"Lifetime top items are not available for {media_type.value}")
    rows = await database.get_rows_from_query(query, limit=limit)
    results: list[TopItemResult] = []
    for row in rows:
        image = None
        if row["image"] and (image_dict := json_loads(row["image"])):
            image = MediaItemImage.from_dict(image_dict)
        results.append(
            TopItemResult(
                item=ItemMapping(
                    item_id=str(row["item_id"]),
                    provider="library",
                    media_type=media_type,
                    name=row["name"],
                    image=image,
                    available=True,
                ),
                play_count=int(row["play_count"] or 0),
            )
        )
    return results
