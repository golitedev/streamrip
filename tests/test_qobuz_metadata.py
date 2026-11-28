import asyncio
import copy
import json
import shutil
from pathlib import Path

import pytest
from mutagen.flac import FLAC

from streamrip.metadata import AlbumMetadata, TrackMetadata, tag_file
from streamrip.metadata.qobuz import (
    contributor_credits,
    description_text,
    release_date,
    replaygain_tags,
    structured_artists,
    with_version,
)
from streamrip.metadata.tagger import Container

with open("tests/qobuz_track_resp.json") as f:
    BASE = json.load(f)


def metadata(resp=None):
    resp = copy.deepcopy(BASE if resp is None else resp)
    return TrackMetadata.from_qobuz(AlbumMetadata.from_qobuz(resp["album"]), resp)


@pytest.mark.parametrize(
    "raw, expected",
    [
        (None, ""),
        (42, ""),
        ("", ""),
        ("<p><br /></p><!-- No review -->", ""),
        (
            "Already plain text. © Reviewer/Qobuz",
            "Already plain text. © Reviewer/Qobuz",
        ),
        (
            "First paragraph.\n\nSecond paragraph.",
            "First paragraph.\n\nSecond paragraph.",
        ),
        (
            '<p data-path-to-node="0">Listen to '
            '<em data-index-in-node="10">The Album</em>.<br /><br />'
            "A tribute! &copy; Reviewer/Qobuz</p>",
            "Listen to The Album.\n\nA tribute! © Reviewer/Qobuz",
        ),
        (
            "<div>\n <p>First paragraph.</p>\n <p>Second paragraph.</p>\n</div>",
            "First paragraph.\n\nSecond paragraph.",
        ),
        ("One<br>Two<BR/>Three", "One\nTwo\nThree"),
        ("<p>Rock&nbsp;&amp;&nbsp;roll &#169; 2024</p>", "Rock & roll © 2024"),
        ("<p>3 &lt; 5 &amp; 7 &gt; 6</p>", "3 < 5 & 7 > 6"),
        ("<p>co<em>star</em></p>", "costar"),
        (
            '<p><a href="https://example.com">The artist</a> returns.</p>',
            "The artist returns.",
        ),
        ("<ul><li>First</li><li>Second</li></ul>", "First\nSecond"),
        (
            "<style>body {color:red}</style><p>Review<!-- hidden --> text."
            '<script>alert("hidden")</script></p>',
            "Review text.",
        ),
        ("<p>Unclosed <em>markup", "Unclosed markup"),
    ],
)
def test_description_text(raw, expected):
    assert description_text(raw) == expected


def test_plain_description_flac_roundtrip(tmp_path):
    resp = copy.deepcopy(BASE)
    resp["album"]["description"] = (
        '<p data-path-to-node="0">An <em>album</em> review.<br /><br />'
        "Another paragraph.</p><p>&copy; Reviewer/Qobuz</p>"
    )
    path = tmp_path / "description.flac"
    shutil.copy("tests/silence.flac", path)
    before_md5 = FLAC(path).info.md5_signature
    meta = metadata(resp)
    expected = "An album review.\n\nAnother paragraph.\n\n© Reviewer/Qobuz"
    assert meta.album.description == expected

    asyncio.run(tag_file(str(path), meta, None))

    audio = FLAC(path)
    assert audio["description"] == [expected]
    assert audio["producer"] == ["Trina Shoemaker"]
    assert audio.info.md5_signature == before_md5


@pytest.mark.parametrize(
    "value, expected",
    [
        ("2020", "2020"),
        ("2020-02", "2020-02"),
        ("2020-02-29", "2020-02-29"),
        ("2021-02-29", None),
        ("2020-13", None),
        ("", None),
        (None, None),
    ],
)
def test_dates(value, expected):
    assert release_date(value) == expected


