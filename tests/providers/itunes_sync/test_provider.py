"""Tests for the iTunes Sync plugin against a real library database."""

from __future__ import annotations

import datetime
import os
import pathlib
import time
from typing import TYPE_CHECKING, Any
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import pytest

from music_assistant.constants import DB_TABLE_PROVIDER_MAPPINGS, DB_TABLE_TRACKS
from music_assistant.providers.itunes_sync import (
    BACKUP_FOLDER_NAME,
    CONF_ITL_PATH,
    CONF_SYNC_MODE,
    SYNC_MODE_READ_ONLY,
    SYNC_MODE_TWO_WAY,
    ITunesSyncProvider,
)
from music_assistant.providers.itunes_sync.itl import ItlLibrary

from .itl_builder import FakeTrack, build_library_bytes

if TYPE_CHECKING:
    from music_assistant.mass import MusicAssistant


@pytest.fixture(autouse=True)
def los_angeles_time_zone(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run the plugin as if the container's TZ were set to the iTunes computer's zone."""
    monkeypatch.setenv("TZ", "America/Los_Angeles")


LOS_ANGELES = ZoneInfo("America/Los_Angeles")
ITUNES_ROOT = r"\\homenas\Media\backup\Music"
DATE_ADDED_LOCAL = datetime.datetime(2014, 11, 6, 9, 14, 44)  # noqa: DTZ001
DATE_ADDED_UTC = int(datetime.datetime(2014, 11, 6, 17, 14, 44, tzinfo=datetime.UTC).timestamp())


async def _add_library_track(
    mass: MusicAssistant, name: str, relative_path: str, plays: int
) -> int:
    """Insert a library track that comes from a local file and return its id."""
    database = mass.music.database
    item_id = await database.insert(
        DB_TABLE_TRACKS,
        {
            "name": name,
            "sort_name": name.lower(),
            "metadata": "{}",
            "search_name": name.lower(),
            "search_sort_name": name.lower(),
            "play_count": plays,
        },
    )
    await database.insert(
        DB_TABLE_PROVIDER_MAPPINGS,
        {
            "media_type": "track",
            "item_id": item_id,
            "provider_domain": "filesystem_local",
            "provider_instance": "filesystem_local--test",
            "provider_item_id": relative_path,
        },
    )
    return int(item_id)


async def _library_track(mass: MusicAssistant, item_id: int) -> dict[str, Any]:
    """Return the stored statistics of a library track."""
    row = await mass.music.database.get_row(DB_TABLE_TRACKS, {"item_id": item_id})
    assert row is not None
    return dict(row)


def _write_itunes_library(path: pathlib.Path, style_plays: int, quiet: bool) -> None:
    """Write a test iTunes library and optionally age it so it may be written to."""
    path.write_bytes(
        build_library_bytes(
            [
                FakeTrack(
                    location=rf"{ITUNES_ROOT}\Taylor Swift\1989\Style.mp3",
                    title="Style",
                    play_count=style_plays,
                    date_added_local=DATE_ADDED_LOCAL,
                ),
                FakeTrack(location=rf"{ITUNES_ROOT}\Nobody\Nothing\Not Here.mp3"),
            ]
        )
    )
    if quiet:
        old = time.time() - 3600
        os.utime(path, (old, old))


def _provider(mass: MusicAssistant, itl_path: pathlib.Path, mode: str) -> ITunesSyncProvider:
    """Build the plugin with the given library file and sync mode."""
    values = {
        CONF_ITL_PATH: str(itl_path),
        CONF_SYNC_MODE: mode,
    }
    config = Mock()
    config.instance_id = "itunes_sync--test"
    config.values = {}
    config.get_value.side_effect = lambda key, default=None: values.get(key, default)
    return ITunesSyncProvider(mass, Mock(domain="itunes_sync"), config, set())


async def test_read_only_sync_imports_itunes_statistics(
    music_mass: MusicAssistant, tmp_path: pathlib.Path
) -> None:
    """Read only mode copies plays and dates into the library and leaves iTunes alone."""
    itl_path = tmp_path / "iTunes Library.itl"
    _write_itunes_library(itl_path, style_plays=135, quiet=True)
    original = itl_path.read_bytes()
    item_id = await _add_library_track(music_mass, "Style", "Taylor Swift/1989/Style.mp3", 2)
    provider = _provider(music_mass, itl_path, SYNC_MODE_READ_ONLY)
    await provider.handle_async_init()

    summary = await provider.sync()

    assert summary.matched == 1
    assert summary.unmatched_itunes == 1
    track = await _library_track(music_mass, item_id)
    assert track["play_count"] == 137
    assert track["timestamp_added"] == DATE_ADDED_UTC
    assert itl_path.read_bytes() == original
    # a second run finds nothing new
    await provider.sync()
    assert (await _library_track(music_mass, item_id))["play_count"] == 137


async def test_two_way_sync_writes_back_and_counts_each_play_once(
    music_mass: MusicAssistant, tmp_path: pathlib.Path
) -> None:
    """Plays from both sides end up in both, with a backup of every iTunes write."""
    itl_path = tmp_path / "iTunes Library.itl"
    _write_itunes_library(itl_path, style_plays=135, quiet=True)
    item_id = await _add_library_track(music_mass, "Style", "Taylor Swift/1989/Style.mp3", 0)
    provider = _provider(music_mass, itl_path, SYNC_MODE_TWO_WAY)
    await provider.handle_async_init()

    await provider.sync()
    assert (await _library_track(music_mass, item_id))["play_count"] == 135

    # one play in Music Assistant, two in iTunes
    await music_mass.music.database.execute_write(
        f"UPDATE {DB_TABLE_TRACKS} SET play_count = 136 WHERE item_id = {item_id}"
    )
    _write_itunes_library(itl_path, style_plays=137, quiet=True)
    summary = await provider.sync()

    assert summary.itunes_written
    assert (await _library_track(music_mass, item_id))["play_count"] == 138
    style = next(
        track for track in ItlLibrary.load(itl_path, LOS_ANGELES).tracks() if track.title == "Style"
    )
    assert style.play_count == 138
    assert style.date_added == DATE_ADDED_UTC
    assert len(list((tmp_path / BACKUP_FOLDER_NAME).glob("*.itl"))) == 1


async def test_two_way_sync_does_not_write_a_library_that_just_changed(
    music_mass: MusicAssistant, tmp_path: pathlib.Path
) -> None:
    """A library file that changed moments ago may be in use by iTunes and is left alone."""
    itl_path = tmp_path / "iTunes Library.itl"
    _write_itunes_library(itl_path, style_plays=10, quiet=False)
    original = itl_path.read_bytes()
    item_id = await _add_library_track(music_mass, "Style", "Taylor Swift/1989/Style.mp3", 3)
    provider = _provider(music_mass, itl_path, SYNC_MODE_TWO_WAY)
    await provider.handle_async_init()

    summary = await provider.sync()

    assert not summary.itunes_written
    assert summary.itunes_write_skipped_reason
    assert itl_path.read_bytes() == original
    assert (await _library_track(music_mass, item_id))["play_count"] == 13
    # once the file is quiet, the next sync writes the total without adding anything twice
    old = time.time() - 3600
    os.utime(itl_path, (old, old))
    await provider.sync()
    style = next(
        track for track in ItlLibrary.load(itl_path, LOS_ANGELES).tracks() if track.title == "Style"
    )
    assert style.play_count == 13
    assert (await _library_track(music_mass, item_id))["play_count"] == 13
