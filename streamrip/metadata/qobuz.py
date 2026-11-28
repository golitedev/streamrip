"""Interpret Qobuz credits without splitting display names into invented artists."""

import logging
import math
import re
import unicodedata
from datetime import date
from decimal import Decimal
from html.parser import HTMLParser

logger = logging.getLogger("streamrip")

_GROUP_NAME = re.compile(
    r"\b(?:band|choir|collective|combo|duo|ensemble|octet|orchestra|quartet|"
    r"quintet|septet|sextet|trio)\b"
)
_CREDIT_SEPARATOR = re.compile(r"((?:\r\n?|\n)[ \t]*-[ \t]+| - )")
_NAME_SUFFIX = re.compile(r"[^,]+,\s*(?:jr\.?|sr\.?|ii|iii|iv)", re.IGNORECASE)
_PRODUCER_AFFILIATION = re.compile(
    r"(?P<person>[^,]+?)\s+for\s+.+,\s*(?:inc|corp|ltd|llc)\.?",
    re.IGNORECASE,
)

ROLE_TAGS = {
    "mainartist": ("main",),
    "featuredartist": ("featured",),
    "composer": ("composer",),
    "composerlyricist": ("composer", "lyricist"),
    "lyricist": ("lyricist",),
    "writer": ("writer",),
    "producer": ("producer",),
    "coproducer": ("producer",),
    "executiveproducer": ("executiveproducer",),
    "coexecutiveproducer": ("executiveproducer",),
    "musicproducer": ("producer",),
    "arranger": ("arranger",),
    "conductor": ("conductor",),
    "remixer": ("remixer",),
    "mixer": ("mixer",),
    "mixingengineer": ("mixer",),
    "engineer": ("engineer",),
    "balanceengineer": ("engineer",),
    "recordingengineer": ("engineer",),
    "liverecordingengineer": ("engineer",),
    "audiorestoration": ("engineer",),
    "additionalengineer": ("engineer",),
    "recordedby": ("engineer",),
    "additionalproducer": ("producer",),
    "producedby": ("producer",),
    "studioproducer": ("producer",),
    "workarranger": ("arranger",),
    "performancearranger": ("arranger",),
    "recordingarranger": ("arranger",),
    "vocalarranger": ("arranger",),
    "songwriter": ("writer",),
    "author": ("writer",),
    "remix": ("remixer",),
    "director": ("director",),
    "coarranger": ("arranger",),
    "musicdirector": ("director",),
    "musicdirectorconductor": ("director", "conductor"),
    "remixingengineer": ("engineer",),
    "stringarranger": ("arranger",),
    "stringsarranger": ("arranger",),
    "hornarranger": ("arranger",),
    "hornsarranger": ("arranger",),
    "guitararranger": ("arranger",),
    "orchestrator": ("arranger",),
    "additionalstudioproducer": ("producer",),
    "associateproducer": ("producer",),
    "assistantproducer": ("producer",),
    "recordingproducer": ("producer",),
    "vocalproducer": ("producer",),
    "additionalproduction": ("producer",),
    "codirector": ("director",),
    "audiorecordingengineer": ("engineer",),
    "masteringengineer": ("engineer",),
    "masterer": ("engineer",),
    "immersivemasterer": ("engineer",),
    "remasteringengineer": ("engineer",),
    "assistantengineer": ("engineer",),
    "assistantrecordingengineer": ("engineer",),
    "asstrecordingengineer": ("engineer",),
    "assistantadditionalrecordingengineer": ("engineer",),
    "assistantmasteringengineer": ("engineer",),
    "recordingsecondengineer": ("engineer",),
    "masteringsecondengineer": ("engineer",),
    "secondengineer": ("engineer",),
    "ndengineer": ("engineer",),  # Qobuz's "2nd Engineer", after role_key.
    "chiefengineer": ("engineer",),
    "studioengineer": ("engineer",),
    "vocalengineer": ("engineer",),
    "vocalrecordingengineer": ("engineer",),
    "stringrecordingengineer": ("engineer",),
    "hornsengineer": ("engineer",),
    "assistantstringsengineer": ("engineer",),
    "overdubengineer": ("engineer",),
    "programmingengineer": ("engineer",),
    "digitaleditingengineer": ("engineer",),
    "vocaleditingengineer": ("engineer",),
    "mixengineer": ("mixer",),
    "immersivemixengineer": ("mixer",),
    "surroundmixingengineer": ("mixer",),
    "musicpublisher": ("publisher",),
    "editor": ("editor",),
    "vocalediting": ("editor",),
    "comixingengineer": ("mixer",),
    "additionalmixingengineer": ("mixer",),
    "assistantmixingengineer": ("engineer",),
    "assistantmixengineer": ("engineer",),
    "assistantmixer": ("engineer",),
    "mixingsecondengineer": ("engineer",),
    "remixingsecondengineer": ("engineer",),
    "engineermixer": ("engineer", "mixer"),
}
PERFORMER_ROLES = {
    "bodhran",
    "tinwhistle",
    "hammondborgan",
    "wurlitzer",
    "basspedalskeyboards",
    "duetvocals",
    "harmonyvocals",
    "mellotron",
    "moogbass",
    "sleighbells",
    "sopranosaxophone",
    "tomtomdrums",
    "vibes",
    "performer",
    "associatedperformer",
    "vocals",
    "vocal",
    "vocalist",
    "leadvocals",
    "leadvocalist",
    "leadsinger",
    "singer",
    "additionalvocals",
    "backgroundvocals",
    "backgroundvocal",
    "backgroundvocalist",
    "backingvocals",
    "guitar",
    "guitarra",
    "acousticguitar",
    "electricguitar",
    "slideguitar",
    "stringguitar",  # Qobuz's "12 String Guitar", after role_key.
    "bass",
    "bassguitar",
    "doublebass",
    "bassviolin",
    "synthbass",
    "drums",
    "electronicdrums",
    "percussion",
    "keyboards",
    "orchestronkeyboards",
    "keyboard",
    "piano",
    "electronics",
    "synthesizer",
    "moog",
    "theremin",
    "saxophone",
    "trumpet",
    "trombone",
    "flute",
    "clarinet",
    "violin",
    "viola",
    "cello",
    "strings",
    "accordion",
    "accordionist",
    "harmonica",
    "harp",
    "organ",
    "orchestra",
    "ensemble",
    "stringquartet",
    "choir",
    "soloist",
    "featuredvocals",
    "withvocals",
    "voice",
    "voices",
    "chorus",
    "tenorvocalist",
    "bassvocalist",
    "sopranovocalist",
    "rapvocalist",
    "additionalvocalist",
    "soprano",
    "tenor",
    "baritone",
    "bassbaritonevocals",
    "mezzosoprano",
    "sopranovocals",
    "tenorvocals",
    "baritonevocals",
    "withperformance",
    "performance",
    "musician",
    "allinstruments",
    "rap",
    "mainmc",
    "banjo",
    "sitar",
    "harpsichord",
    "vocoder",
    "speaker",
    "dj",
    "turntables",
    "melodica",
    "clapping",
    "mezzosopranovocals",
    "secondvocals",
    "treble",
    "bassbaritonevocals",
    "boysoprano",
    "vocalaccompaniment",
    "spokenvoice",
    "voicesamples",
    "fiddle",
    "guitaranytype",
    "interprete",
    "studiomusician",
    "additionalmusicians",
    "instruments",
    "ukulele",
    "mandolin",
    "mandola",
    "dobro",
    "steelguitar",
    "pedalsteelguitar",
    "lapsteelguitar",
    "rhythmguitar",
    "leadguitar",
    "acousticbaritoneguitar",
    "requintoguitar",
    "acousticbass",
    "acousticcello",
    "violoncello",
    "oboe",
    "bassoon",
    "horn",
    "horns",
    "frenchhorn",
    "brass",
    "tuba",
    "flugelhorn",
    "cornet",
    "altosaxophone",
    "tenorsaxophone",
    "baritonesaxophone",
    "leadviolin",
    "additionalkeyboards",
    "additionalpiano",
    "hammondorgan",
    "cembalo",
    "bandoneon",
    "acordeon",
    "vocalensemble",
    "rapperformedby",
    "claps",
    "bongos",
    "congas",
    "guiro",
    "bells",
    "timbales",
    "tambourine",
    "triangle",
    "timpani",
    "marimba",
    "marimbaphonepercussion",
    "vibraphone",
    "cajavallenata",
    "maracas",
    "shaker",
    "shekere",
    "snaredrum",
    "bassdrum",
    "programmer",
    "programming",
    "additionalprogramming",
    "drumprogrammer",
    "drumprogramming",
    "keyboardsprogrammer",
    "keyboardsprogramming",
    "synthesizerprogrammer",
    "synthesizerprogramming",
    "rhythmprogrammer",
    "additionalprogrammer",
}
# Additional roles establish boundaries without implying a performing artist.
ARTIST_CREDIT_ROLES = (
    set(ROLE_TAGS)
    | PERFORMER_ROLES
    | {
        "musicpublisher",
        "publisher",
        "studiopersonnel",
        "production",
        "other",
        "artist",
        "beats",
        "musicproduction",
        "sampledartist",
        "digitaleditor",
        "graphicdesign",
        "adapter",
        "videowriter",
        "unknown",
        "voiceeditor",
        "artdirector",
        "directorharpsichord",
        "participant",
        "productionmanager",
        "chorusmaster",
        "postproducer",
        "assistant",
        "samples",
        "contributor",
        "orchestracontractor",
        "orchestralcontractor",
    }
)


