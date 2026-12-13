"""
Module which contains the web server related function
Flask routes/classes etc.
"""

import argparse
import asyncio
import logging
import mimetypes
import os
import re
import threading
import time
from argparse import Namespace
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeoutError
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set

from spotdl.download.downloader import Downloader
from spotdl.download.progress_handler import ClientSongDownload, ProgressHandler
from spotdl.types.options import DownloaderOptions, WebOptions
from spotdl.types.song import Song
from spotdl.utils.arguments import create_parser
from spotdl.utils.config import (
    DOWNLOADER_OPTIONS,
    create_settings_type,
    get_spotdl_path,
)
from spotdl.utils.search import get_simple_songs

__all__ = [
    "WEB_EDITABLE_SETTINGS",
    "Client",
    "get_client",
    "run_with_timeout",
    "ApplicationState",
    "app_state",
    "fix_mime_types",
    "validate_setting",
    "get_settings_changes",
]

logger = logging.getLogger(__name__)

# Settings that clients are allowed to view and change through the web UI.
# Anything else (executable paths, extra yt-dlp/ffmpeg arguments, file paths,
# proxies, ...) can only be set by whoever started the server, because a
# client able to change them could run commands or touch arbitrary files.
WEB_EDITABLE_SETTINGS = {
    "audio_providers",
    "lyrics_providers",
    "genius_token",
    "search_query",
    "filter_results",
    "album_type",
    "only_verified_results",
    "threads",
    "bitrate",
    "format",
    "preload",
    "overwrite",
    "restrict",
    "print_errors",
    "sponsor_block",
    "playlist_numbering",
    "playlist_retain_track_cover",
    "scan_for_songs",
    "fetch_albums",
    "id3_separator",
    "ytm_data",
    "add_unavailable",
    "generate_lrc",
    "force_update_metadata",
    "sync_without_deleting",
    "max_filename_length",
    "detect_formats",
    "redownload",
    "skip_album_art",
    "ignore_albums",
    "skip_explicit",
    "create_skip_file",
    "respect_skip_file",
    "sync_remove_lrc",
}

CLIENT_ID_REGEX = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

# Seconds a client can be idle before it is forgotten
CLIENT_TIMEOUT = 60 * 60

# Spotify can hang, give up after this many seconds and show an error
SEARCH_TIMEOUT = 60
RESOLVE_TIMEOUT = 600

# Runs Spotify calls that might hang, so the caller can stop waiting
spotify_calls = ThreadPoolExecutor()

# Inclusive (min, max) bounds for integer settings, None means unbounded
INT_SETTING_BOUNDS = {
    "threads": (1, 64),
    "max_filename_length": (1, None),
}


def validate_setting(key: str, value: Any, action: argparse.Action) -> Optional[str]:
    """
    Validate a setting value against its command line argument definition.

    ### Arguments
    - key: The setting name.
    - value: The new value.
    - action: The argparse action that defines the setting.

    ### Returns
    - returns an error message, or None if the value is valid.
    """

    if action.choices is not None:
        values = value if action.nargs == "*" else [value]
        if not isinstance(values, list):
            return f"{key} must be a list"

        invalid = [item for item in values if str(item) not in action.choices]
        if invalid:
            return f"Invalid value for {key}: {invalid}"

    if key in INT_SETTING_BOUNDS:
        minimum, maximum = INT_SETTING_BOUNDS[key]
        if not isinstance(value, int) or isinstance(value, bool):
            return f"{key} must be an integer"

        if value < minimum:
            return f"{key} must be at least {minimum}"

        if maximum is not None and value > maximum:
            return f"{key} must be at most {maximum}"

    return None


def get_settings_changes(current: DownloaderOptions, settings: Any) -> Dict[str, Any]:
    """
    Get the setting changes a client is allowed to make.

    ### Arguments
    - current: The client's current settings.
    - settings: The settings sent by the client.

    ### Returns
    - returns the changed settings that are allowed and valid.

    ### Errors
    - ValueError: if the settings aren't a dictionary, or a changed setting
    has an invalid value.
    """

    if not isinstance(settings, dict):
        raise ValueError("Settings must be an object")

    actions = {
        action.dest: action
        for action in create_parser()._actions  # pylint: disable=protected-access
    }

    changes = {}
    for key, value in settings.items():
        # The web UI sends back every setting it received, so unchanged values
        # (including ones it isn't allowed to change) are expected and skipped
        if value is None or value == current.get(key):
            continue

        if key not in WEB_EDITABLE_SETTINGS:
            logger.warning(
                "Ignoring setting that can't be changed from the web UI: %s", key
            )
            continue

        error = validate_setting(key, value, actions[key])
        if error is not None:
            raise ValueError(error)

        changes[key] = value

    return changes


