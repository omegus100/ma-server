"""Tests for reading and writing iTunes library files."""

from __future__ import annotations

import datetime
import pathlib
from zoneinfo import ZoneInfo

import pytest

from music_assistant.providers.itunes_sync.itl import ItlFormatError, ItlLibrary

from .itl_builder import FakeTrack, build_library_bytes

LOS_ANGELES = ZoneInfo("America/Los_Angeles")
STYLE = r"\\homenas\Media\Music\Taylor Swift\1989\Style.mp3"


def _style(**kwargs: object) -> FakeTrack:
    """Return a test track for Style by Taylor Swift."""
    return FakeTrack(location=STYLE, title="Style", artist="Taylor Swift", album="1989", **kwargs)  # type: ignore[arg-type]


def test_reads_tracks_and_statistics() -> None:
    """Tracks come back with their strings, play count and dates in UTC."""
    data = build_library_bytes(
        [
            _style(
                play_count=135,
                date_added_local=datetime.datetime(2014, 11, 6, 9, 14, 44),  # noqa: DTZ001
                last_played_local=datetime.datetime(2025, 5, 1, 15, 22, 11),  # noqa: DTZ001
            )
        ]
    )
    library = ItlLibrary.from_bytes(data, LOS_ANGELES)
    (track,) = library.tracks()
    assert library.version == "12.13.12.3"
    assert (track.title, track.artist, track.album, track.location) == (
        "Style",
        "Taylor Swift",
        "1989",
        STYLE,
    )
    assert track.play_count == 135
    assert track.date_added == int(
        datetime.datetime(2014, 11, 6, 17, 14, 44, tzinfo=datetime.UTC).timestamp()
    )
    assert track.last_played == int(
        datetime.datetime(2025, 5, 1, 22, 22, 11, tzinfo=datetime.UTC).timestamp()
    )


def test_unset_dates_are_none() -> None:
    """A track that was never played has no last played time."""
    library = ItlLibrary.from_bytes(build_library_bytes([_style()]), LOS_ANGELES)
    (track,) = library.tracks()
    assert track.last_played is None
    assert track.date_added is None


def test_write_round_trip(tmp_path: pathlib.Path) -> None:
    """Changed statistics survive saving and reading the file again, and nothing else moves."""
    path = tmp_path / "iTunes Library.itl"
    path.write_bytes(
        build_library_bytes([_style(play_count=3), FakeTrack(location=r"C:\Music\Other.mp3")])
    )
    library = ItlLibrary.load(path, LOS_ANGELES)
    body_before = library.body
    style = next(track for track in library.tracks() if track.title == "Style")
    added = int(datetime.datetime(2014, 11, 6, 17, 14, 44, tzinfo=datetime.UTC).timestamp())
    played = int(datetime.datetime(2026, 12, 20, 4, 0, 0, tzinfo=datetime.UTC).timestamp())
    library.set_track_statistics(style, 138, played, added)
    library.save(path)

    reread = ItlLibrary.load(path, LOS_ANGELES)
    assert len(reread.body) == len(body_before)
    tracks = {track.title: track for track in reread.tracks()}
    assert tracks["Style"].play_count == 138
    assert tracks["Style"].date_added == added
    assert tracks["Style"].last_played == played
    assert tracks["Title"].play_count == 0
    assert not list(tmp_path.glob(".*.tmp"))


def test_duplicate_records_of_one_file_are_merged_and_all_updated() -> None:
    """ITunes can keep more than one record for a file; every one of them gets the update."""
    library = ItlLibrary.from_bytes(
        build_library_bytes([_style(play_count=5, copies=2)]), LOS_ANGELES
    )
    (track,) = library.tracks()
    assert len(track.record_offsets) == 2
    library.set_track_statistics(track, 9, None, None)
    reread = ItlLibrary.from_bytes(library.to_bytes(), LOS_ANGELES)
    (track,) = reread.tracks()
    assert track.play_count == 9


def test_rejects_other_files() -> None:
    """A file that is not an iTunes library is refused."""
    with pytest.raises(ItlFormatError):
        ItlLibrary.from_bytes(b"not an itunes library at all", LOS_ANGELES)


def test_rejects_unknown_versions() -> None:
    """A library written by an iTunes version this module was not made for is refused."""
    with pytest.raises(ItlFormatError):
        ItlLibrary.from_bytes(build_library_bytes([_style()], version="13.0.0"), LOS_ANGELES)