# A newly recognized contributor role can establish the name boundary without
# promoting the contributor to a main or featured artist.
ROLE_TAGS.update(
    {
        "librettist": ("librettist",),
        "producedengineeredby": ("producer", "engineer"),
        "compilationproducer": ("producer", "compilationproducer"),
        "reissueproducer": ("producer", "reissueproducer"),
        "choirarranger": ("arranger",),
        "stringsconductor": ("conductor",),
        "chorusdirector": ("director", "chorusdirector"),
        "digitalmasterer": ("engineer", "masteringengineer"),
        "digitalremasterer": ("engineer", "remasteringengineer"),
        "digitalremasteringmasterer": ("engineer", "remasteringengineer"),
        "soundengineer": ("engineer",),
        "tonmeister": ("engineer", "tonmeister"),
        "editingengineer": ("engineer",),
        "digitaleditor": ("editor",),
        "remasteringsupervisor": ("remasteringsupervisor",),
        "assistantvocalrecordingengineer": ("engineer",),
        "additionalvocalrecordingengineer": ("engineer",),
    }
)
PERFORMER_ROLES.update(
    {
        "bassvocal",
        "uprightbass",
        "drumkit",
        "additionaldrums",
        "piccolo",
        "bassclarinet",
        "musicalensemble",
        "chamberensemble",
        "baritonevocalist",
        "contraltovocalist",
        "mezzosopranovocalist",
        "bassbaritonevocalist",
        "bassbaritone",
        "contralto",
        "countertenor",
        "sopranosolo",
        "lute",
        "tabla",
        "tabladrums",
        "tambura",
        "scratches",
        "narrator",
        "concertmaster",
        "sequencerprogrammer",
        "ondesmartenot",
    }
)
KNOWN_ROLES = ARTIST_CREDIT_ROLES | ROLE_TAGS.keys() | PERFORMER_ROLES