@pytest.mark.parametrize(
    "raw, release_type, compilation",
    [
        ("album", "album", None),
        ("boxset", "album", None),
        ("single", "single", None),
        ("epmini", "ep", None),
        ("compilation", "compilation", "1"),
        ("bestof", "compilation", "1"),
        ("unrecognized", None, None),
        (None, None, None),
    ],
)
def test_qobuz_release_type_and_compilation(raw, release_type, compilation):
    album = AlbumMetadata.from_qobuz(BASE["album"] | {"release_type": raw})
    assert album.releasetype == release_type
    assert album.compilation == compilation
    assert album.qobuz_release_type == raw


def test_qobuz_track_tags_omit_group_id_for_albums_and_playlists(tmp_path):
    track = metadata()
    path = tmp_path / "track.flac"
    shutil.copyfile("tests/silence.flac", path)
    audio = FLAC(path)
    audio["qobuz_group_id"] = "qobuz:album:legacy"
    audio.save()
    asyncio.run(tag_file(str(path), track, None, verify=True))
    assert "qobuz_group_id" not in FLAC(path)

    track.album.use_qobuz_playlist_album("A playlist")
    for container in Container:
        keys = {key.casefold() for key, _ in container.get_tag_pairs(track)}
        assert any(key.endswith("qobuz_album_id") for key in keys)
        assert not any(key.endswith("qobuz_group_id") for key in keys)


def test_recent_catalog_roles():
    assert contributor_credits(
        "John Coltrane, Soprano Saxophone - Benny Andersson, Mellotron - "
        "Neil Young, Harmony Vocals - Daniel Lanois, Duet Vocals - "
        "Tryggvi Tryggvason, BalanceEngineer"
    ) == {
        "performer": [
            "John Coltrane (Soprano Saxophone)",
            "Benny Andersson (Mellotron)",
            "Neil Young (Harmony Vocals)",
            "Daniel Lanois (Duet Vocals)",
        ],
        "engineer": ["Tryggvi Tryggvason"],
    }


def test_single_and_album_downloads_share_release_tags(tmp_path):
    resp = copy.deepcopy(BASE)
    resp["album"].update(
        composer={"name": "Album Composer"},
        release_type="bestof",
        release_date_download="2024-07-12",
        release_date_stream="2024-07-19",
        release_date_original="1977-09-01",
    )
    resp.update(
        release_date_download="2024-08-03",
        release_date_stream="2024-08-10",
        release_date_original="1977-10-01",
        performers="Track Composer, Composer",
    )
    album = AlbumMetadata.from_album_resp(
        resp["album"] | {"tracks": {"items": [resp]}}, "qobuz"
    )
    single = AlbumMetadata.from_track_resp(resp, "qobuz")
    track = TrackMetadata.from_qobuz(album, resp)
    single_track = TrackMetadata.from_qobuz(single, resp)
    assert Container.FLAC.get_tag_pairs(track) == Container.FLAC.get_tag_pairs(
        single_track
    )

    path = tmp_path / "reissue.flac"
    shutil.copy("tests/silence.flac", path)
    asyncio.run(tag_file(str(path), track, None, verify=True))
    audio = FLAC(path)
    assert audio["date"] == audio["releasedate"] == ["2024-07-12"]
    assert audio["year"] == ["2024"]
    assert audio["originaldate"] == ["1977-09-01"]
    assert audio["qobuz_track_releasedate"] == ["2024-08-03"]
    assert audio["qobuz_track_originaldate"] == ["1977-10-01"]
    assert audio["albumcomposer"] == ["Album Composer"]
    assert audio["composer"] == ["Track Composer"]
    assert audio["releasetype"] == ["compilation"]
    assert audio["qobuz_release_type"] == ["bestof"]
    assert audio["compilation"] == ["1"]
    assert audio["tracktotal"] == ["12"]

    excluded = {"releasedate", "releasetype", "compilation"}
    removed = {
        "RELEASEDATE",
        "RELEASETYPE",
        "COMPILATION",
        "TDRL",
        "TCMP",
        "cpil",
        "TXXX:MusicBrainz Album Type",
        "----:com.apple.iTunes:MusicBrainz Album Type",
    }
    for container in Container:
        tags = dict(container.get_tag_pairs(track, exclude=excluded))
        assert removed.isdisjoint(tags)
    mp4_without_date = dict(
        Container.AAC.get_tag_pairs(track, exclude={"date", "year"})
    )
    assert "©day" not in mp4_without_date
    assert "----:com.apple.iTunes:RELEASEDATE" not in mp4_without_date


