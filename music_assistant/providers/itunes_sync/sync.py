"""Two-way play count reconciliation between an iTunes library and the Music Assistant library."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, dataclass
from typing import Any

STATE_VERSION = 1


@dataclass
class TrackSyncState:
    """What both sides held for one track after the last sync."""

    total: int
    itunes_seen: int
    library_seen: int
    # the iTunes count before our last write, to recognise a write that iTunes overwrote
    itunes_before_write: int | None = None

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> TrackSyncState | None:
        """Return a state from its stored form, or None when it is unreadable."""
        try:
            return cls(
                total=int(data["total"]),
                itunes_seen=int(data["itunes_seen"]),
                library_seen=int(data["library_seen"]),
                itunes_before_write=(
                    int(data["itunes_before_write"])
                    if data.get("itunes_before_write") is not None
                    else None
                ),
            )
        except KeyError, TypeError, ValueError:
            return None

    def to_dict(self) -> dict[str, Any]:
        """Return the stored form of this state."""
        return asdict(self)


@dataclass
class TrackSyncResult:
    """The outcome of reconciling one track."""

    total: int
    write_itunes: bool
    write_library: bool
    state: TrackSyncState


def reconcile_play_count(
    previous: TrackSyncState | None,
    itunes_count: int,
    library_count: int,
    can_write_itunes: bool,
) -> TrackSyncResult:
    """
    Combine the play count of a track in iTunes and in the library into one total.

    The first time a track is seen, the plays on both sides are separate plays and are added,
    unless both sides hold the same count, which means they were synced before.
    After that only the plays made since the last sync are added, so no play is counted twice.

    :param previous: The state stored after the last sync, or None for a new track.
    :param itunes_count: The play count iTunes holds now.
    :param library_count: The play count the library holds now.
    :param can_write_itunes: Whether the total may be written to the iTunes library.
    """
    if previous is None:
        # equal counts on a new track mean both sides were already synced (lost state)
        total = itunes_count if itunes_count == library_count else itunes_count + library_count
    else:
        if previous.itunes_before_write is not None and itunes_count < previous.itunes_seen:
            # iTunes saved its own copy over our write: only its count since then is new
            itunes_new = max(0, itunes_count - previous.itunes_before_write)
        else:
            itunes_new = max(0, itunes_count - previous.itunes_seen)
        # a library count below what we last saw means the library was reset: it is restored
        library_new = max(0, library_count - previous.library_seen)
        total = previous.total + itunes_new + library_new
    write_itunes = can_write_itunes and itunes_count != total
    write_library = library_count != total
    state = TrackSyncState(
        total=total,
        itunes_seen=total if write_itunes else itunes_count,
        library_seen=total,
        itunes_before_write=itunes_count if write_itunes else None,
    )
    return TrackSyncResult(
        total=total, write_itunes=write_itunes, write_library=write_library, state=state
    )


def merge_last_played(*timestamps: int | None) -> int | None:
    """Return the most recent of the given play times, ignoring unset values."""
    known = [timestamp for timestamp in timestamps if timestamp]
    return max(known) if known else None


def merge_date_added(*timestamps: int | None) -> int | None:
    """Return the earliest of the given dates added, ignoring unset values."""
    known = [timestamp for timestamp in timestamps if timestamp]
    return min(known) if known else None


def match_tracks_by_path(
    itunes_paths: Mapping[str, tuple[str, ...]],
    library_paths: Mapping[str, tuple[str, ...]],
    min_parts: int = 2,
) -> dict[str, str]:
    """
    Pair iTunes tracks with library tracks by the end of their file paths.

    The longest matching tail of path parts wins, so the music folder may live under a
    different root on each side. A tail that more than one track shares is not used.

    :param itunes_paths: The lowercased path parts of each iTunes track, by iTunes key.
    :param library_paths: The lowercased path parts of each library track, by library key.
    :param min_parts: The fewest trailing path parts (file name included) that must match.
    """
    max_parts = max((len(parts) for parts in library_paths.values()), default=0)
    library_by_tail: dict[tuple[str, ...], str | None] = {}
    for library_key, parts in library_paths.items():
        for length in range(min_parts, len(parts) + 1):
            tail = parts[-length:]
            # a tail shared by two library tracks is ambiguous
            library_by_tail[tail] = None if tail in library_by_tail else library_key
    matches: dict[str, str] = {}
    used: set[str] = set()
    for itunes_key, parts in itunes_paths.items():
        for length in range(min(len(parts), max_parts), min_parts - 1, -1):
            matched_key = library_by_tail.get(parts[-length:])
            if matched_key is not None:
                if matched_key not in used:
                    matches[itunes_key] = matched_key
                    used.add(matched_key)
                break
    return matches