def text(value) -> str | None:
    if isinstance(value, str):
        return value.strip() or None
    return None


class _DescriptionParser(HTMLParser):
    """Keep review text and paragraph breaks without embedding HTML in tags."""

    _BLOCKS = frozenset(
        {
            "article",
            "blockquote",
            "div",
            "h1",
            "h2",
            "h3",
            "h4",
            "h5",
            "h6",
            "hr",
            "ol",
            "p",
            "pre",
            "section",
            "table",
            "tr",
            "ul",
        }
    )

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.ignored_tag: str | None = None

    def handle_starttag(self, tag, attrs):
        if self.ignored_tag is not None:
            return
        if tag in {"head", "script", "style", "template"}:
            self.ignored_tag = tag
        elif tag in self._BLOCKS:
            self.parts.append("\n\n")
        elif tag in {"br", "li"}:
            self.parts.append("\n")
        elif tag in {"td", "th"}:
            self.parts.append(" ")

    def handle_endtag(self, tag):
        if self.ignored_tag is not None:
            if tag == self.ignored_tag:
                self.ignored_tag = None
            return
        if tag in self._BLOCKS:
            self.parts.append("\n\n")
        elif tag in {"td", "th"}:
            self.parts.append(" ")

    def handle_data(self, data):
        if self.ignored_tag is None:
            self.parts.append(data)