def test_track_dates_are_only_tagged_when_valid_and_distinct():
    resp = copy.deepcopy(BASE)
    resp.update(
        release_date_download="2023-02-29",
        release_date_stream=resp["album"]["release_date_download"],
        release_date_original=None,
    )
    tags = dict(Container.FLAC.get_tag_pairs(metadata(resp)))
    assert "QOBUZ_TRACK_RELEASEDATE" not in tags
    assert "QOBUZ_TRACK_ORIGINALDATE" not in tags

    resp["release_date_stream"] = "2008-10-05"
    tags = dict(Container.FLAC.get_tag_pairs(metadata(resp)))
    assert tags["QOBUZ_TRACK_RELEASEDATE"] == "2008-10-05"


def test_playlist_keeps_album_composer_as_source_metadata(tmp_path):
    resp = copy.deepcopy(BASE)
    resp["album"]["composer"] = {"name": "Album Composer"}
    meta = metadata(resp)
    path = tmp_path / "playlist.flac"
    shutil.copyfile("tests/silence.flac", path)
    asyncio.run(tag_file(str(path), meta, None, verify=True))
    meta.album.use_qobuz_playlist_album("Playlist")
    asyncio.run(tag_file(str(path), meta, None, verify=True))
    audio = FLAC(path)
    assert "albumcomposer" not in audio
    assert audio["qobuz_source_albumcomposer"] == ["Album Composer"]


def test_original_date_is_only_a_fallback_for_legacy_date_tags():
    album = AlbumMetadata.from_qobuz(
        BASE["album"] | {"release_date_download": None, "release_date_stream": None}
    )
    assert album.releasedate is None
    assert album.date == album.originaldate == "2023-10-27"
    assert album.year == "2023"


@pytest.mark.parametrize(
    "title, version, expected",
    [
        ("Album", "Deluxe", "Album (Deluxe)"),
        ("Album (DELUXE)", "Deluxe", "Album (DELUXE)"),
        ("Album", None, "Album"),
    ],
)
def test_versions(title, version, expected):
    assert with_version(title, version) == expected


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("Jane, Composer, Lyricist", {"composer": ["Jane"], "lyricist": ["Jane"]}),
        (
            "Chaucey Hollis, Jr., Composer, Lyricist",
            {"composer": ["Chaucey Hollis, Jr."], "lyricist": ["Chaucey Hollis, Jr."]},
        ),
        (
            "Emilio Estefan, Jr., Composer - Bob, Sr., Writer",
            {"composer": ["Emilio Estefan, Jr."], "writer": ["Bob, Sr."]},
        ),
        ("Jane, Producer, UnrecognizedRole", {"producer": ["Jane"]}),
        ("Jane, Main Artist, Engineer", {"engineer": ["Jane"]}),
        ("Jane, MusicPublisher", {"publisher": ["Jane"]}),
        ("Copyright Control, MusicPublisher", {}),
        ("Copyright Control|  COPYRIGHT   CONTROL, MusicPublisher", {}),
        ("UNKNOWN PUBLISHER, MusicPublisher", {}),
        (
            "UNKNOWN PUBLISHER, MusicPublisher, Producer - Copyright Control Music, MusicPublisher",
            {
                "producer": ["UNKNOWN PUBLISHER"],
                "publisher": ["Copyright Control Music"],
            },
        ),
        (
            "Eamon Murray, Bodhrán, Backing Vocals, Composer, Lyricist - Brian Finnegan, Tin Whistle",
            {
                "composer": ["Eamon Murray"],
                "lyricist": ["Eamon Murray"],
                "performer": [
                    "Eamon Murray (Bodhrán)",
                    "Eamon Murray (Backing Vocals)",
                    "Brian Finnegan (Tin Whistle)",
                ],
            },
        ),
        (
            "Jane, MainArtist - Guest, FeaturedArtist",
            {"main": ["Jane"], "featured": ["Guest"]},
        ),
        ("Jane, Guitar", {"performer": ["Jane (Guitar)"]}),
        ("Jane, Live Recording Engineer", {"engineer": ["Jane"]}),
        ("Jane, Audio Restoration", {"engineer": ["Jane"]}),
        ("Jane, Turntables", {"performer": ["Jane (Turntables)"]}),
        (
            "Kronos Quartet, String Quartet",
            {"performer": ["Kronos Quartet (String Quartet)"]},
        ),
        (
            "Robert Hurwitz, ExecutiveProducer",
            {"executiveproducer": ["Robert Hurwitz"]},
        ),
        ("Mosty, Immersive Mix Engineer", {"mixer": ["Mosty"]}),
        ("Beat k Million, Immersive Masterer", {"engineer": ["Beat k Million"]}),
        (
            "Jane, Live Recording Engineer, Main Artist",
            {"engineer": ["Jane"]},
        ),
    ],
)
def test_credits(raw, expected):
    assert contributor_credits(raw) == expected


