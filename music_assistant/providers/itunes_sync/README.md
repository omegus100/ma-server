# iTunes Sync

Keeps the play statistics of local music files in sync between an iTunes for Windows library
file (`iTunes Library.itl`) and the Music Assistant library: play count, last played and date
added.

## Layout

- `itl.py` reads and writes the iTunes library file. The file is a header followed by a body
  that is zlib-compressed and, for its first 100 KiB, AES-encrypted with a fixed key. Track
  records (`mith`) hold the statistics at fixed offsets; their string records (`mhoh`) hold the
  title, artist, album and file location. Only those fixed-size fields are changed, so the
  layout of the body never moves. Dates are stored as seconds since 1904 in the local time of
  the computer running iTunes, so the server must run in the same time zone (`TZ`).
- `sync.py` holds the logic that does not touch files or the database: matching tracks and
  combining counts.
- `__init__.py` is the plugin: it reads both sides, applies `sync.py` and writes the results.

## Matching

A track is matched by the end of its file path (`Artist/Album/Song.mp3`), so iTunes and Music
Assistant may reach the music folder under different roots. The longest common tail wins and a
tail that two library tracks share is not used. Only tracks of the Local files source take part.

## Combining counts

Per track the plugin stores, after every sync, the combined total and what each side held. On
the next sync only the plays made since then on each side are added to the total, so a play is
never counted twice and either app can be used freely. The first time a track is seen its plays
on both sides are added, unless both sides hold the same count (they were synced before and the
stored state was lost). Last played takes the latest time of both sides; date added the earliest.

A library count below the stored one means the library was reset (for example after removing and
adding the source again); the next sync restores it.

## Writing to iTunes

Only in two-way mode, and only when the library file has not changed for two minutes, because
iTunes may be saving it. Before a write a copy goes to `iTunes Sync Backups` next to the file
(the last ten are kept), the new file is decoded again to check it holds exactly the intended
data, and it replaces the old file in one step. If the file changed while the sync ran, nothing
is written and the next sync tries again.

iTunes keeps the library in memory while it runs and saves it on exit, which can overwrite a
write made in between. The stored state keeps the iTunes count from before each write, so the
next sync recognises that case, counts only the plays iTunes added since and writes the total
again.

## Schedule

The sync is a scheduled task of the tasks controller: two minutes after startup, then every
hour, and whenever the Sync now button is pressed.

## State

The per-track state lives in `itunes_sync/<instance id>.json` in the Music Assistant data folder,
keyed by the file path in the music folder.
