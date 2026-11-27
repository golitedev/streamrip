import asyncio
import base64
import logging
import os
from enum import Enum

import aiofiles
from mutagen import id3
from mutagen.flac import FLAC, Picture
from mutagen.id3 import (
    APIC,  # type: ignore
    ID3,
    ID3NoHeaderError,
)
from mutagen.mp4 import MP4, MP4Cover, MP4FreeForm
from mutagen.oggopus import OggOpus
from mutagen.oggvorbis import OggVorbis

from .track import TrackMetadata
from .util import format_copyright

logger = logging.getLogger("streamrip")

FLAC_MAX_BLOCKSIZE = 16777215  # 16.7 MB

MP4_KEYS = (
    "\xa9nam",
    "\xa9ART",
    "\xa9alb",
    r"aART",
    "\xa9wrt",
    "\xa9day",
    "\xa9cmt",
    "desc",
    "purd",
    "\xa9grp",
    "\xa9gen",
    "\xa9lyr",
    "\xa9too",
    "cprt",
    "cpil",
    "trkn",
    "disk",
    None,
    None,
    "\xa9day",
    "----:com.apple.iTunes:ISRC",
)

MP3_KEYS = (
    id3.TIT2,  # type: ignore
    id3.TPE1,  # type: ignore
    id3.TALB,  # type: ignore
    id3.TPE2,  # type: ignore
    id3.TCOM,  # type: ignore
    id3.TDRC,  # type: ignore
    id3.COMM,  # type: ignore
    None,
    None,
    id3.GP1,  # type: ignore
    id3.TCON,  # type: ignore
    id3.USLT,  # type: ignore
    id3.TEN,  # type: ignore
    id3.TCOP,  # type: ignore
    id3.TCMP,  # type: ignore
    id3.TRCK,  # type: ignore
    id3.TPOS,  # type: ignore
    None,
    None,
    id3.TDRC,  # type: ignore
    id3.TSRC,
)


METADATA_TYPES = (
    "title",
    "artist",
    "album",
    "albumartist",
    "composer",
    "year",
    "comment",
    "description",
    "purchase_date",
    "grouping",
    "genre",
    "lyrics",
    "encoder",
    "copyright",
    "compilation",
    "tracknumber",
    "discnumber",
    "tracktotal",
    "disctotal",
    "date",
    "isrc",
)


FLAC_KEY = {v: v.upper() for v in METADATA_TYPES}
FLAC_KEY.update(
    {
        v: v.upper()
        for v in (
            "label",
            "barcode",
            "albumcomposer",
            "albumversion",
            "originaldate",
            "releasedate",
            "releasetype",
            "qobuz_release_type",
            "work",
            "artists",
            "albumartists",
            "qobuz_album_id",
            "qobuz_track_id",
            "qobuz_track_releasedate",
            "qobuz_track_originaldate",
            "itunesadvisory",
        )
    }
)
MP4_KEY = dict(zip(METADATA_TYPES, MP4_KEYS))
MP3_KEY = dict(zip(METADATA_TYPES, MP3_KEYS))
MP3_KEY["releasedate"] = id3.TDRL
MP4_FREEFORM = "----:com.apple.iTunes:"
# Use the release-type field recognized by players for ID3 and MP4.
CUSTOM_TAG_NAMES = {"RELEASETYPE": "MusicBrainz Album Type"}
PLAYLIST_RELEASE_FIELDS = frozenset(
    {
        "date",
        "year",
        "originaldate",
        "releasedate",
        "releasetype",
        "compilation",
        "albumversion",
        "albumcomposer",
    }
)