def test_anchored_comma_name():
    assert contributor_credits(
        "Earth, Wind & Fire, MainArtist", ["Earth, Wind & Fire"]
    ) == {"main": ["Earth, Wind & Fire"]}


def test_gain_validation():
    assert replaygain_tags(
        {
            "replaygain_track_gain": 0,
            "replaygain_track_peak": 0,
            "replaygain_album_gain": float("nan"),
            "replaygain_album_peak": True,
        }
    ) == {"replaygain_track_gain": "0.00 dB", "replaygain_track_peak": "0"}


def test_flac_roundtrip(tmp_path):
    path = tmp_path / "test.flac"
    shutil.copy("tests/silence.flac", path)
    FLAC(path).delete()
    meta = metadata()
    asyncio.run(tag_file(str(path), meta, None))
    tags = FLAC(path)
    assert tags["producer"] == ["Trina Shoemaker"]
    assert tags["composer"] == ["John Darnielle"]
    assert tags["lyricist"] == ["John Darnielle"]
    assert tags["artists"] == ["The Mountain Goats"]
    assert tags["albumartists"] == ["The Mountain Goats"]
    assert tags["barcode"] == ["0673855084121"]
    assert tags["qobuz_album_id"] == ["s72ps0jshvpwa"]
    assert tags["qobuz_track_id"] == ["216020864"]
    assert tags["replaygain_track_gain"] == ["-7.08 dB"]
    assert tags["replaygain_track_peak"] == ["0.936676"]
    assert tags["itunesadvisory"] == ["0"]
    assert tags["copyright"] == [BASE["copyright"]]


def test_exclude_roundtrip(tmp_path):
    path = tmp_path / "test.flac"
    shutil.copy("tests/silence.flac", path)
    FLAC(path).delete()
    asyncio.run(
        tag_file(
            str(path),
            metadata(),
            None,
            exclude=[
                "PRODUCER",
                "ReplayGain_Track_Gain",
                "artists",
                "COMPOSER",
                "description",
            ],
        )
    )
    tags = FLAC(path)
    assert not {
        "producer",
        "replaygain_track_gain",
        "artists",
        "composer",
        "description",
    } & set(tags.keys())
    assert tags["lyricist"] == ["John Darnielle"]


@pytest.mark.parametrize("warning, expected", [(True, "1"), (False, "0"), (None, None)])
def test_advisory(warning, expected):
    resp = copy.deepcopy(BASE)
    resp["parental_warning"] = warning
    resp.pop("isrc")
    meta = metadata(resp)
    assert meta.itunesadvisory == expected
    assert meta.info.explicit == (warning is True)
    assert meta.isrc is None


def test_qobuz_album_version_and_composer_placeholder():
    response = copy.deepcopy(BASE)
    raw_album = response["album"]
    raw_album.update(composer={"name": "Various Composers"}, version="Deluxe Edition")
    track = metadata(response)
    tags = dict(Container.FLAC.get_tag_pairs(track))
    assert "ALBUMCOMPOSER" not in tags
    assert tags["ALBUMVERSION"] == "Deluxe Edition"
    assert track.album.album.endswith("(Deluxe Edition)")
    raw_album["composer"]["name"] = "Named Composer"
    assert (
        dict(Container.FLAC.get_tag_pairs(metadata(response)))["ALBUMCOMPOSER"]
        == "Named Composer"
    )


