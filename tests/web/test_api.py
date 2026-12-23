import pytest

from spotdl.utils import web as web_utils
from spotdl.utils.arguments import create_parser
from spotdl.utils.config import DOWNLOADER_OPTIONS
from spotdl.utils.web import app_state
from spotdl.web.options import WEB_OPTION_KEYS, job_settings, option_sections


def download_file(http, name):
    return http.get("/client/jobs/job/file", query_string={"name": name})


def add_job(client, folder, *files):
    """Add a finished download of the given files in the folder"""

    job = web_utils.Job("job", "browser", folder=folder)
    for file in files:
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(b"audio")
        job.songs[str(file)] = web_utils.ClientSongDownload(
            None, 100, "Done", str(file)
        )
    client.jobs[job.id] = job

    return job


def test_editable_settings_are_valid_options():
    dests = {action.dest for action in create_parser()._actions}

    assert set(WEB_OPTION_KEYS) <= dests
    assert set(WEB_OPTION_KEYS) <= set(DOWNLOADER_OPTIONS)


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
def test_job_settings_reject_restricted(key, value):
    original = dict(app_state.downloader_settings)

    with pytest.raises(ValueError) as error:
        job_settings({key: value})

    assert error.value.args[0] in ("error.not_allowed", "error.inside_folder")
    assert error.value.args[1] == {"option": key}
    assert app_state.downloader_settings == original


def test_job_settings_apply_allowed():
    settings = job_settings(
        {"format": "flac", "threads": 2, "audio_providers": ["youtube"]}
    )

    assert settings["format"] == "flac"
    assert settings["threads"] == 2
    assert settings["audio_providers"] == ["youtube"]


def test_job_settings_accept_full_options_round_trip():
    """The web UI sends every option it got from /client/options"""

    sent = {
        field["key"]: (
            (field["default"] or []) if field["kind"] == "list" else field["default"]
        )
        for _, fields in option_sections()
        for field in fields
    }

    settings = job_settings({**sent, "format": "opus"})

    assert settings["format"] == "opus"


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
def test_job_settings_reject_invalid_values(key, value):
    with pytest.raises(ValueError, match=key):
        job_settings({key: value})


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


def test_download_file_allows_job_file(http, client, tmp_path):
    add_job(client, tmp_path, tmp_path / "Artist - Title.mp3")

    response = download_file(http, "Artist - Title.mp3")

    assert response.status_code == 200
    assert response.data == b"audio"
    assert "attachment" in response.headers["Content-Disposition"]


@pytest.mark.parametrize(
    "name",
    [
        # Path traversal out of the download's folder
        "../../../../secret.mp3",
        # Another client's session
        "../other-client/Artist - Title.mp3",
        # Not one of the download's songs
        "Artist - Title.txt",
        "notes.mp3.txt",
    ],
)
def test_download_file_rejects_other_files(http, client, tmp_path, name):
    folder = tmp_path / "web" / "sessions" / "test-client" / "folder"
    add_job(client, folder, folder / "Artist - Title.mp3")
    other = folder / name
    other.parent.mkdir(parents=True, exist_ok=True)
    other.write_bytes(b"secret")

    assert download_file(http, name).status_code == 404
    assert download_file(http, str(other.resolve())).status_code == 404