def description_text(value) -> str:
    """Convert Qobuz's HTML descriptions to readable, entity-decoded text."""
    value = text(value)
    if value is None:
        return ""
    parser = _DescriptionParser()
    parser.feed(value)
    parser.close()
    lines = [
        re.sub(r"[^\S\n]+", " ", line).strip()
        for line in "".join(parser.parts).splitlines()
    ]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def unique_names(values) -> list[str]:
    names, seen = [], set()
    for value in values:
        name = text(value)
        if name and name.casefold() not in seen:
            seen.add(name.casefold())
            names.append(name)
    return names


def role_key(value: str) -> str:
    return re.sub(r"[^a-z]", "", unicodedata.normalize("NFKD", value).casefold())


def name_key(value: str) -> str:
    """Match spelling/case/diacritic variants against supplied structured names."""
    value = unicodedata.normalize("NFKD", value).casefold()
    return " ".join("".join(c for c in value if not unicodedata.combining(c)).split())


def contributor_name(value) -> str | None:
    name = text(value)
    if name is None or name_key(name) in {
        "unknown",
        "n/a",
        "n.a.",
        "not applicable",
        "spoken word",
        "spoken words",
    }:
        return None
    return name


def artist_credit(main: list[str], featured: list[str]) -> str:
    featured = unique_names(featured)
    featured_keys = {name_key(n) for n in featured}
    main = [n for n in unique_names(main) if name_key(n) not in featured_keys]
    if main and featured:
        return ", ".join(main) + " feat. " + ", ".join(featured)
    return ", ".join(main or featured)


def structured_artists(entries) -> tuple[list[str], list[str]]:
    main, featured = [], []
    for entry in entries or []:
        if not isinstance(entry, dict) or not (
            name := contributor_name(entry.get("name"))
        ):
            continue
        roles = entry.get("roles") or []
        if isinstance(roles, str):
            roles = [roles]
        keys = {role_key(r) for r in roles if isinstance(r, str)}
        if "featuredartist" in keys:
            featured.append(name)
        elif not keys or "mainartist" in keys:
            main.append(name)
    featured_keys = {name_key(n) for n in featured}
    return (
        unique_names(n for n in main if name_key(n) not in featured_keys),
        unique_names(featured),
    )