class Container(Enum):
    FLAC = 1
    AAC = 2
    MP3 = 3
    OGG = 4
    OPUS = 5

    def get_mutagen_class(self, path: str):
        if self == Container.FLAC:
            return FLAC(path)
        elif self == Container.AAC:
            return MP4(path)
        elif self == Container.MP3:
            try:
                return ID3(path)
            except ID3NoHeaderError:
                return ID3()
        elif self == Container.OGG:
            return OggVorbis(path)
        elif self == Container.OPUS:
            return OggOpus(path)
        # unreachable
        return {}

    def get_tag_pairs(self, meta, exclude=()) -> list[tuple]:
        excluded = {name.casefold() for name in exclude}
        if self in (Container.FLAC, Container.OGG, Container.OPUS):
            return self._tag_flac(meta, excluded)
        elif self == Container.MP3:
            return self._tag_mp3(meta, excluded)
        elif self == Container.AAC:
            return self._tag_mp4(meta, excluded)
        # unreachable
        return []

    def _tag_flac(self, meta: TrackMetadata, excluded=frozenset()) -> list[tuple]:
        out = []
        for k, v in FLAC_KEY.items():
            if k in excluded:
                continue
            tag = self._attr_from_meta(meta, k)
            if tag:
                if k in {
                    "tracknumber",
                    "discnumber",
                    "tracktotal",
                    "disctotal",
                }:
                    tag = f"{int(tag):02}"

                out.append((v, tag if isinstance(tag, list) else str(tag)))
        for key, values in meta.credits.items():
            if values and key not in excluded:
                # Replace the display composer with individual credited names.
                out = [(k, v) for k, v in out if k != key.upper()]
                out.append((key.upper(), values))
        out.extend(
            (key.upper(), value)
            for key, value in meta.replaygain.items()
            if key not in excluded
        )
        for key, value in meta.album.qobuz_playlist_source.items():
            source_key = f"qobuz_source_{key}"
            if key not in excluded and source_key not in excluded:
                out.append((source_key.upper(), value))
        return out

    def _tag_mp3(self, meta: TrackMetadata, excluded=frozenset()):
        out = []
        for k, v in MP3_KEY.items():
            if k in excluded:
                continue
            if k == "tracknumber":
                text = f"{meta.tracknumber}/{meta.album.tracktotal}"
            elif k == "discnumber":
                text = f"{meta.discnumber}/{meta.album.disctotal}"
            else:
                text = self._attr_from_meta(meta, k)

            if text is not None and v is not None:
                frame = v(encoding=3, text=text)
                out.append((frame.HashKey, frame))
        for key, values in self._qobuz_extra_tags(meta, excluded, MP3_KEY):
            frame = id3.TXXX(
                encoding=3, desc=CUSTOM_TAG_NAMES.get(key, key), text=values
            )
            out.append((frame.HashKey, frame))
        return out

    def _tag_mp4(self, meta: TrackMetadata, excluded=frozenset()):
        out = []
        for k, v in MP4_KEY.items():
            if k in excluded:
                continue
            if k == "tracknumber":
                text = [(meta.tracknumber, meta.album.tracktotal)]
            elif k == "discnumber":
                text = [(meta.discnumber, meta.album.disctotal)]
            elif k == "isrc" and meta.isrc is not None:
                # because ISRC is an mp4 freeform value (not supported natively)
                # we have to pass in the actual bytes to mutagen
                # See mutagen.MP4Tags.__render_freeform
                text = [MP4FreeForm(meta.isrc.encode("utf-8"))]
            else:
                text = self._attr_from_meta(meta, k)

            if v is not None and text is not None:
                if k == "compilation":
                    text = bool(text)
                out.append((v, text))
        # The existing ©day atom already carries the release date for MP4.
        out.extend(
            (
                MP4_FREEFORM + CUSTOM_TAG_NAMES.get(key, key),
                [MP4FreeForm(value.encode("utf-8")) for value in values],
            )
            for key, values in self._qobuz_extra_tags(meta, excluded, MP4_KEY)
            if key != "RELEASEDATE"
        )
        return out

    def _qobuz_extra_tags(self, meta, excluded, native):
        if meta.qobuz_track_id is not None:
            for key, values in self._tag_flac(meta, excluded):
                field = key.casefold()
                if native.get(field) is None and field not in {
                    "tracktotal",
                    "disctotal",
                }:
                    yield key, values if isinstance(values, list) else [values]

    def _attr_from_meta(self, meta: TrackMetadata, attr: str) -> str | list[str] | None:
        if meta.album.qobuz_playlist_source and attr in PLAYLIST_RELEASE_FIELDS:
            return None
        if attr == "composer" and (composers := meta.credits.get("composer")):
            return composers
        if attr == "label":
            return meta.album.info.label
        if attr == "albumversion":
            return meta.album.version if meta.qobuz_track_id is not None else None
        if attr == "work":
            return meta.info.work
        if attr == "copyright":
            return (
                format_copyright(meta.copyright)
                if meta.copyright is not None
                else meta.album.get_copyright()
            )
        in_trackmetadata = {
            "title",
            "album",
            "artist",
            "tracknumber",
            "discnumber",
            "composer",
            "isrc",
            "lyrics",
            "artists",
            "qobuz_track_id",
            "qobuz_track_releasedate",
            "qobuz_track_originaldate",
            "itunesadvisory",
        }
        if attr in in_trackmetadata:
            if attr == "album":
                return meta.album.album
            val = getattr(meta, attr)
            if val is None:
                return None
            return val if isinstance(val, list) else str(val)
        else:
            if attr == "genre":
                if meta.album.qobuz_album_id is not None:
                    return meta.album.genre
                return meta.album.get_genres()
            val = getattr(meta.album, attr)
            if val is None:
                return None
            return val if isinstance(val, list) else str(val)

    def tag_audio(self, audio, tags: list[tuple]):
        for k, v in tags:
            audio[k] = v

    def clear_qobuz_group_id(self, audio):
        self._remove_tags(
            audio,
            {
                "qobuz_group_id",
                "txxx:qobuz_group_id",
                MP4_FREEFORM.casefold() + "qobuz_group_id",
            },
        )

    def clear_playlist_release_tags(self, audio):
        fields = PLAYLIST_RELEASE_FIELDS | {"originalyear", "musicbrainz_albumtype"}
        if self == Container.MP3:
            names = {f"txxx:{key}" for key in fields}
            names.update(
                {
                    "tdrc",
                    "tyer",
                    "tdat",
                    "tdrl",
                    "tdor",
                    "tory",
                    "tcmp",
                    "txxx:musicbrainz album type",
                }
            )
        elif self == Container.AAC:
            fields |= {"musicbrainz album type"}
            names = {MP4_FREEFORM.casefold() + key for key in fields} | {"©day", "cpil"}
        else:
            names = fields
        self._remove_tags(audio, names)

    def _remove_tags(self, audio, names):
        tags = audio if self == Container.MP3 else audio.tags
        if tags is not None:
            for key in list(tags.keys()):
                if key.casefold() in names:
                    del tags[key]

    async def embed_cover(self, audio, cover_path):
        if self in (Container.FLAC, Container.OGG, Container.OPUS):
            size = await asyncio.to_thread(os.path.getsize, cover_path)
            if size > FLAC_MAX_BLOCKSIZE:
                raise Exception("Cover art too big for FLAC")
            cover = Picture()
            cover.type = 3
            cover.mime = "image/jpeg"
            async with aiofiles.open(cover_path, "rb") as img:
                cover.data = await img.read()
            if self == Container.FLAC:
                audio.add_picture(cover)
            else:
                audio["metadata_block_picture"] = [
                    base64.b64encode(cover.write()).decode("ascii")
                ]
        elif self == Container.MP3:
            cover = APIC()
            cover.type = 3
            cover.mime = "image/jpeg"
            async with aiofiles.open(cover_path, "rb") as img:
                cover.data = await img.read()
            audio.add(cover)
        elif self == Container.AAC:
            async with aiofiles.open(cover_path, "rb") as img:
                cover = MP4Cover(await img.read(), imageformat=MP4Cover.FORMAT_JPEG)
            audio["covr"] = [cover]

    def save_audio(self, audio, path):
        if self == Container.MP3:
            audio.save(path)
        else:
            audio.save()


