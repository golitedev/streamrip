import asyncio
import json
import logging
import os
import shutil
import sqlite3
import subprocess
from functools import wraps
from pathlib import Path
from typing import Any

import aiofiles
import aiohttp
import click
from click_help_colors import HelpColorsGroup  # type: ignore
from mutagen import MutagenError
from rich.logging import RichHandler
from rich.markdown import Markdown
from rich.prompt import Confirm
from rich.traceback import install

from .. import __version__, db
from ..config import DEFAULT_CONFIG_PATH, Config, OutdatedConfigError, set_user_defaults
from ..console import console
from ..exceptions import NonStreamableError
from ..media.album import plan_album_folder_rename
from ..media.booklet import download_booklets, missing_booklets
from ..metadata.backfill import (
    apply_backfill,
    check_rename_destination,
    optional_file_version,
    plan_sidecar_backfill,
    prepare_backfill,
    read_backfill_folder,
)
from ..metadata.qobuz_archive import FILENAME as QOBUZ_METADATA_FILENAME
from ..utils.ssl_utils import get_aiohttp_connector_kwargs
from .backfill_batch import apply_recursive_plan, save_recursive_plan
from .main import Main


def coro(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        return asyncio.run(f(*args, **kwargs))

    return wrapper


@click.group(
    cls=HelpColorsGroup,
    help_headers_color="yellow",
    help_options_color="green",
)
@click.version_option(version=__version__)
@click.option(
    "--config-path",
    default=DEFAULT_CONFIG_PATH,
    help="Path to the configuration file",
    type=click.Path(readable=True, writable=True),
)
@click.option(
    "-f",
    "--folder",
    help="The folder to download items into.",
    type=click.Path(file_okay=False, dir_okay=True),
)
@click.option(
    "-ndb",
    "--no-db",
    help="Download items even if they have been logged in the database",
    default=False,
    is_flag=True,
)
@click.option(
    "-q",
    "--quality",
    help="The maximum quality allowed to download",
    type=click.IntRange(min=0, max=4),
)
@click.option(
    "-c",
    "--codec",
    help="Convert the downloaded files to an audio codec (ALAC, FLAC, MP3, AAC, or OGG)",
)
@click.option(
    "--no-progress",
    help="Do not show progress bars",
    is_flag=True,
    default=False,
)
@click.option(
    "--no-ssl-verify",
    help="Disable SSL certificate verification (use if you encounter SSL errors)",
    is_flag=True,
    default=False,
)
@click.option(
    "-v",
    "--verbose",
    help="Enable verbose output (debug mode)",
    is_flag=True,
)
@click.pass_context
def rip(
    ctx, config_path, folder, no_db, quality, codec, no_progress, no_ssl_verify, verbose
):
    """Streamrip: the all in one music downloader."""
    global logger
    logging.basicConfig(
        level="INFO",
        format="%(message)s",
        datefmt="[%X]",
        handlers=[RichHandler()],
    )
    logger = logging.getLogger("streamrip")
    if verbose:
        install(
            console=console,
            suppress=[
                click,
            ],
            show_locals=True,
            locals_hide_sunder=False,
        )
        logger.setLevel(logging.DEBUG)
        logger.debug("Showing all debug logs")
    else:
        install(console=console, suppress=[click, asyncio], max_frames=1)
        logger.setLevel(logging.INFO)

    if not os.path.isfile(config_path):
        console.print(
            f"No file found at [bold cyan]{config_path}[/bold cyan], creating default config.",
        )
        set_user_defaults(config_path)

    # pass to subcommands
    ctx.ensure_object(dict)
    ctx.obj["config_path"] = config_path

    try:
        c = Config(config_path)
    except OutdatedConfigError as e:
        console.print(e)
        console.print("Auto-updating config file...")
        Config.update_file(config_path)
        c = Config(config_path)
    except Exception as e:
        console.print(
            f"Error loading config from [bold cyan]{config_path}[/bold cyan]: {e}\n"
            "Try running [bold]rip config reset[/bold]",
        )
        ctx.obj["config"] = None
        return

    # set session config values to command line args
    if no_db:
        c.session.database.downloads_enabled = False
    if folder is not None:
        c.session.downloads.folder = folder

    if quality is not None:
        c.session.qobuz.quality = quality
        c.session.tidal.quality = quality
        c.session.deezer.quality = quality
        c.session.soundcloud.quality = quality

    if codec is not None:
        c.session.conversion.enabled = True
        assert codec.upper() in ("ALAC", "FLAC", "OGG", "MP3", "AAC")
        c.session.conversion.codec = codec.upper()

    if no_progress:
        c.session.cli.progress_bars = False

    if no_ssl_verify:
        c.session.downloads.verify_ssl = False

    ctx.obj["config"] = c


@rip.command()
@click.argument("urls", nargs=-1, required=True)
@click.pass_context
@coro
async def url(ctx, urls):
    """Download content from URLs."""
    if ctx.obj["config"] is None:
        return

    try:
        with ctx.obj["config"] as cfg:
            cfg: Config
            updates = cfg.session.misc.check_for_updates
            if updates:
                # Run in background
                version_coro = asyncio.create_task(
                    latest_streamrip_version(
                        verify_ssl=cfg.session.downloads.verify_ssl
                    )
                )
            else:
                version_coro = None

            async with Main(cfg) as main:
                await main.add_all(urls)
                await main.resolve()
                failed = await main.rip()

            if version_coro is not None:
                latest_version, notes = await version_coro
                if latest_version != __version__:
                    console.print(
                        f"\n[green]A new version of streamrip [cyan]v{latest_version}[/cyan]"
                        " is available! Run [white][bold]pip3 install streamrip --upgrade[/bold][/white]"
                        " to update.[/green]\n"
                    )

                    console.print(Markdown(notes))
            if failed:
                raise click.ClickException(
                    f"{failed} download item(s) failed or were incomplete"
                )

    except aiohttp.ClientConnectorCertificateError as e:
        from ..utils.ssl_utils import print_ssl_error_help

        console.print(f"[red]SSL Certificate verification error: {e}[/red]")
        print_ssl_error_help()


@rip.command()
@click.argument(
    "path",
    required=True,
    type=click.Path(exists=True, readable=True, file_okay=True, dir_okay=False),
)
@click.pass_context
@coro
async def file(ctx, path):
    """Download content from URLs in a file.

    Example usage:

        rip file urls.txt
    """
    try:
        with ctx.obj["config"] as cfg:
            async with Main(cfg) as main:
                async with aiofiles.open(path, "r") as f:
                    content = await f.read()
                    try:
                        items: Any = json.loads(content)
                        loaded = True
                    except json.JSONDecodeError:
                        items = content.split()
                        loaded = False
                if loaded:
                    console.print(
                        f"Detected json file. Loading [yellow]{len(items)}[/yellow] items"
                    )
                    await main.add_all_by_id(
                        [(i["source"], i["media_type"], i["id"]) for i in items]
                    )
                else:
                    s = set(items)
                    if len(s) < len(items):
                        console.print(
                            f"Found [orange]{len(items)-len(s)}[/orange] repeated URLs!"
                        )
                        items = list(s)
                    console.print(
                        f"Detected list of urls. Loading [yellow]{len(items)}[/yellow] items"
                    )
                    await main.add_all(items)

                await main.resolve()
                if await main.rip():
                    raise click.ClickException(
                        "One or more download items failed or were incomplete"
                    )
    except aiohttp.ClientConnectorCertificateError as e:
        from ..utils.ssl_utils import print_ssl_error_help

        console.print(f"[red]SSL Certificate verification error: {e}[/red]")
        print_ssl_error_help()


@rip.group()
def config():
    """Manage configuration files."""


@config.command("open")
@click.option("-v", "--vim", help="Open in (Neo)Vim", is_flag=True)
@click.pass_context
def config_open(ctx, vim):
    """Open the config file in a text editor."""
    config_path = ctx.obj["config_path"]

    console.print(f"Opening file at [bold cyan]{config_path}")
    if vim:
        if shutil.which("nvim") is not None:
            subprocess.run(["nvim", config_path])
        elif shutil.which("vim") is not None:
            subprocess.run(["vim", config_path])
        else:
            logger.error("Could not find nvim or vim. Using default launcher.")
            click.launch(config_path)
    else:
        click.launch(config_path)


@config.command("reset")
@click.option("-y", "--yes", help="Don't ask for confirmation.", is_flag=True)
@click.pass_context
def config_reset(ctx, yes):
    """Reset the config file."""
    config_path = ctx.obj["config_path"]
    if not yes:
        if not Confirm.ask(
            f"Are you sure you want to reset the config file at {config_path}?",
        ):
            console.print("[green]Reset aborted")
            return

    set_user_defaults(config_path)
    console.print(f"Reset the config file at [bold cyan]{config_path}!")


@config.command("path")
@click.pass_context
def config_path(ctx):
    """Display the path of the config file."""
    config_path = ctx.obj["config_path"]
    console.print(f"Config path: [bold cyan]'{config_path}'")


@rip.group()
def database():
    """View and modify the downloads and failed downloads databases."""


@database.command("browse")
@click.argument("table")
@click.pass_context
def database_browse(ctx, table):
    """Browse the contents of a table.

    Available tables:

        * Downloads

        * Failed
    """
    from rich.table import Table

    cfg: Config = ctx.obj["config"]

    if table.lower() == "downloads":
        downloads = db.Downloads(cfg.session.database.downloads_path)
        t = Table(title="Downloads database")
        t.add_column("Row")
        t.add_column("ID")
        for i, row in enumerate(downloads.all()):
            t.add_row(f"{i:02}", *row)
        console.print(t)

    elif table.lower() == "failed":
        failed = db.Failed(cfg.session.database.failed_downloads_path)
        t = Table(title="Failed downloads database")
        t.add_column("Source")
        t.add_column("Media Type")
        t.add_column("ID")
        for i, row in enumerate(failed.all()):
            t.add_row(f"{i:02}", *row)
        console.print(t)

    else:
        console.print(
            f"[red]Invalid database[/red] [bold]{table}[/bold]. [red]Choose[/red] [bold]downloads "
            "[red]or[/red] failed[/bold].",
        )


@rip.command()
@click.option(
    "-f",
    "--first",
    help="Automatically download the first search result without showing the menu.",
    is_flag=True,
)
@click.option(
    "-o",
    "--output-file",
    help="Write search results to a file instead of showing interactive menu.",
    type=click.Path(writable=True),
)
@click.option(
    "-n",
    "--num-results",
    help="Maximum number of search results to show",
    default=100,
    type=click.IntRange(min=1),
)
@click.argument("source", required=True)
@click.argument("media-type", required=True)
@click.argument("query", required=True)
@click.pass_context
@coro
async def search(ctx, first, output_file, num_results, source, media_type, query):
    """Search for content using a specific source.

    Example:

        rip search qobuz album 'rumours'
    """
    if first and output_file:
        console.print("Cannot choose --first and --output-file!")
        return
    with ctx.obj["config"] as cfg:
        async with Main(cfg) as main:
            if first:
                await main.search_take_first(source, media_type, query)
            elif output_file:
                await main.search_output_file(
                    source, media_type, query, output_file, num_results
                )
            else:
                await main.search_interactive(source, media_type, query)
            await main.resolve()
            if await main.rip():
                raise click.ClickException(
                    "One or more download items failed or were incomplete"
                )


@rip.command()
@click.option("-s", "--source", help="The source to search tracks on.")
@click.option(
    "-fs",
    "--fallback-source",
    help="The source to search tracks on if no results were found with the main source.",
)
@click.argument("url", required=True)
@click.pass_context
@coro
async def lastfm(ctx, source, fallback_source, url):
    """Download tracks from a last.fm playlist."""
    config = ctx.obj["config"]
    if source is not None:
        config.session.lastfm.source = source
    if fallback_source is not None:
        config.session.lastfm.fallback_source = fallback_source
    with config as cfg:
        async with Main(cfg) as main:
            await main.resolve_lastfm(url)
            if await main.rip():
                raise click.ClickException(
                    "One or more download items failed or were incomplete"
                )


@rip.command()
@click.argument("source")
@click.argument("media-type")
@click.argument("id")
@click.pass_context
@coro
async def id(ctx, source, media_type, id):
    """Download an item by ID."""
    with ctx.obj["config"] as cfg:
        async with Main(cfg) as main:
            await main.add_by_id(source, media_type, id)
            await main.resolve()
            if await main.rip():
                raise click.ClickException(
                    "One or more download items failed or were incomplete"
                )


@rip.command()
@click.argument("folder", type=click.Path(exists=True, file_okay=False, path_type=Path))
@click.option(
    "--apply/--dry-run",
    default=False,
    help="Apply the planned changes. Defaults to a dry run.",
)
@click.option(
    "--album-artists",
    is_flag=True,
    help="Also replace album artist tags with Qobuz credits.",
)
@click.option(
    "--rename-folder",
    is_flag=True,
    help="Use the configured folder template and refresh the album artist tags.",
)
@click.option(
    "--metadata-json",
    is_flag=True,
    help="Create or complete the Qobuz album metadata sidecar.",
)
@click.option(
    "--from-sidecar",
    is_flag=True,
    help="Fill empty FLAC tags from local qobuz-metadata.json files without network access.",
)
@click.option(
    "--booklets",
    is_flag=True,
    help="Download missing Qobuz PDF booklets.",
)
@click.option("--recursive", is_flag=True, help="Plan or apply backfill for a library.")
@click.option(
    "--limit",
    type=click.IntRange(min=1),
    help="Check at most this many albums per recursive dry run.",
)
@click.option(
    "--output-dir",
    type=click.Path(file_okay=False, path_type=Path),
    help="Store or read the recursive backfill plan and results here.",
)
@click.pass_context
@coro
async def backfill(
    ctx,
    folder,
    apply,
    album_artists,
    rename_folder,
    metadata_json,
    from_sidecar,
    booklets,
    recursive,
    limit,
    output_dir,
):
    """Refresh Qobuz tags for an album or a library of FLAC and MP3 albums."""
    config = ctx.obj["config"]
    if config is None:
        raise click.ClickException("Streamrip configuration could not be loaded")
    if recursive != (output_dir is not None):
        raise click.UsageError("--recursive and --output-dir must be used together.")
    if limit is not None and (not recursive or apply):
        raise click.UsageError("--limit is only for recursive dry runs.")
    if from_sidecar and any((album_artists, rename_folder, metadata_json, booklets)):
        raise click.UsageError("--from-sidecar only fills empty tags.")
    folder = await asyncio.to_thread(folder.resolve)
    try:
        if recursive:
            output_dir = await asyncio.to_thread(output_dir.resolve)
            if apply:
                if any(
                    (
                        album_artists,
                        rename_folder,
                        metadata_json,
                        booklets,
                        from_sidecar,
                    )
                ):
                    raise click.UsageError(
                        "Set backfill options when creating the recursive plan."
                    )
                await apply_recursive_plan(folder, output_dir, config)
            elif from_sidecar:
                await save_recursive_plan(
                    folder,
                    output_dir,
                    config,
                    None,
                    album_artists=False,
                    rename_folder=False,
                    metadata_json=False,
                    booklets=False,
                    limit=limit,
                    from_sidecar=True,
                )
            else:
                config.session.database.downloads_enabled = False
                config.session.database.failed_downloads_enabled = False
                with config as cfg:
                    async with Main(cfg) as main:
                        await save_recursive_plan(
                            folder,
                            output_dir,
                            config,
                            lambda: main.get_logged_in_client("qobuz"),
                            album_artists=album_artists,
                            rename_folder=rename_folder,
                            metadata_json=metadata_json,
                            booklets=booklets,
                            limit=limit,
                        )
            return
        album_id, files = await asyncio.to_thread(read_backfill_folder, folder)
        if from_sidecar:
            archive = folder / QOBUZ_METADATA_FILENAME
            version = await asyncio.to_thread(optional_file_version, archive)
            plan = await asyncio.to_thread(
                plan_sidecar_backfill,
                folder,
                album_id,
                files,
                exclude=config.session.metadata.exclude,
            )
            _show_backfill_changes(folder, album_id, files, plan.changes)
            if plan.missing_track_ids:
                click.echo(
                    f"Dedicated track metadata missing for {', '.join(plan.missing_track_ids)}."
                )
            if apply:
                if await asyncio.to_thread(optional_file_version, archive) != version:
                    raise ValueError(
                        f"Metadata sidecar changed since planning: {archive}"
                    )
                await asyncio.to_thread(apply_backfill, folder, files, plan.changes)
                click.echo(f"Updated {len(plan.changes)} tracks.")
            else:
                click.echo("Dry run. Use --apply to make these changes.")
            return
        database = config.session.database
        index_path = database.downloads_path if database.downloads_enabled else None
        database.downloads_enabled = False
        database.failed_downloads_enabled = False
        with config as cfg:
            async with Main(cfg) as main:
                client = await main.get_logged_in_client("qobuz")
                plan = await prepare_backfill(
                    client,
                    album_id,
                    files,
                    album_artists=album_artists or rename_folder,
                    metadata_folder=folder if metadata_json else None,
                )
                album, changes = plan.album, plan.changes
                target = None
                update_index = None
                if rename_folder:
                    root, target = await asyncio.to_thread(
                        plan_album_folder_rename,
                        folder,
                        album,
                        [file.path for file in files],
                        config,
                    )
                    await asyncio.to_thread(check_rename_destination, folder, target)
                    if target == folder:
                        click.echo(
                            "Album folder already matches the configured template."
                        )
                        target = None
                    else:
                        click.echo(f"Album folder  {folder} → {target}")
                        if index_path is not None:

                            def update_index():
                                if root is None and not os.path.isfile(index_path):
                                    return
                                db.Downloads(index_path).relocate_album_files(
                                    str(root) if root is not None else None,
                                    "qobuz",
                                    album_id,
                                    str(folder),
                                    str(target),
                                    {
                                        file.track_id: str(
                                            file.path.relative_to(folder)
                                        )
                                        for file in files
                                    },
                                )

                _show_backfill_changes(folder, album_id, files, changes)
                destination = target or folder
                archive = plan.metadata_to_save
                if archive is not None:
                    click.echo(
                        f"Save {destination / QOBUZ_METADATA_FILENAME} "
                        f"({len(archive.missing_track_ids)} missing track responses)."
                    )
                elif metadata_json:
                    click.echo(
                        f"{QOBUZ_METADATA_FILENAME} already contains all track responses."
                    )
                booklet_refs = (album.info.booklets or []) if booklets else []
                if booklets:
                    pending = await asyncio.to_thread(
                        missing_booklets, folder, booklet_refs
                    )
                    for path in pending:
                        click.echo(f"Download {destination / path.name}")
                    if not pending:
                        click.echo("No missing Qobuz booklets.")
                if apply:
                    await asyncio.to_thread(
                        apply_backfill,
                        folder,
                        files,
                        changes,
                        rename_to=target,
                        update_index=update_index,
                    )
                    click.echo(f"Updated {len(changes)} tracks.")
                    if target is not None:
                        click.echo(f"Moved album to {target}")
                    if archive is not None:
                        await asyncio.to_thread(archive.load_existing, destination)
                        await archive.fetch_missing(client)
                        await asyncio.to_thread(archive.save, destination)
                        click.echo(f"Saved {destination / QOBUZ_METADATA_FILENAME}")
                        if archive.missing_track_ids:
                            click.echo(
                                f"Track metadata unavailable for {', '.join(archive.missing_track_ids)}."
                            )
                    if booklet_refs:
                        saved = await download_booklets(
                            str(destination),
                            booklet_refs,
                            config.session.downloads.verify_ssl,
                        )
                        for path in saved:
                            click.echo(f"Saved {path}")
                else:
                    click.echo("Dry run. Use --apply to make these changes.")
    except (
        OSError,
        ValueError,
        RuntimeError,
        sqlite3.Error,
        MutagenError,
        NonStreamableError,
    ) as error:
        raise click.ClickException(str(error)) from error


def _show_backfill_changes(folder, album_id, files, changes):
    click.echo(
        f"Qobuz release {album_id}. {len(changes)} of {len(files)} tracks need updates."
    )
    for change in changes:
        for key, value in change.tags.items():
            old = json.dumps(change.file.tags.get(key), ensure_ascii=False)
            new = json.dumps(value, ensure_ascii=False)
            click.echo(
                f"{change.file.path.relative_to(folder)}  {key.upper()}  {old} → {new}"
            )


async def latest_streamrip_version(verify_ssl: bool = True) -> tuple[str, str | None]:
    """Get the latest streamrip version from PyPI and release notes from GitHub.

    Args:
        verify_ssl: Whether to verify SSL certificates

    Returns:
        A tuple of (version, release_notes)
    """
    # Create connector with appropriate SSL settings
    connector_kwargs = get_aiohttp_connector_kwargs(verify_ssl=verify_ssl)
    connector = aiohttp.TCPConnector(**connector_kwargs)

    async with aiohttp.ClientSession(connector=connector) as s:
        async with s.get("https://pypi.org/pypi/streamrip/json") as resp:
            data = await resp.json()
        version = data["info"]["version"]

        if version == __version__:
            return version, None

        async with s.get(
            "https://api.github.com/repos/nathom/streamrip/releases/latest"
        ) as resp:
            json = await resp.json()
        notes = json["body"]
    return version, notes


if __name__ == "__main__":
    rip()
