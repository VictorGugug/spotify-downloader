"""
Module which contains the web UI pages and the API.
"""

import argparse
import asyncio
import re
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

from flask import (
    Blueprint,
    abort,
    g,
    jsonify,
    redirect,
    render_template,
    request,
    send_file,
)

from spotdl._version import __version__
from spotdl.download.downloader import AUDIO_PROVIDERS, LYRICS_PROVIDERS
from spotdl.types.album import Album
from spotdl.types.artist import Artist
from spotdl.types.playlist import Playlist
from spotdl.types.song import Song
from spotdl.utils.arguments import create_parser
from spotdl.utils.ffmpeg import FFMPEG_FORMATS
from spotdl.utils.github import RateLimitError, get_latest_version, get_status
from spotdl.utils.web import (
    SEARCH_TIMEOUT,
    WEB_EDITABLE_SETTINGS,
    Client,
    app_state,
    get_client,
    run_with_timeout,
    validate_search_term,
)

__all__ = ["router"]

router = Blueprint("routes", __name__)


def current_client() -> Client:
    """
    Get the client of the request, create it if needed. API calls name it
    with the `client_id` query parameter, the web UI keeps it in a cookie.

    ### Returns
    - returns the client's state.
    """

    if "client" not in g:
        client_id = request.args.get("client_id", request.cookies.get("client_id"))
        try:
            g.client = get_client(uuid.uuid4().hex if client_id is None else client_id)
        except ValueError as exception:
            abort(400, str(exception))

    return g.client


@router.after_request
def save_client(response):
    """
    Keep the client ID in a cookie, so the web UI uses the same client.
    """

    # Ids from the query string are only for API calls, a link with one
    # must not change the client a browser uses
    if (
        "client" in g
        and "client_id" not in request.args
        and request.cookies.get("client_id") != g.client.client_id
    ):
        response.set_cookie(
            "client_id", g.client.client_id, httponly=True, samesite="Lax"
        )

    return response


def from_this_site() -> bool:
    """
    Whether the request comes from the web UI's own pages or an address the
    user typed, not from another website. Browsers say it in Sec-Fetch-Site,
    scripts that don't send it are allowed.
    """

    return request.headers.get("Sec-Fetch-Site", "none") in ("same-origin", "none")


@router.before_request
def block_other_sites():
    """
    Ignore downloads and changes that another website asks the browser for.
    """

    if request.method == "POST" and not from_this_site():
        abort(403)


@router.errorhandler(400)
@router.errorhandler(500)
def handle_error(error):
    """
    Send errors as JSON.
    """

    return jsonify(detail=error.description), error.code


def search_songs(search_term: str) -> List[Dict[str, Any]]:
    """
    Search Spotify for songs.

    ### Arguments
    - search_term: The search term.

    ### Returns
    - returns the details the search results show for each song. Getting the
    full metadata of every result would take a few requests per song.
    """

    if not search_term.strip():
        return []

    songs = []
    for track in Song.search(search_term).get("tracks", {}).get("items", []):
        images = track["album"]["images"]
        songs.append(
            {
                "name": track["name"],
                "artists": [artist["name"] for artist in track["artists"]],
                "album_name": track["album"]["name"],
                "cover_url": (
                    max(images, key=lambda image: image["width"])["url"]
                    if images
                    else None
                ),
                "explicit": track["explicit"],
                "url": f"https://open.spotify.com/track/{track['id']}",
            }
        )

    return songs


def download_song(client: Client, url: str) -> Optional[Path]:
    """
    Download a song for a client.

    ### Arguments
    - client: The client's state.
    - url: The song's url.

    ### Returns
    - returns the path of the downloaded file, or None if the download failed.
    """

    song = Song.from_url(url)
    app_state.logger.info("Downloading song: %s", song.display_name)

    # Downloads run on the app's event loop, so they keep going
    # even if the browser leaves the page
    _, path = asyncio.run_coroutine_threadsafe(
        client.downloader.pool_download(song), app_state.loop
    ).result()

    if path is None:
        app_state.logger.error("Failure downloading %s", song.display_name)

    return path


# PAGES


@router.get("/")
def home():
    """
    Show the home page.
    """

    # Make the client now, so the page's requests all use the same cookie
    current_client()

    return render_template("home.html.j2")


@router.get("/search")
def search():
    """
    Show the search page, the results are loaded by `/client/search`.
    """

    search_term = request.args.get("q", "").strip()
    if validate_search_term(search_term) and from_this_site():
        current_client().enqueue(search_term.split())
        return redirect("/downloads")

    current_client()

    return render_template("search.html.j2", search_term=search_term)


@router.get("/downloads")
def downloads():
    """
    Show the downloads page, the queue is loaded by `/client/downloads`.
    """

    current_client()

    return render_template("downloads.html.j2")


# WEB UI ACTIONS


@router.get("/client/status")
def client_status():
    """
    Get the number of songs in the client's queue.
    """

    return str(len(current_client().songs))


@router.get("/client/search")
def client_search():
    """
    Search for songs.
    """

    try:
        songs = run_with_timeout(
            search_songs, request.args.get("q", ""), timeout=SEARCH_TIMEOUT
        )
    except Exception as exception:  # pylint: disable=broad-exception-caught
        app_state.logger.error("Search failed: %s", exception)
        return render_template("search-list.html.j2", songs=[], error=exception)

    return render_template("search-list.html.j2", songs=songs)