@pytest.mark.parametrize(
    "raw",
    [
        "Jane, UnrecognizedRole, Producer",
        "Jane, Smith, Producer",
    ],
)
def test_ambiguous_name_boundary_is_not_guessed(raw):
    assert contributor_credits(raw, ["Jane"]) == {}


def test_shorter_anchor_does_not_truncate_name():
    assert contributor_credits("Jane Smith, Producer", ["Jane"]) == {
        "producer": ["Jane Smith"]
    }


@pytest.mark.parametrize(
    "credit, person",
    [
        ("Pete Rock for Mecca and The Soul Brother Productions, Inc.", "Pete Rock"),
        ("The Large Professor for Paul Sea Productions, Inc.", "The Large Professor"),
        ("Q-Tip for A Tribe Called Quest, Inc.", "Q-Tip"),
    ],
)
def test_illmatic_producer_affiliations(credit, person):
    raw = f"Nas, Main Artist\r - {credit}, Producer\r - P. Phillips, Composer, Lyricist"
    assert contributor_credits(raw, artist_names=["Nas"]) == {
        "main": ["Nas"],
        "producer": [person],
        "composer": ["P. Phillips"],
        "lyricist": ["P. Phillips"],
    }


def test_affiliation_handling_requires_a_production_role():
    assert contributor_credits("Jane for Example Company, Inc., MainArtist") == {}


def test_line_break_delimits_a_credit_after_a_roleless_entry():
    raw = "A.Z.\r - Anthony Cruz, Composer, Lyricist"
    assert contributor_credits(raw) == {
        "composer": ["Anthony Cruz"],
        "lyricist": ["Anthony Cruz"],
    }
    assert contributor_credits(raw.replace("\r", "")) == {}


def test_inline_credit_list_recovers_roles_after_roleless_entries():
    raw = (
        "Lauryn Hill, MainArtist - Earl Robinson - Andrea Simmons - "
        "Norman Gimble, Composer, Lyricist - Eddie Stockley - "
        "Charles Fox, Composer, Lyricist - N/A - Spoken Words, Lyricist - "
        "Unknown Band - Last Word, FeaturedArtist - "
        "Tara Watkins - Comissioner Gordon, Mixing Engineer, Recording Engineer"
    )
    assert contributor_credits(raw) == {
        "main": ["Lauryn Hill"],
        "composer": ["Norman Gimble", "Charles Fox"],
        "lyricist": ["Norman Gimble", "Charles Fox"],
        "mixer": ["Comissioner Gordon"],
        "engineer": ["Comissioner Gordon"],
    }


def test_verified_extended_credits_are_written_to_flac(tmp_path):
    resp = copy.deepcopy(BASE)
    resp["composer"] = {"name": "Spoken Word"}
    resp["performers"] = (
        "Dietrich Fischer-Dieskau, MainArtist, BaritoneVocalist - Bennie Maupin, Bass Clarinet - "
        "Alla Rakha, Tabla - DJ Boy Wonder, Scratches - Domenico Oliva, Librettist - "
        "Bob Beldon, Re-Issue Producer - Joe Black, CompilationProducer - "
        "Bob Ludwig, Digital Masterer - Richard Bock, Produced & Engineered by - "
        "Copyright Control, MusicPublisher - Example Music, MusicPublisher - "
        "UNKNOWN PUBLISHER, MusicPublisher - "
        "Unknown, Producer - N/A, Lyricist"
    )
    path = tmp_path / "credits.flac"
    shutil.copyfile("tests/silence.flac", path)
    FLAC(path).delete()
    asyncio.run(tag_file(str(path), metadata(resp), None, verify=True))
    tags = FLAC(path)
    assert "Dietrich Fischer-Dieskau" not in tags.get("artists", [])
    assert tags["performer"] == [
        "Dietrich Fischer-Dieskau (BaritoneVocalist)",
        "Bennie Maupin (Bass Clarinet)",
        "Alla Rakha (Tabla)",
        "DJ Boy Wonder (Scratches)",
    ]
    assert tags["librettist"] == ["Domenico Oliva"]
    assert tags["producer"] == ["Bob Beldon", "Joe Black", "Richard Bock"]
    assert tags["publisher"] == ["Example Music"]
    assert tags["reissueproducer"] == ["Bob Beldon"]
    assert tags["compilationproducer"] == ["Joe Black"]
    assert tags["engineer"] == ["Bob Ludwig", "Richard Bock"]
    assert tags["masteringengineer"] == ["Bob Ludwig"]
    assert "composer" not in tags and "lyricist" not in tags