async def tag_file(
    path: str, meta: TrackMetadata, cover_path: str | None, exclude=(), *, verify=False
):
    ext = path.split(".")[-1].lower()
    if ext == "flac":
        container = Container.FLAC
    elif ext == "m4a":
        container = Container.AAC
    elif ext == "mp3":
        container = Container.MP3
    elif ext == "ogg":
        container = Container.OGG
    elif ext == "opus":
        container = Container.OPUS
    else:
        raise Exception(f"Invalid extension {ext}")

    audio = container.get_mutagen_class(path)
    tags = container.get_tag_pairs(meta, exclude)
    logger.debug("Writing tags: %s", ", ".join(key for key, _ in tags))
    if meta.qobuz_track_id is not None:
        container.clear_qobuz_group_id(audio)
    if meta.album.qobuz_playlist_source:
        container.clear_playlist_release_tags(audio)
    container.tag_audio(audio, tags)
    if cover_path is not None:
        await container.embed_cover(audio, cover_path)
    container.save_audio(audio, path)
    if verify:
        written = container.get_mutagen_class(path)
        for key, expected in dict(tags).items():
            actual = written.get(key)
            if isinstance(actual, list) and not isinstance(expected, list):
                expected = [expected]
            if actual != expected:
                raise ValueError(f"Could not verify {key} in converted audio")


def qobuz_file_ids(audio) -> tuple[str | None, str | None]:
    def read(key):
        tags = audio.tags or {}
        value = tags.get(key) or tags.get("TXXX:" + key) or tags.get(MP4_FREEFORM + key)
        if hasattr(value, "text"):
            value = value.text
        if isinstance(value, list):
            value = value[0] if len(value) == 1 else None
        if isinstance(value, bytes):
            return value.decode("utf-8", errors="replace")
        return value if isinstance(value, str) else None

    return read("QOBUZ_ALBUM_ID"), read("QOBUZ_TRACK_ID")


def qobuz_album_signature(audio) -> tuple:
    tags = {key.casefold(): value for key, value in (audio.tags or {}).items()}
    fields = (
        ("releasedate", "tdrl", "©day"),
        ("albumartist", "tpe2", "aart"),
        ("albumartists", "txxx:albumartists", MP4_FREEFORM.casefold() + "albumartists"),
        (
            "releasetype",
            "txxx:musicbrainz album type",
            MP4_FREEFORM.casefold() + "musicbrainz album type",
        ),
        ("compilation", "tcmp", "cpil"),
    )
    signature = []
    for aliases in fields:
        value = next((tags[key] for key in aliases if key in tags), ())
        value = getattr(value, "text", value)
        if not isinstance(value, (list, tuple)):
            value = (value,)
        signature.append(
            tuple(
                item.decode("utf-8", errors="replace")
                if isinstance(item, bytes)
                else "1"
                if item is True
                else str(item)
                for item in value
            )
        )
    return tuple(signature)
