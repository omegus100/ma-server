"""Read and write play statistics in an iTunes for Windows library file (iTunes Library.itl)."""

from __future__ import annotations

import datetime
import zlib
from dataclasses import dataclass, field
from pathlib import Path, PureWindowsPath
from typing import TYPE_CHECKING
from urllib.parse import unquote

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

if TYPE_CHECKING:
    from zoneinfo import ZoneInfo

ITL_MAGIC = b"hdfm"
ITL_KEY = b"BHUILuilfghuila3"
# iTunes only encrypts the start of the (compressed) body
ITL_ENCRYPTED_PREFIX = 102400
ITL_SUPPORTED_MAJOR_VERSION = "12"
MAC_EPOCH = datetime.datetime(1904, 1, 1)  # noqa: DTZ001 - iTunes stores naive local times

TRACK_RECORD = b"mith"
STRING_RECORD = b"mhoh"
# offsets inside a track record header
OFFSET_PLAY_COUNT = 76
OFFSET_LAST_PLAYED = 100
OFFSET_DATE_ADDED = 120
OFFSET_PERSISTENT_ID = 32
MIN_TRACK_HEADER = OFFSET_DATE_ADDED + 4
MAX_TRACK_HEADER = 4096
# string record types
STRING_TITLE = 2
STRING_ALBUM = 3
STRING_ARTIST = 4
STRING_URL = 11
STRING_LOCATION = 13
STRING_ALBUM_ARTIST = 27


class ItlFormatError(Exception):
    """Raised when a file is not an iTunes library this module can safely handle."""


@dataclass
class ItlTrack:
    """A file-backed track in an iTunes library and the play statistics iTunes keeps for it."""

    location: str
    title: str
    artist: str
    album: str
    album_artist: str
    persistent_id: str
    play_count: int
    last_played: int | None
    date_added: int | None
    record_offsets: list[int] = field(default_factory=list)

    @property
    def path_parts(self) -> tuple[str, ...]:
        """Return the parts of the file location, lowercased, for matching by path."""
        return tuple(part.lower() for part in PureWindowsPath(self.location).parts)