def test_conductor_after_leading_ensembles_is_restored():
    raw = (
        "Wiener Singverein - Chicago Symphony Orchestra - Sir Georg Solti, Conductor - "
        "Gustav Mahler, Composer"
    )
    assert contributor_credits(raw) == {
        "conductor": ["Sir Georg Solti"],
        "composer": ["Gustav Mahler"],
    }
    assert contributor_credits("Unknown - Stage - Name, Conductor") == {}


def test_new_role_boundary_preserves_display_artist_selection():
    assert contributor_credits(
        "Yuja Wang, Piano, MainArtist - Cécile Lartigau, OndesMartenot, MainArtist",
        ["Yuja Wang", "Cécile Lartigau"],
        artist_names=["Yuja Wang", "Cécile Lartigau"],
    ) == {
        "main": ["Yuja Wang"],
        "performer": ["Yuja Wang (Piano)", "Cécile Lartigau (OndesMartenot)"],
    }


def test_structured_featured_precedence():
    assert structured_artists(
        [
            {"name": "Lead", "roles": ["main-artist"]},
            {"name": "Guest", "roles": ["main-artist", "featured-artist"]},
        ]
    ) == (["Lead"], ["Guest"])


def test_track_featured_precedence_across_sources():
    resp = copy.deepcopy(BASE)
    resp["performer"] = {"name": "Lead"}
    resp["artists"] = [
        {"name": "Lead", "roles": ["main-artist"]},
        {"name": "Guest", "roles": ["main-artist"]},
    ]
    resp["performers"] = "Lead, MainArtist - Guest, Main Artist, FeaturedArtist"
    assert metadata(resp).artist == "Lead feat. Guest"


@pytest.mark.parametrize(
    "entries",
    [
        [
            {"name": "Guest", "roles": ["main-artist"]},
            {"name": "Guest", "roles": ["featured-artist"]},
        ],
        [
            {"name": "Beyonce", "roles": ["main-artist"]},
            {"name": "Beyoncé", "roles": ["featured-artist"]},
        ],
    ],
)
def test_featured_precedence_across_structured_entries(entries):
    main, featured = structured_artists(entries)
    assert main == []
    assert featured == [entries[-1]["name"]]


def test_all_explicit_featured_credits_are_retained():
    resp = copy.deepcopy(BASE)
    resp["performer"] = {"name": "Lead"}
    resp["artists"] = [
        {"name": "Lead", "roles": ["main-artist"]},
        {"name": "First Guest", "roles": ["featured-artist"]},
    ]
    resp["performers"] = "Lead, MainArtist - Second Guest, FeaturedArtist"
    meta = metadata(resp)
    assert meta.artist == "Lead feat. First Guest, Second Guest"
    assert meta.artists == ["Lead", "First Guest", "Second Guest"]


def test_album_featured_precedence():
    resp = copy.deepcopy(BASE["album"])
    resp["artists"] = [
        {"name": "Lead", "roles": ["main-artist"]},
        {"name": "Guest", "roles": ["main-artist", "featured-artist"]},
    ]
    album = AlbumMetadata.from_qobuz(resp)
    assert album.albumartist == "Lead feat. Guest"
    assert album.albumartists == ["Lead", "Guest"]


def test_known_name_preserves_supported_credit_with_unknown_role():
    assert contributor_credits(
        "Smith, Jane, Producer, UnrecognizedRole", ["Smith, Jane"]
    ) == {"producer": ["Smith, Jane"]}


