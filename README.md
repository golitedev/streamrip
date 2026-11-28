![streamrip logo](https://github.com/nathom/streamrip/blob/dev/demo/logo.svg?raw=true)

[![Downloads](https://pepy.tech/badge/streamrip)](https://pepy.tech/project/streamrip)
[![Code style: black](https://img.shields.io/badge/code%20style-black-000000.svg)](https://github.com/python/black)

A scriptable stream downloader for Qobuz, Tidal, Deezer and SoundCloud.

![downloading an album](https://github.com/nathom/streamrip/blob/dev/demo/download_album.png?raw=true)

## Features

- Fast, concurrent downloads powered by `aiohttp`
- Downloads tracks, albums, playlists, discographies, and labels from Qobuz, Tidal, Deezer, and SoundCloud
- Supports downloads of Spotify and Apple Music playlists through [last.fm](https://www.last.fm)
- Automatically converts files to a preferred format
- Has a database that stores the downloaded tracks' IDs so that repeats are avoided
- Concurrency and rate limiting
- Interactive search for all sources
- Highly customizable through the config file
- Integration with `youtube-dl`

### Qobuz metadata in this checkout

Qobuz FLAC downloads retain the album's edition/version in `ALBUM` and the folder
name, without appending a version that is already present. Track versions and
classical work title prefixes are retained as well.

The FLAC writer also embeds these fields when Qobuz supplies them:

- `LABEL` and `BARCODE` (from `upc`, retaining leading zeros).
- `ARTISTS` and `ALBUMARTISTS` as separate Vorbis values, while `ARTIST` and
  `ALBUMARTIST` contain display credits. Explicit main/featured roles determine
  the display credit, including `feat.` where applicable. When the release
  display names an ensemble that includes its sole structured main artist and a
  track names the same ensemble as its performer, `ALBUMARTIST` keeps the ensemble
  name and `ALBUMARTISTS` keeps the structured credit. Producers, composers
  and other contributors are not promoted to performing artists. Qobuz's broad
  legacy `Main Artist` entries require corroboration from structured artist
  fields, because those entries can include studio staff. Explicit
  featured credits take precedence over a broad main-artist role, including
  across structured and free-text credits. Explicit featured names from both
  sources are retained.
- Individual values for `COMPOSER`, `LYRICIST`, `WRITER`, `PRODUCER`,
  `EXECUTIVEPRODUCER`, `ARRANGER`,
  `CONDUCTOR`, `REMIXER`, `MIXER`, `ENGINEER`, `DIRECTOR` and `PERFORMER`, where
  contributor roles can be interpreted reliably. Instruments/vocal roles are included in
  `PERFORMER` values. Names are not split on commas; ambiguous free-text credits
  are omitted rather than guessed and can be inspected with debug logging.
  Supplied structured names establish boundaries and preserve capitalization and
  diacritics; matching a shorter name prefix is not enough to truncate a name.
  String/horn arrangers and orchestrators use `ARRANGER`; mastering and assistant
  engineering credits use `ENGINEER`. Studio musicians, instruments and programming
  use `PERFORMER`. These credits do not add people to `ARTISTS` or `ALBUMARTISTS`.
  At a recognized name/role boundary, an unsupported role no longer discards the
  same person's supported credits. Producer credits with explicit company
  affiliations keep the producer's name in the tag and log the full credit at
  debug level. Partly understood free-text artist credits
  still require corroboration from structured artist names.
  Publishers, administrative roles and ambiguous comma-containing names are not
  forced into unrelated tags; unresolved credits/roles are logged at debug level.
  In particular, a music publisher is not substituted for the record `LABEL`.
- `GENRE` from Qobuz's primary `genre.name`, preserving the upstream fix for
  French genres. The `genres_list` hierarchy can be French and is not used,
  including as a fallback when the primary name is absent. A name such as
  `Hip-Hop/Rap` is retained as one genre. The writer still supports multiple values.
- `ORIGINALDATE` from `release_date_original`. `DATE` uses Qobuz's
  `release_date_download`, then `release_date_stream`, then `release_date`, with
  the original date as a fallback. Dates reflect the supplied catalog data;
  a remaster year is not inferred from an edition title. `YEAR` follows `DATE`.
- `WORK`, separately from the existing work prefix in `TITLE`.
- `COPYRIGHT` uses the supplied track copyright, falling back to the album
  copyright when the track has none. Copyright symbols are normalized as before.
- `REPLAYGAIN_TRACK_GAIN` and `REPLAYGAIN_TRACK_PEAK` from Qobuz's `audio_info`,
  with gain expressed in dB and peak as a linear value. Only supplied finite
  numeric values are copied, including valid zero values. Album gain/peak tags
  are copied only if supplied; no album values are calculated or guessed, and
  the audio is not normalized or re-encoded.
- `ITUNESADVISORY=1` for an explicit track and `0` when Qobuz supplies a false
  parental warning. A missing flag is omitted; false does not establish an edited
  clean version (`2`). The track's explicit flag also drives filename formatting.
- `QOBUZ_ALBUM_ID` and `QOBUZ_TRACK_ID` as custom source identifiers. The album ID
  is the public `id` used in the Qobuz album URL, not the separate numeric
  `qobuz_id`. The `{id}` album folder placeholder uses this public ID too.

Existing ISRC support is retained, and a missing ISRC no longer prevents tagging
a Qobuz track. Streamrip writes Qobuz tags to FLAC and Ogg comments, native MP3 and
MP4 fields where available, and custom fields for the remaining MP3 and MP4 tags.
The existing `metadata.exclude` setting is now honored during tagging, including
the added artist, contributor and ReplayGain fields. Exclusion names are case
insensitive (for example, `description` or `REPLAYGAIN_TRACK_GAIN`). Exclusion
prevents writing a field; it does not delete pre-existing tags from an input file.

Field names follow the [MusicBrainz Picard Vorbis mappings](https://picard-docs.musicbrainz.org/en/latest/appendices/tag_mapping.html),
apart from the explicitly named Qobuz custom IDs and the iTunes advisory convention.

With `download_booklets = true` under `[qobuz]`, PDF booklets are saved in the
album folder as `booklet.pdf`, `booklet-2.pdf`, and so on. Existing booklets are
kept, and booklet download errors are logged without failing the album's audio.

Set `save_metadata_json = true` under `[qobuz]` to save `qobuz-metadata.json`
in the final album folder. It contains the complete catalog album response under
`album` and the dedicated catalog track responses under `tracks`, keyed by Qobuz
track ID. It preserves raw credits and fields beyond the FLAC tags. The
top-level `qobuz_group_id` is derived from the Qobuz release ID. Credentials and
signed URLs are excluded. The option defaults to `false`.

The sidecar reuses the catalog calls made during a fresh album download. On a
rerun, it keeps previously saved track responses and looks up reused tracks
whose dedicated response is missing. Any track IDs without a dedicated response
are listed under `missing_track_ids`.

## Qobuz lyrics

Qobuz lyrics are optional and disabled by default. Configure them under `[qobuz]`
in Streamrip's `config.toml`:

```toml
[qobuz]
download_lyrics = true
lyrics_mode = "sidecar"   # "sidecar", "embedded", or "both"
lyrics_synced = true      # prefer timestamps; false requests plain-text output
lyrics_synced_only = false # true skips untimed lyrics and always uses LRC text
lyrics_overwrite = false  # preserve existing sidecar files
```

This applies to Qobuz albums, singles, and playlists. Streamrip requests the
original-language lyrics directly from Qobuz's signed `track/lyricsUrl` endpoint,
then reads the lyrics document. It does not use an external lyrics provider.
Availability depends on the track. Unavailable lyrics, network errors, and sidecar
write errors are logged or skipped without failing the audio download.

- **Sidecar:** saves UTF-8 lyrics beside the final audio file, with the same stem.
  Timestamped lyrics use `.lrc`; plain text uses `.txt`. For example,
  `01 - Song.flac` gets `01 - Song.lrc`. Word-synced documents are reduced to
  line timestamps. Untimed verse separators remain in plain text; lines without
  timestamps cannot be represented in LRC.
- **Embedded:** writes the selected plain or LRC text to the normal lyrics tag
  (`LYRICS` for FLAC, `USLT` for MP3, or the MP4 lyrics field). This does not create
  a binary ID3 `SYLT` frame.
- **Both:** embeds lyrics and saves the matching sidecar.

With `lyrics_synced = true`, tracks without usable timestamps fall back to plain
text. Setting `lyrics_synced = false` produces plain text even when Qobuz supplies
timings. To add **only LRC sidecars**, use:

```toml
[qobuz]
download_lyrics = true
lyrics_mode = "sidecar"
lyrics_synced_only = true
lyrics_overwrite = false
```

`lyrics_synced_only = true` skips lyrics without usable timestamps, creates no
plain-text fallback, and overrides `lyrics_synced` to use LRC text. It works with
`embedded` and `both` too: untimed lyrics are neither embedded nor saved. Its
default is `false`, preserving the plain-text fallback described above.

`metadata.exclude = ["lyrics"]` suppresses both fetching and output.
Existing sidecars are preserved unless `lyrics_overwrite = true`; disabling lyrics
does not delete existing tags or files. These settings do not change the existing
lyrics behavior of other providers, and do not backfill already downloaded tracks.

When used inside CineRoute, these options can be passed through its
`music.streamrip.qobuz` YAML configuration. CineRoute must be rebuilt from this
Streamrip revision or a newer `dev` revision before that deployment gains the
feature.

## Qobuz FLAC integrity

Qobuz FLAC downloads are decoded and verified before tagging, conversion, or
being marked downloaded. Missing STREAMINFO MD5 checksums are calculated from
the decoded PCM and written into the existing 16-byte field. Audio frames are
not re-encoded. Nonzero checksums are verified and never overwritten. Decoding
errors, length mismatches, and durations more than three seconds away from the
supplied catalog duration fail the attempt. A track is recorded as downloaded
after transfer, validation, and tagging succeed.

Install the `flac` command-line tool separately (for example, `apt install flac`
on Ubuntu). In the `[qobuz]` config section, `verify_flac = true` enables this
step and `flac_validation_timeout = 1800` limits each validation to 30 minutes.
Existing configs use these defaults without migration. Set `verify_flac = false`
to disable validation and checksum repair. MP3 downloads and other services are
unaffected by this Qobuz-specific validation setting.

Validation is cancellable and reports decoder errors. The checksum records the
audio received; it is not a checksum obtained from Qobuz's original master.

## Qobuz quality fallback

Streamrip retries a transient Qobuz URL lookup, transfer, or FLAC validation
failure at the requested quality. Each attempt requests a fresh download URL.
To allow other lossless qualities after that retry fails, set `quality_fallback`
under `[qobuz]`:

```toml
[qobuz]
quality = 3
quality_fallback = "lower"
```

- `"disabled"` is the default and keeps both attempts at the requested quality.
- `"lower"` tries each lower FLAC quality in order, down to quality 2.
- `"higher"` tries each higher FLAC quality in order, up to quality 4. It can
  exceed the quality selected in the config or with `--quality`.

Each alternate quality gets one attempt. MP3 downloads retry at the requested
quality. Audio logs show the requested quality, the rendition Qobuz returned,
and the downloaded audio properties. Streamrip verifies the fallback FLAC when
`verify_flac` is enabled.

Set `allow_mp3_fallback = true` under `[qobuz]` to try Qobuz quality 1 after
retriable failures exhaust the configured lossless attempts. This defaults to
`false`. A successful fallback is saved as a native `.mp3` even when conversion
is enabled. This option requires `ffmpeg` to verify the decoded duration before
publishing a fallback. Album folder templates with a format field can show
`Mixed` when some tracks use MP3 and others use FLAC.

Qobuz album reruns check the release ID and existing audio files before choosing
a destination. With `verify_flac` enabled, reused FLACs are decoded once per
unchanged file. A failed check triggers a staged replacement. A rerun downloads
missing tracks and can finalize an album using the audio already on disk. If
Qobuz tracks share a filename, Streamrip adds a track ID suffix to avoid a
collision. An incomplete album reports its missing track IDs and
the CLI exits with an error after processing the request. Folder templates that
include format or quality describe the final output after conversion.

Streamrip converts and tags audio in a temporary directory beside the destination.
It reads back converted tags before publishing the file and records a successful
download after publication. When playlist numbering is enabled, tracks use the
playlist's positions and total. The original Qobuz release ID remains available
in the tags.

With `set_playlist_to_album` enabled, Qobuz playlist tracks share a Various
Artists album credit. The original release dates, types, and album credits are
stored in `QOBUZ_SOURCE_*` tags.

Qobuz box sets use the standard album release type. `QOBUZ_RELEASE_TYPE` retains
the source value, including `boxset`, on individual files.
Qobuz edition names also appear in `ALBUMVERSION` when supplied. Music publisher
credits use `PUBLISHER`, which can be omitted through the metadata exclude list.
Publisher placeholders such as `Copyright Control` and `Unknown Publisher` are
omitted from tags. The raw credits remain in the Qobuz metadata sidecar.

### Backfill Qobuz album tags

Use `rip backfill "/path/to/album"` to preview updates for one complete Qobuz
album containing FLAC or MP3, including disc subfolders. Streamrip matches each file to the release by
its stored Qobuz album and track IDs. Add `--apply` to update `RELEASEDATE`,
`RELEASETYPE`, `QOBUZ_RELEASE_TYPE`, `COMPILATION`, and missing track ReplayGain
tags. Backfill also removes the legacy `QOBUZ_GROUP_ID` audio tag. Add
`--album-artists` to also replace the album artist tags with Qobuz
credits.

Add `--rename-folder` to preview a new folder path using the configured album
template and the audio quality of the files on disk. This option also refreshes
the album artist tags. With `--apply`, Streamrip moves the whole folder,
including artwork, booklets, and sidecars, and updates the download index when
enabled. An occupied destination stops the operation. For a nested folder
template, the album must be inside the configured Qobuz download root. Use the
global `--folder` option to select a different library root.

Use `--metadata-json` to create or complete `qobuz-metadata.json`. It uses saved
track responses from the album's existing sidecar and requests only missing ones.
Existing sidecars also gain the derived `qobuz_group_id`.
Use `--booklets` to save missing PDFs included with the release. A dry run lists
the proposed files, and `--apply` saves them in the final album folder.

For a library, use a dedicated directory to save the recursive dry run.

```bash
rip backfill "/path/to/library" --recursive --output-dir "/path/to/backfill-run" --limit 100
rip backfill "/path/to/library" --recursive --output-dir "/path/to/backfill-run" --apply
```

Repeat the dry-run command to process the next batch. Use the same library,
output directory, and planning flags. You can change `--limit` or omit it to
finish the scan in one run. Streamrip checkpoints each completed album in
`backfill-progress.sqlite3` so it can resume after an interruption. It reuses
records for unchanged albums, checks changed albums again, and retries catalog
failures once on a later run. Failed checks and retries count toward the limit.

When the scan is complete, Streamrip saves the proposed changes and the files
they were based on in `backfill-plan.jsonl`. Apply uses that file without logging
in or fetching catalog metadata again. If requested, PDF downloads happen using
the saved public links. Apply skips albums whose files changed after planning and
records the results in `backfill-results.jsonl`. Rerun the apply command to resume
and skip already completed albums. Use a new output directory to create another
preview.

Use `--from-sidecar` during a dry run (or for a single album) to fill empty
FLAC tags from the local `qobuz-metadata.json` without logging in or contacting
Qobuz. Existing tags are kept, including lyrics and curated dates and artist
credits. The plan lists tracks missing a dedicated response. For those tracks,
Streamrip can use embedded album data to fill empty tags but skips contributor
credits. For a recursive run, use a separate output directory and apply the
saved plan with the regular `--apply` command. Sidecar mode fills tags on
existing FLAC files; album moves and booklet downloads use the regular mode.

Streamrip stages and verifies the changed files before replacing them. It checks
that their encoded audio is identical and verifies FLAC metadata blocks other
than Vorbis comments and padding. Other tags, covers, and lyric sidecars are
preserved. Rescan your music server after updating an album. Album resume warns
when reused and newly downloaded tracks have different release tags.

## Installation

First, ensure [Python](https://www.python.org/downloads/) (version 3.10 or greater) and [pip](https://pip.pypa.io/en/stable/installing/) are installed. Then install `ffmpeg`. You may choose not to install this, but some functionality will be limited.

```bash
pip3 install streamrip --upgrade
```

If you run into issues, try installing directly from the `dev` branch:

```bash
pip3 install git+https://github.com/nathom/streamrip.git@dev
```

When you type

```bash
rip
```

it should show the main help page. If you have no idea what these mean, or are having other issues installing, check out the [detailed installation instructions](https://github.com/nathom/streamrip/wiki#detailed-installation-instructions).

For Arch Linux users, an AUR package exists. Make sure to install required packages from the AUR before using `makepkg` or use an AUR helper to automatically resolve them.
```
git clone https://aur.archlinux.org/streamrip.git
cd streamrip
makepkg -si
```
 or
 ```
paru -S streamrip
```

Alternatively, for users of Homebrew, you can install streamrip through brew.
```
brew install streamrip
```

### Docker

Pushes to `dev` build and publish the Linux AMD64 CLI image to GitHub Container
Registry. The `dev` tag follows the branch. Use `sha-<full commit hash>` to pin a
specific build.

```bash
docker pull ghcr.io/golitedev/streamrip:dev
docker run --rm ghcr.io/golitedev/streamrip:dev --version
```

To upgrade an existing Docker install, pull the new tag and point your launcher
at it. Keep mounting your config, downloads, and backfill directory the same way.
If the GitHub package is private, sign in to GHCR with an account that can read it.

### Streamrip beta

If you want to get access to the latest and greatest features without waiting for a new release, install
from the `dev` branch with the following command

```bash
pip3 install git+https://github.com/nathom/streamrip.git@dev
```

## Example Usage

**For Tidal and Qobuz, you NEED a premium subscription.**

Download an album from Qobuz

```bash
rip url https://www.qobuz.com/us-en/album/rumours-fleetwood-mac/0603497941032
```

Download multiple albums from Qobuz

```bash
rip url https://www.qobuz.com/us-en/album/back-in-black-ac-dc/0886444889841 https://www.qobuz.com/us-en/album/blue-train-john-coltrane/0060253764852
```

Download the album and convert it to `mp3`

```bash
rip --codec mp3 url https://open.qobuz.com/album/0060253780968
```

To set the maximum quality, use the `--quality` option to `0, 1, 2, 3, 4`:

| Quality ID | Audio Quality         | Available Sources                            |
| ---------- | --------------------- | -------------------------------------------- |
| 0          | 128 kbps MP3 or AAC   | Deezer, Tidal, SoundCloud (most of the time) |
| 1          | 320 kbps MP3 or AAC   | Deezer, Tidal, Qobuz, SoundCloud (rarely)    |
| 2          | 16 bit, 44.1 kHz (CD) | Deezer, Tidal, Qobuz, SoundCloud (rarely)    |
| 3          | 24 bit, ≤ 96 kHz      | Tidal (MQA), Qobuz, SoundCloud (rarely)      |
| 4          | 24 bit, ≤ 192 kHz     | Qobuz                                        |

```bash
rip --quality 3 url https://tidal.com/browse/album/147569387
```

> Using `4` is generally a waste of space. It is impossible for humans to perceive the difference between sampling rates higher than 44.1 kHz. It may be useful if you're processing/slowing down the audio.

Search for playlists matching `rap` on Tidal

```bash
rip search tidal playlist 'rap'
```

![streamrip interactive search](https://github.com/nathom/streamrip/blob/dev/demo/playlist_search.png?raw=true)

Search for *Rumours* on Tidal, and download it

```bash
rip search tidal album 'fleetwood mac rumours'
```

Download a last.fm playlist using the lastfm command

```
rip lastfm https://www.last.fm/user/nathan3895/playlists/12126195
```

For more customization, see the config file

```
rip config open
```

If you're confused about anything, see the help pages. The main help pages can be accessed by typing `rip` by itself in the command line. The help pages for each command can be accessed with the `--help` flag. For example, to see the help page for the `url` command, type

```
rip url --help
```

![example_help_page.png](https://github.com/nathom/streamrip/blob/dev/demo/example_help_page.png?raw=true)

## Other information

For more in-depth information about `streamrip`, see the help pages and the [wiki](https://github.com/nathom/streamrip/wiki/).

## Contributions

All contributions are appreciated! You can help out the project by opening an issue
or by submitting code.

### Issues

If you're opening an issue **use the Feature Request or Bug Report templates properly**. This ensures
that I have all of the information necessary to debug the issue. If you do not follow the templates,
**I will silently close the issue** and you'll have to deal with it yourself.

### Code

If you're new to Git, follow these steps to open your first Pull Request (PR):

- Fork this repository
- Clone the new repository
- Commit your changes
- Open a pull request to the `dev` branch

Please document any functions or obscure lines of code.

### The Wiki

To help out `streamrip` users that may be having trouble, consider contributing some information to the wiki.
Nothing is too obvious and everything is appreciated.

## Acknowledgements

Thanks to Vitiko98, Sorrow446, and DashLt for their contributions to this project, and the previous projects that made this one possible.

`streamrip` was inspired by:

- [qobuz-dl](https://github.com/vitiko98/qobuz-dl)
- [Qo-DL Reborn](https://github.com/badumbass/Qo-DL-Reborn)
- [Tidal-Media-Downloader](https://github.com/yaronzz/Tidal-Media-Downloader)
- [scdl](https://github.com/flyingrub/scdl)

## Disclaimer

I will not be responsible for how **you** use `streamrip`. By using `streamrip`, you agree to the terms and conditions of the Qobuz, Tidal, and Deezer APIs.

## Sponsorship

Consider becoming a Github sponsor for me if you enjoy my open source software.