@router.post("/client/download")
def client_download():
    """
    Add a song to the client's queue.
    """

    current_client().enqueue([request.form.get("url", "")])

    return "", 204


@router.get("/client/downloads")
def client_downloads():
    """
    Show the client's queue.
    """

    client = current_client()

    return render_template(
        "download-list.html.j2",
        downloads=client.songs.values(),
        resolving=client.resolving,
        active=client.active,
    )


@router.route("/client/settings", methods=["GET", "POST"])
def client_settings():
    """
    Show the settings form, or save the settings sent with it.
    """

    saved = None
    if request.method == "POST":
        try:
            current_client().update_settings(
                {
                    "audio_providers": request.form.getlist("audio_providers"),
                    "lyrics_providers": request.form.getlist("lyrics_providers"),
                    "format": request.form.get("format"),
                }
            )
            saved = True
        except ValueError as exception:
            app_state.logger.warning("Invalid settings, not saved: %s", exception)
            saved = False

    return render_template(
        "settings-content.html.j2",
        settings=current_client().downloader_settings,
        saved=saved,
        AUDIO_PROVIDERS=AUDIO_PROVIDERS,
        LYRICS_PROVIDERS=LYRICS_PROVIDERS,
        FORMATS=FFMPEG_FORMATS.keys(),
    )


# API


@router.get("/api/connect")
def connect_endpoint():
    """
    Create a client, named with the `client_id` query parameter.
    """

    current_client()

    return jsonify(None)


@router.get("/api/url")
def songs_from_url():
    """
    Get the songs of a song, playlist, artist or album url (`url` query parameter).
    """

    url = request.args.get("url", "")
    if "playlist" in url:
        urls = Playlist.from_url(url).urls
    elif "album" in url:
        urls = Album.from_url(url).urls
    elif "artist" in url:
        urls = Artist.from_url(url).urls
    else:
        urls = [url]

    return jsonify([Song.from_url(song_url).json for song_url in urls])


@router.get("/api/version")
def version():
    """
    Get the current version.
    """

    return jsonify(__version__)


@router.get("/api/songs/search")
def query_search():
    """
    Search for songs (`query` query parameter).
    """

    return jsonify(search_songs(request.args.get("query", "")))


@router.post("/api/download/url")
def download_url():
    """
    Download a song (`url` query parameter), returns the file path.
    """

    try:
        path = download_song(current_client(), request.args.get("url", ""))
    except Exception as exception:  # pylint: disable=broad-exception-caught
        app_state.logger.error("Error downloading! %s", exception)
        abort(500, f"Error downloading: {exception}")

    if path is None:
        abort(500, "Error downloading.")

    return jsonify(str(path.absolute()))


@router.get("/api/download/file")
def download_file():
    """
    Send a downloaded file (`file` query parameter) as attachment.
    """

    expected_dir = current_client().output_dir

    # Resolve both paths so ".." segments and symlinks can't escape the directory
    file_path = Path(request.args.get("file", "")).resolve()
    if (file_path.suffix[1:] not in FFMPEG_FORMATS) or (
        not file_path.is_relative_to(expected_dir.resolve())
    ):
        abort(400, "Invalid download path.")

    return send_file(file_path, as_attachment=True)


@router.get("/api/settings")
def get_settings():
    """
    Get the client's settings.
    """

    return jsonify(current_client().downloader_settings)


@router.post("/api/settings/update")
def update_settings():
    """
    Update the client's settings (JSON body), returns the new settings.
    """

    try:
        settings = current_client().update_settings(request.get_json(silent=True))
    except ValueError as exception:
        abort(400, str(exception))

    return jsonify(settings)


def version_numbers(text: str) -> List[int]:
    """
    Get the numbers of a version, so "4.10.0" compares as newer than "4.9.0".

    ### Arguments
    - text: The version, like "v4.6.0".

    ### Returns
    - returns the numbers in the version.
    """

    return [int(number) for number in re.findall(r"\d+", text)]


@router.get("/api/check_update")
def check_update():
    """
    Check if there is a newer version.
    """

    try:
        _, ahead, _ = get_status(__version__, "master")
        return jsonify(ahead > 0)
    except RuntimeError:
        return jsonify(
            version_numbers(get_latest_version()) > version_numbers(__version__)
        )
    except RateLimitError:
        return jsonify(False)


@router.get("/api/options_model")
def get_options():
    """
    Get the settings the web UI can change, with their type, choices and default.
    """

    options = {}
    for action in create_parser()._actions:  # pylint: disable=protected-access
        if action.dest not in WEB_EDITABLE_SETTINGS:
            continue

        type_name = ""
        if action.type is not None:
            type_name = getattr(action.type, "__objclass__", action.type).__name__
        if isinstance(action, argparse._StoreConstAction):  # pylint: disable=W0212
            type_name = "bool"
        if action.choices is not None and action.nargs == "*":
            type_name = "list"

        options[action.dest] = {
            "type": type_name,
            "choices": list(action.choices) if action.choices else None,
            "default": app_state.downloader_settings.get(action.dest, None),
            "help": action.help,
        }

    return jsonify(options)