def corroborates_group_credit(artist: dict, member: str, tracks: list) -> bool:
    """Check that the album names an ensemble and a track credits that ensemble."""
    primary = name_key(artist["name"])
    member = re.escape(name_key(member))
    remainder = re.sub(rf"(?<!\w){member}(?!\w)", " ", primary, count=1)
    if remainder == primary or not _GROUP_NAME.search(remainder):
        return False

    artist_id = artist.get("id")
    for track in tracks:
        performer = track.get("performer") if isinstance(track, dict) else None
        if not isinstance(performer, dict) or not (name := text(performer.get("name"))):
            continue
        performer_id = performer.get("id")
        if name_key(name) == primary and (
            artist_id is None
            or performer_id is None
            or str(artist_id) == str(performer_id)
        ):
            return True
    return False


def contributor_credits(
    raw, known_names=(), *, artist_names=()
) -> dict[str, list[str]]:
    """Keep supported roles at a known name boundary; never guess artist names."""
    credits: dict[str, list[str]] = {}
    if not isinstance(raw, str):
        return credits
    anchors = sorted(
        unique_names(map(contributor_name, known_names)), key=len, reverse=True
    )
    corroborated_artists = {
        name_key(n) for n in unique_names(map(contributor_name, artist_names))
    }
    # Protect structured names that themselves contain Qobuz's credit separator.
    protected = raw
    replacements = {}
    for index, name in enumerate(anchors):
        if " - " in name:
            marker = f"\x00{index}\x00"
            protected = re.sub(
                re.escape(name + ", "),
                lambda _: marker + ", ",
                protected,
                flags=re.IGNORECASE,
            )
            replacements[marker] = name
    bare_names = 0
    last_bare_name = ""
    established_credit = False
    segments = _CREDIT_SEPARATOR.split(protected)
    for separator, segment in zip(["", *segments[1::2]], segments[::2]):
        for marker, name in replacements.items():
            segment = segment.replace(marker, name)
        segment = segment.strip()
        parts = [p.strip() for p in segment.split(",")]
        anchored = None
        boundary = None
        for candidate in anchors:
            size = candidate.count(",") + 1
            # An unknown token here could be another component of a name such
            # as "Smith, Jane", rather than a role. Do not truncate that name.
            if (
                len(parts) > size
                and name_key(", ".join(parts[:size])) == name_key(candidate)
                and role_key(parts[size]) in KNOWN_ROLES
            ):
                anchored, boundary = candidate, size
                break
        if "," not in segment:
            bare_names = (
                bare_names + 1 if segment and separator == " - " else int(bool(segment))
            )
            last_bare_name = segment
            logger.debug("Unparsed Qobuz contributor credit: %s", segment)
            continue
        ambiguous = bare_names > 0 and separator == " - " and not anchored
        # An inline dash can be part of a name. Require an established credit
        # list, or a conductor explicitly credited after a list of ensembles.
        after_ensembles = (
            bare_names >= 2
            and _GROUP_NAME.search(name_key(last_bare_name)) is not None
            and role_key(parts[1]) == "conductor"
        )
        bare_names = 0
        if ambiguous and not (established_credit or after_ensembles):
            logger.debug("Unparsed Qobuz contributor credit: %s", segment)
            continue
        if anchored:
            name = anchored
            roles = parts[boundary:]
        else:
            boundary = next(
                (i for i in range(1, len(parts)) if role_key(parts[i]) in KNOWN_ROLES),
                None,
            )
            if boundary is None:
                logger.debug("Unparsed Qobuz contributor credit: %s", segment)
                continue
            name, roles = ", ".join(parts[:boundary]), parts[boundary:]
            if boundary > 1 and not _NAME_SUFFIX.fullmatch(name):
                affiliation = _PRODUCER_AFFILIATION.fullmatch(name)
                if not affiliation or not {
                    "producer",
                    "executiveproducer",
                }.intersection(ROLE_TAGS.get(role_key(roles[0]), ())):
                    logger.debug("Unparsed Qobuz contributor credit: %s", segment)
                    continue
                logger.debug("Qobuz producer credit with affiliation: %s", segment)
                name = affiliation["person"].strip()
            name = next(
                (known for known in anchors if name_key(name) == name_key(known)),
                name,
            )
        if not (name := contributor_name(name)):
            continue
        role_keys = [role_key(role) for role in roles]
        if ambiguous and any(key not in KNOWN_ROLES for key in role_keys):
            logger.debug("Unparsed Qobuz contributor credit: %s", segment)
            continue
        established_credit = True
        for role, key in zip(roles, role_keys):
            if key not in ROLE_TAGS and key not in PERFORMER_ROLES:
                logger.debug("Unmapped Qobuz contributor role: %s (%s)", role, name)
                continue
            if (
                key in {"mainartist", "featuredartist"}
                and role_keys[0] not in ARTIST_CREDIT_ROLES
            ):
                # A contributor role alone does not establish an artist credit.
                continue
            if key == "mainartist" and role.strip().casefold() != "mainartist":
                # Legacy "Main Artist" credits can include engineers and writers.
                # Only structured artist fields can corroborate those entries;
                # a structured composer name establishes no artist credit.
                credits.setdefault("legacy_main", []).append(name)
                continue
            if (
                key in {"mainartist", "featuredartist"}
                and (
                    ambiguous
                    or any(value not in ARTIST_CREDIT_ROLES for value in role_keys)
                )
                and name_key(name) not in corroborated_artists
            ):
                # Preserve engineering/writing credits without promoting an
                # ambiguous, partly understood free-text name to an artist.
                logger.debug("Ambiguous Qobuz artist credit: %s", segment)
                continue
            for tag in ROLE_TAGS.get(key, ()):
                if tag == "publisher" and "|".join(map(name_key, name.split("|"))) in {
                    "copyright control",
                    "copyright control|copyright control",
                    "unknown publisher",
                }:
                    continue
                credits.setdefault(tag, []).append(name)
            if key in PERFORMER_ROLES:
                value = (
                    name
                    if key in {"performer", "associatedperformer"}
                    else f"{name} ({role})"
                )
                credits.setdefault("performer", []).append(value)
    legacy = credits.pop("legacy_main", [])
    for name in legacy:
        if name_key(name) in corroborated_artists:
            credits.setdefault("main", []).append(name)
        else:
            logger.debug("Uncorroborated Qobuz legacy main artist: %s", name)
    # A specific featured credit takes precedence over a broad main-artist role.
    featured = {name_key(n) for n in credits.get("featured", [])}
    if "main" in credits:
        credits["main"] = [n for n in credits["main"] if name_key(n) not in featured]
    return {tag: unique_names(names) for tag, names in credits.items()}