class Client:
    """
    Holds the client's state.
    """

    def __init__(self, client_id: str):
        """
        Initialize the client.

        ### Arguments
        - client_id: The client's ID.
        """

        self.client_id = client_id
        self.downloader_settings = DownloaderOptions(
            **create_settings_type(
                Namespace(config=False),
                dict(app_state.downloader_settings),
                DOWNLOADER_OPTIONS,
            )  # type: ignore
        )

        # The client's queue, kept when the downloader is re-created
        self.songs: Dict[str, ClientSongDownload] = {}

        # Links being resolved into songs, with their status, and the songs
        # already queued, so the same song is never downloaded twice
        self.resolving: Dict[str, str] = {}
        self.queued: Set[str] = set()
        self.lock = threading.Lock()
        self.last_seen = time.monotonic()

        self.downloader = self.create_downloader()

    def create_downloader(self) -> Downloader:
        """
        Create a downloader using the client's settings.

        ### Returns
        - returns the downloader.
        """

        downloader = Downloader(settings=self.downloader_settings, loop=app_state.loop)

        # Use the server's output setting, clients can't choose where files go
        if not app_state.web_settings.get("web_use_output_dir", False):
            downloader.settings["output"] = str(self.output_dir.absolute())
        else:
            downloader.settings["output"] = app_state.downloader_settings["output"]

        downloader.progress_handler = ProgressHandler(simple_tui=True, web_ui=True)
        downloader.progress_handler.progress_tracker.songs = self.songs

        return downloader

    def enqueue(self, links: List[str]):
        """
        Download the songs of the given links in the background.
        Links and songs that are already queued are skipped.

        ### Arguments
        - links: Song, album, playlist or artist links.
        """

        # Only Spotify links, the resolver also reads local files and searches
        links = [link for link in links if validate_search_term(link)]
        with self.lock:
            links = [link for link in links if link not in self.resolving]
            for link in links:
                self.resolving[link] = "Resolving"

        if links:
            threading.Thread(target=self.download, args=(links,), daemon=True).start()

    def download(self, links: List[str]):
        """
        Resolve links into songs and queue their downloads.

        ### Arguments
        - links: Song, album, playlist or artist links.
        """

        for link in links:
            try:
                songs = run_with_timeout(
                    get_simple_songs, [link], timeout=RESOLVE_TIMEOUT
                )
            except Exception as exception:  # pylint: disable=broad-exception-caught
                logger.error("Could not resolve %s: %s", link, exception)
                self.resolving[link] = "Error: could not load this link"
                continue

            with self.lock:
                new_songs = {s.url: s for s in songs if s.url not in self.queued}
                self.queued.update(new_songs)
                for url, song in new_songs.items():
                    self.songs[url] = ClientSongDownload(song, 0, "Queued")
                self.resolving.pop(link, None)

            for song in new_songs.values():
                asyncio.run_coroutine_threadsafe(
                    self.download_song(song), app_state.loop
                )

    async def download_song(self, song: Song):
        """
        Download a song and keep its path, also when the file already existed.

        ### Arguments
        - song: The song to download.
        """

        # Songs from albums and playlists start without all their metadata,
        # the downloader returns the complete song
        song, path = await self.downloader.pool_download(song)
        if song.url in self.songs:
            self.songs[song.url].song = song
            if path is not None:
                self.songs[song.url].path = str(path)

    @property
    def active(self) -> bool:
        """
        Whether links are being resolved or songs are being downloaded.
        """

        return any(status == "Resolving" for status in self.resolving.values()) or any(
            song.progress < 100 and song.message != "Error"
            for song in self.songs.values()
        )

    @property
    def output_dir(self) -> Path:
        """
        The directory the client's downloads are saved in.

        ### Returns
        - returns the directory.
        """

        if not app_state.web_settings.get("web_use_output_dir", False):
            return get_spotdl_path() / f"web/sessions/{self.client_id}"

        # Use the static part of the server's output template, if it ends
        # partway through a file name, use the directory that file would be in
        output_prefix = app_state.downloader_settings["output"].split("{", 1)[0]
        if output_prefix.endswith(("/", os.sep)):
            return Path(output_prefix)

        return Path(output_prefix).parent

    def update_settings(self, settings: Any) -> DownloaderOptions:
        """
        Apply the settings sent by the client and re-initialize the downloader.
        Only settings in WEB_EDITABLE_SETTINGS can be changed, changes to other
        settings are ignored.

        ### Arguments
        - settings: The settings sent by the client.

        ### Returns
        - returns the new settings.

        ### Errors
        - ValueError: if a changed setting has an invalid value.
        """

        changes = get_settings_changes(self.downloader_settings, settings)

        new_settings = DownloaderOptions(
            **{**self.downloader_settings, **changes}  # type: ignore
        )

        logger.info("Applying settings for client %s: %s", self.client_id, changes)

        self.downloader_settings = new_settings
        self.downloader = self.create_downloader()

        return new_settings