def test_electronic_instruments_retain_the_rest_of_each_credit():
    raw = (
        "Florian Schneider, Electronics, MixingEngineer, Producer, Writer - "
        "Karl Bartos, Electronic Drums, Writer - "
        "Ralf Hutter, Orchestron Keyboards, Engineer, Producer, Writer"
    )
    assert contributor_credits(raw) == {
        "performer": [
            "Florian Schneider (Electronics)",
            "Karl Bartos (Electronic Drums)",
            "Ralf Hutter (Orchestron Keyboards)",
        ],
        "mixer": ["Florian Schneider"],
        "engineer": ["Ralf Hutter"],
        "producer": ["Florian Schneider", "Ralf Hutter"],
        "writer": ["Florian Schneider", "Karl Bartos", "Ralf Hutter"],
    }


def test_album_primary_spelling_does_not_duplicate_featured_artist():
    resp = copy.deepcopy(BASE["album"])
    resp["artist"] = {"name": "Beyonce"}
    resp["artists"] = [{"name": "Beyoncé", "roles": ["featured-artist"]}]
    album = AlbumMetadata.from_qobuz(resp)
    assert album.albumartist == "Beyoncé"
    assert album.albumartists == ["Beyoncé"]


@pytest.fixture
def bill_evans_release():
    resp = copy.deepcopy(BASE)
    artist = {"id": 34625, "name": "Bill Evans Trio"}
    resp["album"].update(
        title="Waltz for Debby",
        artist=artist,
        artists=[{"id": 27183, "name": "Bill Evans", "roles": ["main-artist"]}],
        tracks={"items": [{"performer": artist}]},
    )
    resp["performer"] = artist
    resp["performers"] = "Bill Evans Trio, MainArtist - Orrin Keepnews, Producer"
    return resp


def test_corroborated_group_is_the_album_credit(bill_evans_release, tmp_path):
    meta = metadata(bill_evans_release)
    assert meta.album.albumartist == "Bill Evans Trio"
    assert meta.album.albumartists == ["Bill Evans Trio"]
    assert meta.album.format_folder_path("{albumartist}") == "Bill Evans Trio"

    path = tmp_path / "test.flac"
    shutil.copy("tests/silence.flac", path)
    asyncio.run(tag_file(str(path), meta, None))
    audio = FLAC(path)
    assert audio["albumartist"] == ["Bill Evans Trio"]
    assert audio["albumartists"] == ["Bill Evans Trio"]


def test_single_track_can_corroborate_the_group_credit(bill_evans_release):
    del bill_evans_release["album"]["tracks"]
    album = AlbumMetadata.from_track_resp(bill_evans_release, "qobuz")
    assert album.albumartist == "Bill Evans Trio"
    assert album.albumartists == ["Bill Evans Trio"]


def test_structured_member_can_still_corroborate_track_credits(bill_evans_release):
    bill_evans_release["performers"] = "Bill Evans, Main Artist, Piano"
    meta = metadata(bill_evans_release)
    assert meta.album.albumartists == ["Bill Evans Trio"]
    assert meta.artists == ["Bill Evans"]
    assert meta.credits["performer"] == ["Bill Evans (Piano)"]


def test_group_credit_requires_matching_track_performer(bill_evans_release):
    resp = bill_evans_release["album"]
    resp["tracks"]["items"][0]["performer"] = {"id": 42, "name": "Bill Evans Trio"}
    assert AlbumMetadata.from_qobuz(resp).albumartist == "Bill Evans"


def test_group_display_does_not_replace_multiple_main_artists(bill_evans_release):
    resp = bill_evans_release["album"]
    resp["artists"].append({"name": "Scott LaFaro", "roles": ["main-artist"]})
    album = AlbumMetadata.from_qobuz(resp)
    assert album.albumartist == "Bill Evans, Scott LaFaro"
    assert album.albumartists == ["Bill Evans", "Scott LaFaro"]


def test_cineroute_folder_placeholders():
    resp = json.loads((Path(__file__).parent / "qobuz_album_resp.json").read_text())
    album = AlbumMetadata.from_qobuz(resp)
    assert album.format_folder_path("{album} [{format}]") == album.format_folder_path(
        "{title} [{container}]"
    )
    assert album.format_folder_path("{id}") == album.info.id
