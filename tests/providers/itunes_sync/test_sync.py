"""Tests for combining play counts and matching tracks between iTunes and the library."""

from __future__ import annotations

from music_assistant.providers.itunes_sync.sync import (
    TrackSyncState,
    match_tracks_by_path,
    merge_date_added,
    merge_last_played,
    reconcile_play_count,
)


def test_first_sync_adds_both_sides() -> None:
    """Plays on both sides of a new track are separate plays."""
    result = reconcile_play_count(None, itunes_count=135, library_count=2, can_write_itunes=True)
    assert result.total == 137
    assert result.write_itunes
    assert result.write_library


def test_first_sync_with_equal_counts_does_not_double() -> None:
    """Equal counts on a new track mean the sides were synced before."""
    result = reconcile_play_count(None, itunes_count=40, library_count=40, can_write_itunes=True)
    assert result.total == 40
    assert not result.write_itunes
    assert not result.write_library


def test_new_plays_on_both_sides_are_added_once() -> None:
    """Two plays in iTunes and one in the library since the last sync: 135 becomes 138."""
    previous = TrackSyncState(total=135, itunes_seen=135, library_seen=135)
    result = reconcile_play_count(previous, 137, 136, can_write_itunes=True)
    assert result.total == 138
    assert result.state.itunes_seen == 138
    assert result.state.itunes_before_write == 137
    # syncing again without new plays changes nothing
    again = reconcile_play_count(result.state, 138, 138, can_write_itunes=True)
    assert again.total == 138
    assert not again.write_itunes
    assert not again.write_library


def test_itunes_play_after_our_write_is_added() -> None:
    """ITunes kept our write and played the track once more."""
    after_write = TrackSyncState(
        total=138, itunes_seen=138, library_seen=138, itunes_before_write=137
    )
    result = reconcile_play_count(after_write, 139, 138, can_write_itunes=True)
    assert result.total == 139
    assert not result.write_itunes


def test_write_overwritten_by_itunes_is_detected() -> None:
    """ITunes saved its own copy over our write: only its own new plays are added."""
    after_write = TrackSyncState(
        total=138, itunes_seen=138, library_seen=138, itunes_before_write=130
    )
    lost_write = reconcile_play_count(after_write, 130, 138, can_write_itunes=True)
    assert lost_write.total == 138
    assert lost_write.write_itunes
    with_new_plays = reconcile_play_count(after_write, 133, 138, can_write_itunes=True)
    assert with_new_plays.total == 141


def test_library_reset_is_restored() -> None:
    """A library that lost its counts gets them back instead of dropping the plays."""
    previous = TrackSyncState(total=50, itunes_seen=50, library_seen=50)
    result = reconcile_play_count(previous, 50, 0, can_write_itunes=False)
    assert result.total == 50
    assert result.write_library
    assert not result.write_itunes


def test_read_only_never_writes_itunes() -> None:
    """In read only mode iTunes is never written and its count is followed as it is."""
    previous = TrackSyncState(total=10, itunes_seen=10, library_seen=10)
    result = reconcile_play_count(previous, 10, 12, can_write_itunes=False)
    assert result.total == 12
    assert not result.write_itunes
    assert result.state.itunes_seen == 10
    assert result.state.itunes_before_write is None
    later = reconcile_play_count(result.state, 11, 12, can_write_itunes=False)
    assert later.total == 13


def test_merge_dates() -> None:
    """Last played takes the latest time, date added the earliest, ignoring unset values."""
    assert merge_last_played(None, 5, 9) == 9
    assert merge_last_played(None, None) is None
    assert merge_date_added(0, 7, 3) == 3
    assert merge_date_added(None) is None


def test_match_by_path_with_different_roots() -> None:
    """The music folder may sit under a different root in iTunes than in the library."""
    itunes = {
        "style": ("\\\\homenas\\media\\", "backup", "music", "taylor swift", "1989", "style.mp3"),
        "missing": ("c:\\", "music", "someone", "something", "song.mp3"),
    }
    library = {
        "Taylor Swift/1989/Style.mp3": ("taylor swift", "1989", "style.mp3"),
        "Other/Album/Song.mp3": ("other", "album", "song.mp3"),
    }
    assert match_tracks_by_path(itunes, library) == {"style": "Taylor Swift/1989/Style.mp3"}


def test_match_by_path_skips_ambiguous_tails() -> None:
    """A file name that two library tracks share is matched on a longer tail, or not at all."""
    itunes = {
        "a": ("x:\\", "artist a", "album", "intro.mp3"),
        "short": ("x:\\", "intro.mp3"),
    }
    library = {
        "A": ("artist a", "album", "intro.mp3"),
        "B": ("artist b", "album", "intro.mp3"),
    }
    assert match_tracks_by_path(itunes, library, min_parts=1) == {"a": "A"}