class ItlLibrary:
    """An iTunes library file, decoded in memory."""

    def __init__(self, header: bytes, body: bytearray, timezone: ZoneInfo) -> None:
        """
        Initialize the library from its decoded parts.

        :param header: The unencrypted file header.
        :param body: The decrypted and decompressed library body.
        :param timezone: The time zone iTunes ran in, used for its local timestamps.
        """
        self._header = header
        self._body = body
        self._timezone = timezone

    @classmethod
    def from_bytes(cls, data: bytes, timezone: ZoneInfo) -> ItlLibrary:
        """
        Decode an iTunes library from the raw file contents.

        :param data: The raw contents of an iTunes Library.itl file.
        :param timezone: The time zone iTunes ran in, used for its local timestamps.
        """
        if data[:4] != ITL_MAGIC:
            raise ItlFormatError("Not an iTunes library file")
        header_length = int.from_bytes(data[4:8], "big")
        if header_length < 17 or header_length > len(data):
            raise ItlFormatError("Invalid iTunes library header")
        header = data[:header_length]
        version = cls._version_from_header(header)
        if version.split(".")[0] != ITL_SUPPORTED_MAJOR_VERSION:
            raise ItlFormatError(f"Unsupported iTunes library version {version}")
        try:
            body = zlib.decompress(_crypt(data[header_length:], encrypt=False))
        except zlib.error as err:
            raise ItlFormatError("Could not decompress the iTunes library") from err
        return cls(header, bytearray(body), timezone)

    @classmethod
    def load(cls, path: str | Path, timezone: ZoneInfo) -> ItlLibrary:
        """
        Read and decode an iTunes library file.

        :param path: Path to the iTunes Library.itl file.
        :param timezone: The time zone iTunes ran in, used for its local timestamps.
        """
        return cls.from_bytes(Path(path).read_bytes(), timezone)

    @property
    def version(self) -> str:
        """Return the iTunes version that wrote the library."""
        return self._version_from_header(self._header)

    @property
    def body(self) -> bytes:
        """Return the decoded library body."""
        return bytes(self._body)

    def tracks(self) -> list[ItlTrack]:
        """Return all file-backed tracks, with duplicate records of one file merged."""
        tracks_by_location: dict[str, ItlTrack] = {}
        for offset, header_length, strings in self._iter_track_records():
            location = strings.get(STRING_LOCATION) or _location_from_url(strings.get(STRING_URL))
            if not location:
                continue
            key = location.lower()
            if existing := tracks_by_location.get(key):
                existing.record_offsets.append(offset)
                continue
            record = self._body[offset : offset + header_length]
            tracks_by_location[key] = ItlTrack(
                location=location,
                title=strings.get(STRING_TITLE, ""),
                artist=strings.get(STRING_ARTIST, ""),
                album=strings.get(STRING_ALBUM, ""),
                album_artist=strings.get(STRING_ALBUM_ARTIST, ""),
                persistent_id=record[OFFSET_PERSISTENT_ID : OFFSET_PERSISTENT_ID + 8][::-1].hex(),
                play_count=_read_uint32(record, OFFSET_PLAY_COUNT),
                last_played=self._to_utc(_read_uint32(record, OFFSET_LAST_PLAYED)),
                date_added=self._to_utc(_read_uint32(record, OFFSET_DATE_ADDED)),
                record_offsets=[offset],
            )
        return list(tracks_by_location.values())

    def set_track_statistics(
        self,
        track: ItlTrack,
        play_count: int,
        last_played: int | None,
        date_added: int | None,
    ) -> None:
        """
        Set the play statistics of a track in every record that iTunes keeps for its file.

        :param track: The track to update, as returned by tracks().
        :param play_count: The new play count.
        :param last_played: The new last played time (UTC epoch seconds), or None to keep it.
        :param date_added: The new date added (UTC epoch seconds), or None to keep it.
        """
        for offset in track.record_offsets:
            _write_uint32(self._body, offset + OFFSET_PLAY_COUNT, play_count)
            if last_played is not None:
                _write_uint32(self._body, offset + OFFSET_LAST_PLAYED, self._to_mac(last_played))
            if date_added is not None:
                _write_uint32(self._body, offset + OFFSET_DATE_ADDED, self._to_mac(date_added))
        track.play_count = play_count
        track.last_played = last_played if last_played is not None else track.last_played
        track.date_added = date_added if date_added is not None else track.date_added

    def to_bytes(self) -> bytes:
        """Encode the library into the iTunes file format."""
        encoded_body = _crypt(zlib.compress(bytes(self._body), 1), encrypt=True)
        header = bytearray(self._header)
        header[8:12] = (len(header) + len(encoded_body)).to_bytes(4, "big")
        return bytes(header) + encoded_body

    def save(self, path: str | Path) -> None:
        """
        Write the library to a file, replacing it in one step.

        The encoded result is decoded again first and must hold exactly the same data,
        so a file that iTunes could not read is never written.

        :param path: Path to write the iTunes Library.itl file to.
        """
        data = self.to_bytes()
        verified = ItlLibrary.from_bytes(data, self._timezone)
        if verified.body != self.body:
            raise ItlFormatError("Encoded library does not decode to the same data")
        target = Path(path)
        temp_path = target.with_name(f".{target.name}.tmp")
        temp_path.write_bytes(data)
        temp_path.replace(target)

    def _iter_track_records(self) -> list[tuple[int, int, dict[int, str]]]:
        """Return the offset, header length and string fields of every track record."""
        body = self._body
        records: list[tuple[int, int, dict[int, str]]] = []
        offset = body.find(TRACK_RECORD)
        while offset != -1:
            header_length = _read_uint32(body, offset + 4)
            total_length = _read_uint32(body, offset + 8)
            if not MIN_TRACK_HEADER <= header_length <= MAX_TRACK_HEADER:
                offset = body.find(TRACK_RECORD, offset + 4)
                continue
            strings: dict[int, str] = {}
            position = offset + header_length
            end = offset + max(total_length, header_length)
            while position < end and body[position : position + 4] == STRING_RECORD:
                record_length = _read_uint32(body, position + 8)
                if record_length < 40:
                    break
                string_type = _read_uint32(body, position + 12)
                encoding = _read_uint32(body, position + 24)
                length = min(_read_uint32(body, position + 28), record_length - 40)
                raw = bytes(body[position + 40 : position + 40 + length])
                strings[string_type] = raw.decode(
                    "utf-16-le" if encoding == 1 else "utf-8", errors="replace"
                )
                position += record_length
            records.append((offset, header_length, strings))
            offset = body.find(TRACK_RECORD, max(end, offset + 4))
        return records

    def _to_utc(self, mac_seconds: int) -> int | None:
        """Convert an iTunes local timestamp to UTC epoch seconds (None when unset)."""
        if not mac_seconds:
            return None
        local = MAC_EPOCH + datetime.timedelta(seconds=mac_seconds)
        return int(local.replace(tzinfo=self._timezone).timestamp())

    def _to_mac(self, utc_seconds: int) -> int:
        """Convert UTC epoch seconds to an iTunes local timestamp."""
        local = datetime.datetime.fromtimestamp(utc_seconds, self._timezone).replace(tzinfo=None)
        return int((local - MAC_EPOCH).total_seconds())

    @staticmethod
    def _version_from_header(header: bytes) -> str:
        """Return the iTunes version string stored in a library header."""
        length = header[16]
        return header[17 : 17 + length].decode("ascii", errors="replace")


def _crypt(data: bytes, encrypt: bool) -> bytes:
    """Encrypt or decrypt the part of a library body that iTunes encrypts."""
    length = min(len(data), ITL_ENCRYPTED_PREFIX)
    length -= length % 16
    cipher = Cipher(algorithms.AES(ITL_KEY), modes.ECB())  # noqa: S305 - iTunes file format
    worker = cipher.encryptor() if encrypt else cipher.decryptor()
    return worker.update(data[:length]) + worker.finalize() + data[length:]


def _location_from_url(url: str | None) -> str | None:
    """Return a Windows path from a file:// url that iTunes stored, if any."""
    if not url or not url.startswith("file://"):
        return None
    path = unquote(url.removeprefix("file://localhost").removeprefix("file://"))
    return path.replace("/", "\\")


def _read_uint32(data: bytes | bytearray, offset: int) -> int:
    """Read a little-endian unsigned 32-bit integer."""
    return int.from_bytes(data[offset : offset + 4], "little")


def _write_uint32(data: bytearray, offset: int, value: int) -> None:
    """Write a little-endian unsigned 32-bit integer."""
    data[offset : offset + 4] = max(0, min(value, 0xFFFFFFFF)).to_bytes(4, "little")
