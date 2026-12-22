"""Build small iTunes library files for the iTunes Sync tests."""

from __future__ import annotations

import datetime
from dataclasses import dataclass
from zoneinfo import ZoneInfo

from music_assistant.providers.itunes_sync.itl import (
    ITL_MAGIC,
    MAC_EPOCH,
    OFFSET_DATE_ADDED,
    OFFSET_LAST_PLAYED,
    OFFSET_PERSISTENT_ID,
    OFFSET_PLAY_COUNT,
    STRING_ALBUM,
    STRING_ARTIST,
    STRING_LOCATION,
    STRING_TITLE,
    ItlLibrary,
)

TRACK_HEADER_LENGTH = 300
HEADER_LENGTH = 144


@dataclass
class FakeTrack:
    """A track to put in a test library."""

    location: str
    title: str = "Title"
    artist: str = "Artist"
    album: str = "Album"
    play_count: int = 0
    last_played_local: datetime.datetime | None = None
    date_added_local: datetime.datetime | None = None
    copies: int = 1


def build_library_bytes(tracks: list[FakeTrack], version: str = "12.13.12.3") -> bytes:
    """
    Return the raw contents of an iTunes library file holding the given tracks.

    :param tracks: The tracks to put in the library.
    :param version: The iTunes version to write in the header.
    """
    body = bytearray(b"hdsm" + bytes(60))
    persistent_id = 1
    for track in tracks:
        for _copy in range(track.copies):
            body += _track_record(track, persistent_id)
            persistent_id += 1
    header = bytearray(HEADER_LENGTH)
    header[0:4] = ITL_MAGIC
    header[4:8] = HEADER_LENGTH.to_bytes(4, "big")
    header[16] = len(version)
    header[17 : 17 + len(version)] = version.encode("ascii")
    library = ItlLibrary(bytes(header), body, ZoneInfo("UTC"))
    return library.to_bytes()


def _track_record(track: FakeTrack, persistent_id: int) -> bytes:
    """Return a track record with its string records."""
    strings = b"".join(
        _string_record(string_type, value)
        for string_type, value in (
            (STRING_TITLE, track.title),
            (STRING_ARTIST, track.artist),
            (STRING_ALBUM, track.album),
            (STRING_LOCATION, track.location),
        )
    )
    header = bytearray(TRACK_HEADER_LENGTH)
    header[0:4] = b"mith"
    header[4:8] = TRACK_HEADER_LENGTH.to_bytes(4, "little")
    header[8:12] = (TRACK_HEADER_LENGTH + len(strings)).to_bytes(4, "little")
    header[OFFSET_PERSISTENT_ID : OFFSET_PERSISTENT_ID + 8] = persistent_id.to_bytes(8, "little")
    header[OFFSET_PLAY_COUNT : OFFSET_PLAY_COUNT + 4] = track.play_count.to_bytes(4, "little")
    for offset, moment in (
        (OFFSET_LAST_PLAYED, track.last_played_local),
        (OFFSET_DATE_ADDED, track.date_added_local),
    ):
        if moment is not None:
            seconds = int((moment - MAC_EPOCH).total_seconds())
            header[offset : offset + 4] = seconds.to_bytes(4, "little")
    return bytes(header) + strings


def _string_record(string_type: int, value: str) -> bytes:
    """Return a UTF-16 string record."""
    data = value.encode("utf-16-le")
    record = bytearray(40)
    record[0:4] = b"mhoh"
    record[4:8] = (24).to_bytes(4, "little")
    record[8:12] = (40 + len(data)).to_bytes(4, "little")
    record[12:16] = string_type.to_bytes(4, "little")
    record[24:28] = (1).to_bytes(4, "little")
    record[28:32] = len(data).to_bytes(4, "little")
    return bytes(record) + data
