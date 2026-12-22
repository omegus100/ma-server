"""Keep play counts, last played and date added in sync between iTunes and the library."""

from __future__ import annotations

import asyncio
import json
import os
import time
import unicodedata
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import TYPE_CHECKING, Any

from music_assistant_models.auth import Scope
from music_assistant_models.background_task import TaskSchedule
from music_assistant_models.config_entries import (
    ConfigActionResult,
    ConfigEntry,
    ConfigValueOption,
)
from music_assistant_models.enums import ConfigEntryType, MediaType
from music_assistant_models.errors import ActionUnavailable

from music_assistant.constants import DB_TABLE_PROVIDER_MAPPINGS, DB_TABLE_TRACKS
from music_assistant.helpers.datetime import get_timezone, host_timezone_name
from music_assistant.models.plugin import PluginProvider

from .itl import ItlFormatError, ItlLibrary
from .lifetime import get_top_items, get_track_play_counts
from .sync import (
    STATE_VERSION,
    TrackSyncState,
    match_tracks_by_path,
    merge_date_added,
    merge_last_played,
    reconcile_play_count,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from music_assistant_models.config_entries import ProviderConfig
    from music_assistant_models.enums import ProviderFeature
    from music_assistant_models.provider import ProviderManifest
    from music_assistant_models.statistics import TopItemResult

    from music_assistant.mass import MusicAssistant
    from music_assistant.models import ProviderInstanceType

CONF_ITL_PATH = "itl_path"
CONF_SYNC_MODE = "sync_mode"
CONF_ACTION_SYNC_NOW = "sync_now"
SYNC_MODE_READ_ONLY = "read_only"
SYNC_MODE_TWO_WAY = "two_way"
DEFAULT_ITL_PATH = "/itunes/iTunes Library.itl"
FIRST_SYNC_DELAY = 120
# the library file must be unchanged this long before we write to it (iTunes may be saving)
WRITE_QUIET_SECONDS = 120
BACKUP_FOLDER_NAME = "iTunes Sync Backups"
BACKUPS_TO_KEEP = 10
LIBRARY_PROVIDER_DOMAIN = "filesystem_local"
SUPPORTED_FEATURES: set[ProviderFeature] = set()


async def setup(
    mass: MusicAssistant, manifest: ProviderManifest, config: ProviderConfig
) -> ProviderInstanceType:
    """Initialize provider(instance) with given configuration."""
    return ITunesSyncProvider(mass, manifest, config, SUPPORTED_FEATURES)


@dataclass
class LibraryTrackRow:
    """The play statistics of one library track, by its file path in the music folder."""

    item_id: int
    relative_path: str
    play_count: int
    last_played: int | None
    date_added: int | None


@dataclass
class SyncSummary:
    """What one sync run did."""

    matched: int = 0
    unmatched_itunes: int = 0
    library_updates: int = 0
    itunes_updates: int = 0
    itunes_written: bool = False
    itunes_write_skipped_reason: str | None = None


class ITunesSyncProvider(PluginProvider):
    """Plugin provider that syncs play statistics with an iTunes for Windows library file."""

    _sync_lock: asyncio.Lock
    _state_path: Path
    _unregister_commands: list[Callable[[], None]]

    async def get_config_entries(self) -> tuple[ConfigEntry, ...]:
        """Return Config entries to configure this provider."""
        return (
            ConfigEntry(
                key=CONF_ITL_PATH,
                type=ConfigEntryType.STRING,
                default_value=DEFAULT_ITL_PATH,
                required=True,
            ),
            ConfigEntry(
                key=CONF_SYNC_MODE,
                type=ConfigEntryType.STRING,
                options=[
                    ConfigValueOption(value=SYNC_MODE_READ_ONLY),
                    ConfigValueOption(value=SYNC_MODE_TWO_WAY),
                ],
                default_value=SYNC_MODE_READ_ONLY,
                required=True,
            ),
            ConfigEntry(
                key=CONF_ACTION_SYNC_NOW,
                type=ConfigEntryType.ACTION,
                action=CONF_ACTION_SYNC_NOW,
                required=False,
            ),
        )

    async def handle_async_init(self) -> None:
        """Handle async initialization."""
        self._sync_lock = asyncio.Lock()
        state_dir = Path(self.mass.storage_path) / "itunes_sync"
        await asyncio.to_thread(state_dir.mkdir, parents=True, exist_ok=True)
        self._state_path = state_dir / f"{self.instance_id}.json"
        self._unregister_commands = []

    async def loaded_in_mass(self) -> None:
        """Register the lifetime play count commands and schedule the first sync."""
        await super().loaded_in_mass()
        self._unregister_commands = [
            self.mass.register_api_command(
                "itunes_sync/play_counts",
                self.get_play_counts,
                required_scope=Scope.LIBRARY_READ,
            ),
            self.mass.register_api_command(
                "itunes_sync/top_items",
                self.get_lifetime_top_items,
                required_scope=Scope.LIBRARY_READ,
            ),
        ]
        self.mass.tasks.register_scheduled_task(
            task_id=self._sync_task_id,
            name="iTunes sync",
            handler=self.sync,
            schedule=TaskSchedule.hourly(),
            initial_delay=FIRST_SYNC_DELAY,
        )

    async def unload(self, is_removed: bool = False) -> None:
        """Stop the scheduled syncs and remove the commands of this plugin."""
        self.mass.tasks.unregister_scheduled_task(self._sync_task_id)
        for unregister in self._unregister_commands:
            unregister()
        self._unregister_commands = []
        await super().unload(is_removed)

    async def get_play_counts(self, item_ids: list[str]) -> dict[str, int]:
        """
        Return the lifetime play count of the given library tracks.

        :param item_ids: Library ids of the tracks.
        """
        return await get_track_play_counts(self.mass.music.database, item_ids)

    async def get_lifetime_top_items(
        self, media_type: MediaType, limit: int = 50
    ) -> list[TopItemResult]:
        """
        Return the most played library items of all time, plays from iTunes included.

        :param media_type: Track, album or artist.
        :param limit: Maximum number of items to return.
        """
        return await get_top_items(self.mass.music.database, MediaType(media_type), limit)

    async def handle_config_action(
        self, action: str
    ) -> tuple[ConfigEntry, ...] | ConfigActionResult | None:
        """Run a sync when the Sync now button is pressed."""
        if action != CONF_ACTION_SYNC_NOW:
            return await super().handle_config_action(action)
        try:
            summary = await self.sync()
        except (OSError, ItlFormatError) as err:
            raise ActionUnavailable(f"iTunes sync failed: {err}") from err
        return ConfigActionResult(
            message=self._describe(summary),
            translation_key=f"{CONF_ACTION_SYNC_NOW}.result",
            translation_args=[
                str(summary.matched),
                str(summary.library_updates),
                str(summary.itunes_updates),
            ],
        )

    async def sync(self) -> SyncSummary:
        """Sync play statistics between the iTunes library file and the library once."""
        async with self._sync_lock:
            return await self._sync()

    async def _sync(self) -> SyncSummary:
        """Run one sync; callers hold the sync lock."""
        summary = SyncSummary()
        itl_path = Path(str(self.config.get_value(CONF_ITL_PATH)))
        # iTunes stores local times: the container runs in the same time zone (TZ)
        timezone = get_timezone(host_timezone_name())
        two_way = self.config.get_value(CONF_SYNC_MODE) == SYNC_MODE_TWO_WAY

        stat_before = await asyncio.to_thread(itl_path.stat)
        library = await asyncio.to_thread(ItlLibrary.load, itl_path, timezone)
        itunes_tracks = await asyncio.to_thread(library.tracks)
        library_rows = await self._get_library_rows()
        state = await asyncio.to_thread(self._load_state)

        itunes_by_key = {track.location.lower(): track for track in itunes_tracks}
        rows_by_path = {row.relative_path: row for row in library_rows}
        matches = match_tracks_by_path(
            {
                key: _normalized_parts(track.location, windows=True)
                for key, track in itunes_by_key.items()
            },
            {path: _normalized_parts(path, windows=False) for path in rows_by_path},
        )
        summary.matched = len(matches)
        summary.unmatched_itunes = len(itunes_by_key) - len(matches)

        can_write_itunes = two_way and self._file_is_quiet(stat_before)
        if two_way and not can_write_itunes:
            summary.itunes_write_skipped_reason = "the iTunes library changed recently"

        library_updates: list[tuple[int, int, int | None, int | None]] = []
        new_state: dict[str, dict[str, Any]] = {}
        for index, (itunes_key, relative_path) in enumerate(matches.items()):
            if index % 200 == 0:
                await asyncio.sleep(0)
            track = itunes_by_key[itunes_key]
            row = rows_by_path[relative_path]
            previous = TrackSyncState.from_dict(state.get(relative_path) or {})
            result = reconcile_play_count(
                previous, track.play_count, row.play_count, can_write_itunes
            )
            last_played = merge_last_played(track.last_played, row.last_played)
            date_added = merge_date_added(track.date_added, row.date_added)
            if (
                result.write_library
                or last_played != row.last_played
                or date_added != row.date_added
            ):
                library_updates.append((row.item_id, result.total, last_played, date_added))
            if can_write_itunes and (
                result.write_itunes
                or (last_played and last_played != track.last_played)
                or (date_added and date_added != track.date_added)
            ):
                library.set_track_statistics(track, result.total, last_played, date_added)
                summary.itunes_updates += 1
            new_state[relative_path] = result.state.to_dict()

        if summary.itunes_updates:
            written, reason = await asyncio.to_thread(
                self._write_itunes_library, library, itl_path, stat_before
            )
            summary.itunes_written = written
            if not written:
                summary.itunes_write_skipped_reason = reason
                summary.itunes_updates = 0
                # nothing reached iTunes: keep what it holds as the last seen count
                for relative_path, itunes_key in ((path, key) for key, path in matches.items()):
                    stored = new_state[relative_path]
                    stored["itunes_seen"] = itunes_by_key[itunes_key].play_count
                    stored["itunes_before_write"] = None
        await self._update_library(library_updates)
        summary.library_updates = len(library_updates)
        # keep the state of tracks that are missing from this run, so they resume later
        await asyncio.to_thread(self._save_state, {**state, **new_state})
        self.logger.info(self._describe(summary))
        return summary

    @property
    def _sync_task_id(self) -> str:
        """Return the id of the scheduled sync task of this instance."""
        return f"itunes_sync_{self.instance_id}"

    async def _get_library_rows(self) -> list[LibraryTrackRow]:
        """Return the play statistics of every library track that comes from a local file."""
        query = (
            f"SELECT tracks.item_id, mappings.provider_item_id, tracks.play_count, "
            f"tracks.last_played, tracks.timestamp_added "
            f"FROM {DB_TABLE_PROVIDER_MAPPINGS} AS mappings "
            f"JOIN {DB_TABLE_TRACKS} AS tracks ON tracks.item_id = mappings.item_id "
            f"WHERE mappings.media_type = 'track' "
            f"AND mappings.provider_domain = '{LIBRARY_PROVIDER_DOMAIN}'"
        )
        rows: list[LibraryTrackRow] = []
        async for row in self.mass.music.database.iter_rows_from_query(query):
            rows.append(
                LibraryTrackRow(
                    item_id=int(row["item_id"]),
                    relative_path=str(row["provider_item_id"]),
                    play_count=int(row["play_count"] or 0),
                    last_played=int(row["last_played"]) if row["last_played"] else None,
                    date_added=int(row["timestamp_added"]) if row["timestamp_added"] else None,
                )
            )
            if len(rows) % 200 == 0:
                await asyncio.sleep(0)
        return rows

    async def _update_library(self, updates: list[tuple[int, int, int | None, int | None]]) -> None:
        """Store the synced play statistics in the library tracks table."""
        database = self.mass.music.database
        async with database.deferred_commit():
            for index, (item_id, play_count, last_played, date_added) in enumerate(updates):
                await database.execute_write(
                    f"UPDATE {DB_TABLE_TRACKS} SET play_count = :play_count, "
                    "last_played = COALESCE(:last_played, last_played), "
                    "timestamp_added = COALESCE(:date_added, timestamp_added) "
                    "WHERE item_id = :item_id",
                    {
                        "play_count": play_count,
                        "last_played": last_played,
                        "date_added": date_added,
                        "item_id": item_id,
                    },
                )
                if index % 100 == 0:
                    await asyncio.sleep(0)

    def _write_itunes_library(
        self, library: ItlLibrary, itl_path: Path, stat_before: os.stat_result
    ) -> tuple[bool, str | None]:
        """Back up and replace the iTunes library file, unless it changed since it was read."""
        stat_now = itl_path.stat()
        if (stat_now.st_mtime, stat_now.st_size) != (stat_before.st_mtime, stat_before.st_size):
            return False, "the iTunes library changed while syncing"
        backup_dir = itl_path.parent / BACKUP_FOLDER_NAME
        backup_dir.mkdir(exist_ok=True)
        stamp = time.strftime("%Y-%m-%d %H%M%S")
        (backup_dir / f"iTunes Library {stamp}.itl").write_bytes(itl_path.read_bytes())
        backups = sorted(backup_dir.glob("iTunes Library *.itl"))
        for old_backup in backups[:-BACKUPS_TO_KEEP]:
            old_backup.unlink(missing_ok=True)
        library.save(itl_path)
        return True, None

    def _file_is_quiet(self, stat_result: os.stat_result) -> bool:
        """Return whether the iTunes library has not changed for a while."""
        return time.time() - stat_result.st_mtime >= WRITE_QUIET_SECONDS

    def _load_state(self) -> dict[str, dict[str, Any]]:
        """Return the per-track sync state stored after the last sync."""
        try:
            stored = json.loads(self._state_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as err:
            self.logger.warning("Ignoring unreadable iTunes sync state: %s", err)
            return {}
        if not isinstance(stored, dict) or stored.get("version") != STATE_VERSION:
            return {}
        tracks = stored.get("tracks")
        return tracks if isinstance(tracks, dict) else {}

    def _save_state(self, tracks: dict[str, dict[str, Any]]) -> None:
        """Store the per-track sync state, replacing the file in one step."""
        temp_path = self._state_path.with_suffix(".tmp")
        temp_path.write_text(
            json.dumps({"version": STATE_VERSION, "tracks": tracks}), encoding="utf-8"
        )
        temp_path.replace(self._state_path)

    def _describe(self, summary: SyncSummary) -> str:
        """Return a one-line description of a sync run."""
        text = (
            f"iTunes sync: {summary.matched} tracks matched, {summary.library_updates} updated "
            f"in the library, {summary.itunes_updates} updated in iTunes"
        )
        if summary.unmatched_itunes:
            text += f", {summary.unmatched_itunes} iTunes tracks not in the library"
        if summary.itunes_write_skipped_reason:
            text += f" (iTunes not written: {summary.itunes_write_skipped_reason})"
        return text


def _normalized_parts(path: str, windows: bool) -> tuple[str, ...]:
    """Return the lowercased, Unicode-normalized parts of a file path for matching."""
    normalized = unicodedata.normalize("NFC", path).lower()
    if windows:
        return PureWindowsPath(normalized).parts
    return PurePosixPath(normalized).parts