def replaygain_tags(audio_info) -> dict[str, str]:
    """Copy supplied finite ReplayGain values; never calculate or invent gains."""
    tags = {}
    if not isinstance(audio_info, dict):
        return tags
    for scope in ("track", "album"):
        for kind in ("gain", "peak"):
            key = f"replaygain_{scope}_{kind}"
            value = audio_info.get(key)
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
                or (kind == "peak" and value < 0)
            ):
                continue
            tags[key] = (
                f"{value:.2f} dB"
                if kind == "gain"
                else format(Decimal(str(value)), "f")
            )
    return tags


def with_version(title: str, version) -> str:
    version = text(version)

    def key(value):
        return " ".join(re.findall(r"\w+", value.casefold()))

    if version and " " + key(version) + " " not in " " + key(title) + " ":
        return f"{title} ({version})"
    return title


def release_date(value) -> str | None:
    value = text(value)
    if value and re.fullmatch(r"\d{4}(?:-\d{2}(?:-\d{2})?)?", value):
        try:
            date.fromisoformat(value + {4: "-01-01", 7: "-01", 10: ""}[len(value)])
            return value
        except ValueError:
            pass
    return None


def availability_date(response: dict) -> str | None:
    return (
        release_date(response.get("release_date_download"))
        or release_date(response.get("release_date_stream"))
        or release_date(response.get("release_date"))
    )