def run_with_timeout(func: Callable, *args: Any, timeout: float) -> Any:
    """
    Run a function and wait for its result, at most `timeout` seconds.

    ### Arguments
    - func: The function to run.
    - args: The function's arguments.
    - timeout: The number of seconds to wait.

    ### Returns
    - returns the function's result.

    ### Errors
    - TimeoutError: if the function takes longer, it keeps running in the background.
    """

    try:
        return spotify_calls.submit(func, *args).result(timeout=timeout)
    except FuturesTimeoutError as exception:
        raise TimeoutError(
            f"no answer from Spotify in {timeout} seconds"
        ) from exception


def get_client(client_id: str) -> Client:
    """
    Get a client, create it if it doesn't exist yet.

    ### Arguments
    - client_id: The client's ID.

    ### Returns
    - returns the client's state.

    ### Errors
    - ValueError: if the client ID isn't valid.
    """

    # Client ids are used in session directory names, so keep them path-safe
    if not CLIENT_ID_REGEX.match(client_id):
        raise ValueError("Invalid client_id.")

    # Forget clients that have been idle for a long time, so they don't
    # keep their downloader in memory until the server stops
    now = time.monotonic()
    for other_id, other in list(app_state.clients.items()):
        if now - other.last_seen > CLIENT_TIMEOUT and not other.active:
            del app_state.clients[other_id]

    if client_id not in app_state.clients:
        app_state.clients[client_id] = Client(client_id)

    client = app_state.clients[client_id]
    client.last_seen = now

    return client


class ApplicationState:
    """
    Class that holds the application state.
    """

    loop: asyncio.AbstractEventLoop
    web_settings: WebOptions
    downloader_settings: DownloaderOptions
    clients: Dict[str, Client] = {}
    logger: logging.Logger


app_state: ApplicationState = ApplicationState()


def fix_mime_types():
    """Fix incorrect entries in the `mimetypes` registry.
    On Windows, the Python standard library's `mimetypes` reads in
    mappings from file extension to MIME type from the Windows
    registry. Other applications can and do write incorrect values
    to this registry, which causes `mimetypes.guess_type` to return
    incorrect values, which causes spotDL to fail to render on
    the frontend.
    This method hard-codes the correct mappings for certain MIME
    types that are known to be either used by TensorBoard or
    problematic in general.
    """

    # Known to be problematic when Visual Studio is installed:
    # https://github.com/tensorflow/tensorboard/issues/3120
    # https://github.com/spotDL/spotify-downloader/issues/1540
    mimetypes.add_type("application/javascript", ".js")

    # Not known to be problematic, but used by spotDL:
    mimetypes.add_type("text/css", ".css")
    mimetypes.add_type("image/svg+xml", ".svg")
    mimetypes.add_type("text/html", ".html")


def validate_search_term(search_term: str) -> bool:
    """
    Check if the search term is one or more Spotify links, separated by spaces.

    ### Arguments
    - search_term: The search term to validate.

    ### Returns
    - True if the search term is valid, False otherwise.
    """
    search_term = re.sub(r"\/intl-\w+\/", "/", search_term)

    return search_term != "" and all(
        re.match(r"https?://open\.spotify\.com/(track|album|playlist|artist)/", link)
        for link in search_term.split()
    )
