"""Tests for the lifetime play count commands of the iTunes Sync plugin."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from music_assistant_models.enums import MediaType
from music_assistant_models.errors import InvalidDataError

from music_assistant.constants import (
    DB_TABLE_ALBUM_TRACKS,
    DB_TABLE_ALBUMS,
    DB_TABLE_ARTISTS,
    DB_TABLE_TRACK_ARTISTS,
    DB_TABLE_TRACKS,
)
from music_assistant.providers.itunes_sync.lifetime import get_top_items, get_track_play_counts

if TYPE_CHECKING:
    from music_assistant.mass import MusicAssistant


def _names(name: str) -> dict[str, str]:
    """Return the name columns every library table needs."""
    return {
        "name": name,
        "sort_name": name.lower(),
        "search_name": name.lower(),
        "search_sort_name": name.lower(),
        "metadata": '{"images": [{"type": "thumb", "path": "x.jpg", "provider": "test"}]}',
    }


async def _build_library(mass: MusicAssistant) -> dict[str, int]:
    """Create two albums and an artist with tracks that have lifetime plays."""
    database = mass.music.database
    artist = await database.insert(
        DB_TABLE_ARTISTS, {**_names("Taylor Swift"), "artist_type": "artist"}
    )
    ids: dict[str, int] = {"artist": int(artist)}
    for album_name, tracks in (("1989", {"Style": 135, "Clean": 4}), ("Lover", {"Lover": 0})):
        album = await database.insert(
            DB_TABLE_ALBUMS, {**_names(album_name), "album_type": "album"}
        )
        ids[album_name] = int(album)
        for number, (track_name, plays) in enumerate(tracks.items(), start=1):
            track = await database.insert(
                DB_TABLE_TRACKS, {**_names(track_name), "play_count": plays}
            )
            ids[track_name] = int(track)
            await database.insert(
                DB_TABLE_ALBUM_TRACKS,
                {"track_id": track, "album_id": album, "disc_number": 1, "track_number": number},
            )
            await database.insert(DB_TABLE_TRACK_ARTISTS, {"track_id": track, "artist_id": artist})
    return ids


async def test_play_counts_of_tracks(music_mass: MusicAssistant) -> None:
    """Play counts come back by library id; unknown and invalid ids are skipped."""
    ids = await _build_library(music_mass)
    counts = await get_track_play_counts(
        music_mass.music.database, [str(ids["Style"]), str(ids["Lover"]), "999999", "spotify--x"]
    )
    assert counts == {str(ids["Style"]): 135, str(ids["Lover"]): 0}


async def test_top_tracks_albums_and_artists(music_mass: MusicAssistant) -> None:
    """Tracks rank by their own count; albums and artists add up their tracks."""
    ids = await _build_library(music_mass)
    database = music_mass.music.database

    tracks = await get_top_items(database, MediaType.TRACK)
    assert [(entry.item.name, entry.play_count) for entry in tracks] == [
        ("Style", 135),
        ("Clean", 4),
    ]
    assert tracks[0].item.provider == "library"
    assert tracks[0].item.image is not None

    albums = await get_top_items(database, MediaType.ALBUM)
    assert [(entry.item.item_id, entry.play_count) for entry in albums] == [(str(ids["1989"]), 139)]

    artists = await get_top_items(database, MediaType.ARTIST, limit=1)
    assert [(entry.item.name, entry.play_count) for entry in artists] == [("Taylor Swift", 139)]


async def test_top_items_rejects_other_media_types(music_mass: MusicAssistant) -> None:
    """Only tracks, albums and artists have lifetime rankings."""
    with pytest.raises(InvalidDataError):
        await get_top_items(music_mass.music.database, MediaType.PLAYLIST)
