from __future__ import annotations

import logging
from dataclasses import dataclass, field
from hashlib import sha256
from typing import Optional

from ..filepath_utils import clean_filename, clean_filepath
from .covers import Covers
from .qobuz import (
    artist_credit,
    corroborates_group_credit,
    description_text,
    name_key,
    release_date,
    structured_artists,
    text,
    unique_names,
    with_version,
)
from .util import format_copyright, get_quality_id, safe_get, typed

PHON_COPYRIGHT = "\u2117"
COPYRIGHT = "\u00a9"
QOBUZ_RELEASE_TYPES = {
    "album": "album",
    "boxset": "album",
    "single": "single",
    "epmini": "ep",
    "ep": "ep",
    "compilation": "compilation",
    "bestof": "compilation",
}

logger = logging.getLogger("streamrip")


@dataclass(slots=True)
class AlbumInfo:
    id: str
    quality: int
    container: str
    label: Optional[str] = None
    explicit: bool = False
    sampling_rate: int | float | None = None
    bit_depth: int | None = None
    booklets: list[dict] | None = None


@dataclass(slots=True)
class AlbumMetadata:
    info: AlbumInfo
    album: str
    albumartist: str
    year: str
    genre: list[str]
    covers: Covers
    tracktotal: int
    disctotal: int = 1
    albumcomposer: str | None = None
    comment: str | None = None
    compilation: str | None = None
    copyright: str | None = None
    date: str | None = None
    description: str | None = None
    encoder: str | None = None
    grouping: str | None = None
    lyrics: str | None = None
    purchase_date: str | None = None
    albumartists: list[str] = field(default_factory=list)
    barcode: str | None = None
    originaldate: str | None = None
    qobuz_album_id: str | None = None
    version: str = ""
    releasedate: str | None = None
    releasetype: str | None = None
    qobuz_credit_names: list[str] = field(default_factory=list)
    qobuz_playlist_source: dict[str, str | list[str]] = field(default_factory=dict)
    qobuz_release_type: str | None = None
    qobuz_group_id: str | None = None

    def use_qobuz_playlist_album(
        self, title: str, *, playlist_id: str | None = None
    ) -> None:
        self.qobuz_playlist_source = {
            key: value
            for key in (
                "album",
                "albumartist",
                "albumartists",
                "date",
                "year",
                "originaldate",
                "releasedate",
                "releasetype",
                "compilation",
            )
            if (value := getattr(self, key))
        }
        self.album = title
        self.albumartist = "Various Artists"
        self.albumartists = [self.albumartist]
        identity = f"id:{playlist_id}" if playlist_id is not None else f"title:{title}"
        self.qobuz_group_id = f"qobuz:playlist:{sha256(identity.encode()).hexdigest()}"

    def get_genres(self) -> str:
        return ", ".join(self.genre)

    def get_copyright(self) -> str | None:
        return format_copyright(self.copyright)

    def format_folder_path(self, formatter: str) -> str:
        # Available keys: "albumartist", "title", "year", "bit_depth", "sampling_rate",
        # "id", and "albumcomposer",

        none_str = "Unknown"
        info: dict[str, str | int | float] = {
            "albumartist": clean_filename(self.albumartist),
            "albumcomposer": clean_filename(self.albumcomposer or "") or none_str,
            "bit_depth": self.info.bit_depth or none_str,
            "id": self.info.id,
            "sampling_rate": self.info.sampling_rate or none_str,
            "title": clean_filename(self.album),
            "year": self.year,
            "container": self.info.container,
            "format": self.info.container,
            "album": clean_filename(self.album),
            "version": clean_filename(self.version),
            "date": self.date or none_str,
            "label": clean_filename(self.info.label or none_str),
            "genre": clean_filename(self.get_genres()),
            "upc": self.barcode or none_str,
        }

        return clean_filepath(formatter.format(**info))

    @classmethod
    def from_qobuz(cls, resp: dict, *, track: dict | None = None) -> AlbumMetadata:
        album = with_version(
            text(resp.get("title")) or "Unknown Album", resp.get("version")
        )
        tracktotal = resp.get("tracks_count", 1)
        # Qobuz's genres_list hierarchy is in French even when genre.name is
        # English. Keep the localized primary name (upstream fix #942), without
        # splitting a single genre such as Hip-Hop/Rap or falling back to French.
        genre = text(safe_get(resp, "genre", "name"))
        genres = [genre] if genre else []
        originaldate = release_date(resp.get("release_date_original"))
        releasedate = (
            release_date(resp.get("release_date_download"))
            or release_date(resp.get("release_date_stream"))
            or release_date(resp.get("release_date"))
        )
        date = releasedate or originaldate
        year = date[:4] if date is not None else "Unknown"
        qobuz_release_type = text(resp.get("release_type"))
        releasetype = QOBUZ_RELEASE_TYPES.get((qobuz_release_type or "").casefold())

        _copyright = resp.get("copyright", "")

        main, featured = structured_artists(resp.get("artists"))
        primary = text(safe_get(resp, "artist", "name"))
        if not main:
            main = (
                [primary]
                if primary and name_key(primary) not in {name_key(n) for n in featured}
                else []
            )
        tracks = safe_get(resp, "tracks", "items", default=[]) or []
        credit_names = []
        if (
            len(main) == 1
            and primary
            and name_key(primary) not in {name_key(name) for name in featured}
            and corroborates_group_credit(resp["artist"], main[0], [*tracks, track])
        ):
            # The structured member name can still help parse track credits.
            credit_names = unique_names([*main, *featured])
            main = [primary]
        albumartist = artist_credit(main, featured) or "Unknown Artist"
        albumartists = unique_names([*main, *featured])

        albumcomposer = text(safe_get(resp, "composer", "name"))
        _label = resp.get("label")
        if isinstance(_label, dict):
            _label = _label.get("name")
        label = text(_label)
        description = description_text(resp.get("description"))
        disctotal = max(
            [
                resp.get("media_count") or 1,
                *[track.get("media_number") or 1 for track in tracks],
            ]
        )
        explicit = resp.get("parental_warning") is True

        # Non-embedded information
        cover_urls = Covers.from_qobuz(resp)

        bit_depth = typed(resp.get("maximum_bit_depth"), int | None)
        sampling_rate = typed(resp.get("maximum_sampling_rate"), int | float | None)
        quality = get_quality_id(bit_depth, sampling_rate)
        # Make sure it is non-empty list
        booklets = typed(resp.get("goodies", None) or None, list | None)
        # `qobuz_id` is a separate internal number, not the public album URL ID.
        item_id = str(resp["id"])

        if sampling_rate and bit_depth:
            container = "FLAC"
        else:
            container = "MP3"

        info = AlbumInfo(
            id=item_id,
            quality=quality,
            container=container,
            label=label,
            explicit=explicit,
            sampling_rate=sampling_rate,
            bit_depth=bit_depth,
            booklets=booklets,
        )
        return AlbumMetadata(
            info,
            album,
            albumartist,
            year,
            genre=genres,
            version=text(resp.get("version")) or "",
            covers=cover_urls,
            albumcomposer=albumcomposer,
            comment=None,
            compilation="1" if releasetype == "compilation" else None,
            copyright=_copyright,
            date=date,
            description=description,
            disctotal=disctotal,
            encoder=None,
            grouping=None,
            lyrics=None,
            purchase_date=None,
            tracktotal=tracktotal,
            albumartists=albumartists,
            barcode=text(resp.get("upc")),
            originaldate=originaldate,
            qobuz_album_id=item_id,
            releasedate=releasedate,
            releasetype=releasetype,
            qobuz_credit_names=credit_names,
            qobuz_release_type=qobuz_release_type,
            qobuz_group_id=f"qobuz:album:{item_id}",
        )

    @classmethod
    def from_deezer(cls, resp: dict) -> AlbumMetadata | None:
        album = resp.get("title", "Unknown Album")
        tracktotal = typed(resp.get("track_total", 0) or resp.get("nb_tracks", 0), int)
        disctotal = typed(resp["tracks"][-1]["disk_number"], int)
        genres = [typed(g["name"], str) for g in resp["genres"]["data"]]

        date = typed(resp["release_date"], str)
        year = date[:4]
        _copyright = None
        description = None
        albumartist = typed(safe_get(resp, "artist", "name"), str)
        albumcomposer = None
        label = resp.get("label")
        booklets = None
        explicit = typed(
            resp.get("parental_warning", False) or resp.get("explicit_lyrics", False),
            bool,
        )

        # not embedded
        quality = 2
        bit_depth = 16
        sampling_rate = 44100
        container = "FLAC"

        cover_urls = Covers.from_deezer(resp)
        item_id = str(resp["id"])

        info = AlbumInfo(
            id=item_id,
            quality=quality,
            container=container,
            label=label,
            explicit=explicit,
            sampling_rate=sampling_rate,
            bit_depth=bit_depth,
            booklets=booklets,
        )
        return AlbumMetadata(
            info,
            album,
            albumartist,
            year,
            genre=genres,
            covers=cover_urls,
            albumcomposer=albumcomposer,
            comment=None,
            compilation=None,
            copyright=_copyright,
            date=date,
            description=description,
            disctotal=disctotal,
            encoder=None,
            grouping=None,
            lyrics=None,
            purchase_date=None,
            tracktotal=tracktotal,
        )

    @classmethod
    def from_soundcloud(cls, resp) -> AlbumMetadata:
        track = resp
        track_id = track["id"]
        bit_depth, sampling_rate = None, None
        explicit = typed(
            safe_get(track, "publisher_metadata", "explicit", default=False),
            bool,
        )
        genre = typed(track.get("genre"), str | None)
        genres = [genre] if genre is not None else []
        artist = typed(safe_get(track, "publisher_metadata", "artist"), str | None)
        artist = artist or typed(track["user"]["username"], str)
        albumartist = artist
        date = typed(track.get("created_at"), str)
        year = date[:4]
        label = typed(track.get("label_name"), str | None)
        description = typed(track.get("description"), str | None)
        album_title = typed(
            safe_get(track, "publisher_metadata", "album_title"),
            str | None,
        )
        album_title = album_title or "Unknown album"
        copyright = typed(safe_get(track, "publisher_metadata", "p_line"), str | None)
        tracktotal = 1
        disctotal = 1
        quality = 0
        covers = Covers.from_soundcloud(resp)

        info = AlbumInfo(
            # There are no albums in soundcloud, so we just identify them by a track ID
            id=track_id,
            quality=quality,
            container="MP3",
            label=label,
            explicit=explicit,
            sampling_rate=sampling_rate,
            bit_depth=bit_depth,
            booklets=None,
        )
        return AlbumMetadata(
            info,
            album_title,
            albumartist,
            year,
            genre=genres,
            covers=covers,
            albumcomposer=None,
            comment=None,
            compilation=None,
            copyright=copyright,
            date=date,
            description=description,
            disctotal=disctotal,
            encoder=None,
            grouping=None,
            lyrics=None,
            purchase_date=None,
            tracktotal=tracktotal,
        )

    @classmethod
    def from_tidal(cls, resp) -> AlbumMetadata | None:
        """

        Args:
        ----
            resp: API response containing album metadata.

        Returns: AlbumMetadata instance if the album is streamable, otherwise None.


        """
        streamable = resp.get("allowStreaming", False)
        if not streamable:
            return None

        item_id = str(resp["id"])
        album = typed(resp.get("title", "Unknown Album"), str)
        tracktotal = typed(resp.get("numberOfTracks", 1), int)
        # genre not returned by API
        date = typed(resp.get("releaseDate"), str)
        year = date[:4]
        _copyright = typed(resp.get("copyright", ""), str)

        artists = typed(resp.get("artists", []), list)
        albumartist = ", ".join(a["name"] for a in artists)
        if not albumartist:
            albumartist = typed(safe_get(resp, "artist", "name", default=""), str)

        disctotal = typed(resp.get("numberOfVolumes", 1), int)
        # label not returned by API

        # non-embedded
        explicit = typed(resp.get("explicit", False), bool)
        covers = Covers.from_tidal(resp)
        if covers is None:
            covers = Covers()

        quality_map: dict[str, int] = {
            "LOW": 0,
            "HIGH": 1,
            "LOSSLESS": 2,
            "HI_RES": 3,
        }

        tidal_quality = resp.get("audioQuality", "LOW")
        quality = quality_map[tidal_quality]
        if quality >= 2:
            sampling_rate = 44100
            if quality == 3:
                bit_depth = 24
            else:
                bit_depth = 16
        else:
            sampling_rate = None
            bit_depth = None

        info = AlbumInfo(
            id=item_id,
            quality=quality,
            container="MP4",
            label=None,
            explicit=explicit,
            sampling_rate=sampling_rate,
            bit_depth=bit_depth,
            booklets=None,
        )
        return AlbumMetadata(
            info,
            album,
            albumartist,
            year,
            genre=[],
            covers=covers,
            albumcomposer=None,
            comment=None,
            compilation=None,
            copyright=_copyright,
            date=date,
            description=None,
            disctotal=disctotal,
            encoder=None,
            grouping=None,
            lyrics=None,
            purchase_date=None,
            tracktotal=tracktotal,
        )

    @classmethod
    def from_tidal_playlist_track_resp(cls, resp: dict) -> AlbumMetadata | None:
        album_resp = resp["album"]
        streamable = resp.get("allowStreaming", False)
        if not streamable:
            return None

        item_id = str(resp["id"])
        album = typed(album_resp.get("title", "Unknown Album"), str)
        tracktotal = 1
        # genre not returned by API
        date = typed(resp.get("streamStartDate"), str | None)
        if date is not None:
            year = date[:4]
        else:
            year = "Unknown Year"

        _copyright = typed(resp.get("copyright", ""), str)
        artists = typed(resp.get("artists", []), list)
        albumartist = ", ".join(a["name"] for a in artists)
        if not albumartist:
            albumartist = typed(
                safe_get(resp, "artist", "name", default="Unknown Albumbartist"), str
            )

        disctotal = typed(resp.get("volumeNumber", 1), int)
        # label not returned by API

        # non-embedded
        explicit = typed(resp.get("explicit", False), bool)
        covers = Covers.from_tidal(album_resp)
        if covers is None:
            covers = Covers()

        quality_map: dict[str, int] = {
            "LOW": 0,
            "HIGH": 1,
            "LOSSLESS": 2,
            "HI_RES": 3,
        }

        tidal_quality = resp.get("audioQuality", "LOW")
        quality = quality_map[tidal_quality]
        if quality >= 2:
            sampling_rate = 44100
            if quality == 3:
                bit_depth = 24
            else:
                bit_depth = 16
        else:
            sampling_rate = None
            bit_depth = None

        info = AlbumInfo(
            id=item_id,
            quality=quality,
            container="MP4",
            label=None,
            explicit=explicit,
            sampling_rate=sampling_rate,
            bit_depth=bit_depth,
            booklets=None,
        )
        return AlbumMetadata(
            info,
            album,
            albumartist,
            year,
            genre=[],
            covers=covers,
            albumcomposer=None,
            comment=None,
            compilation=None,
            copyright=_copyright,
            date=date,
            description=None,
            disctotal=disctotal,
            encoder=None,
            grouping=None,
            lyrics=None,
            purchase_date=None,
            tracktotal=tracktotal,
        )

    @classmethod
    def from_incomplete_deezer_track_resp(cls, resp: dict) -> AlbumMetadata | None:
        album_resp = resp["album"]
        album_id = album_resp["id"]
        album = album_resp["title"]
        covers = Covers.from_deezer(album_resp)
        date = album_resp["release_date"]
        year = date[:4]
        albumartist = ", ".join(a["name"] for a in resp["contributors"])
        explicit = resp.get("explicit_lyrics", False)

        info = AlbumInfo(
            id=album_id,
            quality=2,
            container="MP4",
            label=None,
            explicit=explicit,
            sampling_rate=None,
            bit_depth=None,
            booklets=None,
        )
        return AlbumMetadata(
            info,
            album,
            albumartist,
            year,
            genre=[],
            covers=covers,
            albumcomposer=None,
            comment=None,
            compilation=None,
            copyright=None,
            date=date,
            description=None,
            disctotal=1,
            encoder=None,
            grouping=None,
            lyrics=None,
            purchase_date=None,
            tracktotal=1,
        )

    @classmethod
    def from_track_resp(cls, resp: dict, source: str) -> AlbumMetadata | None:
        if source == "qobuz":
            return cls.from_qobuz(resp["album"], track=resp)
        if source == "tidal":
            return cls.from_tidal_playlist_track_resp(resp)
        if source == "soundcloud":
            return cls.from_soundcloud(resp)
        if source == "deezer":
            if "tracks" not in resp["album"]:
                return cls.from_incomplete_deezer_track_resp(resp)
            return cls.from_deezer(resp["album"])
        raise Exception("Invalid source")

    @classmethod
    def from_album_resp(cls, resp: dict, source: str) -> AlbumMetadata | None:
        if source == "qobuz":
            return cls.from_qobuz(resp)
        if source == "tidal":
            return cls.from_tidal(resp)
        if source == "soundcloud":
            return cls.from_soundcloud(resp)
        if source == "deezer":
            return cls.from_deezer(resp)
        raise Exception("Invalid source")
