import pytest

from spotdl.utils import web as web_utils
from spotdl.utils.arguments import create_parser
from spotdl.utils.config import DOWNLOADER_OPTIONS
from spotdl.utils.web import WEB_EDITABLE_SETTINGS, app_state


def download_file(http, path):
    return http.get("/client/file", query_string={"file": str(path)})


def test_editable_settings_are_valid_options():
    dests = {action.dest for action in create_parser()._actions}

    assert WEB_EDITABLE_SETTINGS <= dests
    assert WEB_EDITABLE_SETTINGS <= set(DOWNLOADER_OPTIONS)


@pytest.mark.parametrize(
    "key, value",
    [
        ("ffmpeg", "calc.exe"),
        ("yt_dlp_args", "--exec 'touch /tmp/pwned'"),
        ("ffmpeg_args", "-y /tmp/pwned"),
        ("output", "/etc/{title}.{output-ext}"),
        ("cookie_file", "/etc/passwd"),
        ("archive", "/tmp/archive.txt"),
        ("save_file", "/tmp/save.spotdl"),
        ("save_errors", "/tmp/errors.txt"),
        ("m3u", "/tmp/playlist.m3u"),
        ("proxy", "http://attacker:8080"),
        ("log_level", "DEBUG"),
    ],
)
def test_update_settings_ignores_restricted(client, key, value):
    original = client.downloader_settings[key]

    new_settings = client.update_settings({key: value})

    assert new_settings[key] == original
    assert client.downloader_settings[key] == original


def test_update_settings_applies_allowed(client):
    new_settings = client.update_settings(
        {"format": "flac", "threads": 2, "audio_providers": ["youtube"]}
    )

    assert new_settings["format"] == "flac"
    assert new_settings["threads"] == 2
    assert new_settings["audio_providers"] == ["youtube"]
    # The downloader is re-initialized with the new settings
    assert client.downloader.settings["format"] == "flac"


def test_update_settings_accepts_full_settings_round_trip(client):
    """Restricted settings that didn't change are accepted"""

    settings = dict(client.downloader_settings)
    settings["format"] = "opus"

    new_settings = client.update_settings(settings)

    assert new_settings["format"] == "opus"


@pytest.mark.parametrize(
    "key, value",
    [
        ("format", "exe"),
        ("bitrate", "999k"),
        ("audio_providers", ["youtube", "evil"]),
        ("lyrics_providers", "genius"),
        ("threads", 0),
        ("threads", 10000),
        ("max_filename_length", -1),
    ],
)
def test_update_settings_rejects_invalid_values(client, key, value):
    original = dict(client.downloader_settings)

    with pytest.raises(ValueError, match=key):
        client.update_settings({key: value})

    assert client.downloader_settings == original


@pytest.mark.parametrize("client_id", ["../../etc", "a/b", "a\\b", "", "x" * 65])
def test_invalid_client_id_is_rejected(http, client_id):
    http.set_cookie("client_id", client_id)

    response = http.get("/client/status")

    assert response.status_code == 400
    assert "detail" in response.get_json()
    assert not app_state.clients


def test_request_creates_client(http):
    http.set_cookie("client_id", "new-client")

    assert http.get("/client/status").status_code == 200
    assert "new-client" in app_state.clients


@pytest.fixture()
def session_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(web_utils, "get_spotdl_path", lambda: tmp_path)

    path = tmp_path / "web" / "sessions" / "test-client"
    path.mkdir(parents=True)

    return path


def test_download_file_allows_session_file(http, client, session_dir):
    song = session_dir / "Artist - Title.mp3"
    song.write_bytes(b"audio")

    response = download_file(http, song)

    assert response.status_code == 200
    assert response.data == b"audio"
    assert "attachment" in response.headers["Content-Disposition"]


@pytest.mark.parametrize(
    "relative_path",
    [
        # Path traversal out of the session directory
        "../../../../secret.mp3",
        # Another client's session
        "../other-client/Artist - Title.mp3",
        # Not an audio file
        "Artist - Title.txt",
        "notes.mp3.txt",
    ],
)
def test_download_file_rejects_invalid_paths(http, client, session_dir, relative_path):
    response = download_file(http, session_dir / relative_path)

    assert response.status_code == 400


def test_download_file_with_output_dir(http, client, tmp_path):
    app_state.web_settings["web_use_output_dir"] = True
    music_dir = tmp_path / "music"
    music_dir.mkdir()
    app_state.downloader_settings["output"] = str(music_dir / "{artists} - {title}")

    song = music_dir / "Artist - Title.mp3"
    song.write_bytes(b"audio")
    assert download_file(http, song).status_code == 200

    assert download_file(http, tmp_path / "outside.mp3").status_code == 400


def test_download_file_with_output_dir_ignores_client_output(http, client, tmp_path):
    """The allowed directory comes from the server's settings, not the client's"""

    app_state.web_settings["web_use_output_dir"] = True
    app_state.downloader_settings["output"] = str(tmp_path / "music" / "{title}")
    client.downloader_settings["output"] = str(tmp_path.anchor)

    assert download_file(http, tmp_path / "outside.mp3").status_code == 400
