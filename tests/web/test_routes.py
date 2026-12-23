import io
import json
import re
import subprocess
import time
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from spotdl.utils import web as web_utils
from spotdl.utils.web import app_state
from spotdl.web import options, routes

SONG_URL = "https://open.spotify.com/track/4vfN00PlILRXy5dcXHQE9M"

# A browser on another computer
REMOTE = {"REMOTE_ADDR": "192.168.1.20"}


def song(url=SONG_URL):
    return SimpleNamespace(
        url=url,
        name="Song",
        artist="Artist",
        artists=["Artist"],
        album_name="Album",
        cover_url=None,
        explicit=False,
        list_name="My mix",
        display_name="Artist - Song",
    )


def post_job(http, environ=None, headers=None, **body):
    """Start a download of one song, with the given changes to the request"""

    return http.post(
        "/client/jobs",
        json={
            "links": [SONG_URL],
            "urls": [SONG_URL],
            "settings": {},
            "destination": {"mode": "browser"},
            **body,
        },
        environ_base=environ or {},
        headers=headers or {},
    )


@pytest.mark.parametrize("path", ["/", "/search?q=lil+wayne", "/downloads"])
def test_pages(http, path):
    response = http.get(path)

    assert response.status_code == 200
    assert "/assets/spotdl.js" in response.get_data(as_text=True)


def test_page_sets_client_cookie(http):
    # Assets don't need a client
    assert "Set-Cookie" not in http.get("/assets/spotdl.js").headers

    response = http.get("/")
    client_id = response.headers["Set-Cookie"].split(";")[0].split("=")[1]

    assert client_id in app_state.clients
    # The next request uses the same client, so no new cookie is set
    assert "Set-Cookie" not in http.get("/client/status").headers


def test_assets(http):
    assert http.get("/assets/spotdl.js").status_code == 200


def test_status_lists_downloads(http, client, tmp_path):
    empty = http.get("/client/status").text
    client.jobs["job"] = web_utils.Job(
        "job", "folder", title="My mix", status="Downloading", folder=tmp_path
    )

    menu = http.get("/client/status").text

    assert 'data-count="0"' in empty and "No downloads yet" in empty
    assert 'data-count="1"' in menu and "My mix" in menu
    assert 'href="/downloads#job-job"' in menu


def test_downloads_empty(http, client):
    response = http.get("/client/downloads")

    assert "No downloads are queued" in response.text


def test_search_lists_songs(http, monkeypatch):
    monkeypatch.setattr(routes, "search_songs", lambda term: [])

    response = http.get("/client/search?q=lil+wayne")

    assert 'id="search-list"' in response.text


def test_search_links_are_resolved_not_downloaded(http, client, monkeypatch):
    links = [
        "https://open.spotify.com/track/4vfN00PlILRXy5dcXHQE9M",
        "https://open.spotify.com/album/4yP0hdKOZPNshxUOjY0cZj",
    ]
    resolved = []
    monkeypatch.setattr(
        type(client), "find_songs", lambda self, links: resolved.append(links)
    )

    query = {"q": " ".join(links)}
    assert http.get("/search", query_string=query).status_code == 200
    for _ in range(2):
        response = http.get("/client/search", query_string=query)
        assert "Loading" in response.text
        assert 'data-active="true"' in response.text

    # The second search finds the links still resolving and skips them
    assert resolved == [links]
    assert not client.jobs


def test_resolved_songs_are_listed_ticked(http, client):
    link = "https://open.spotify.com/playlist/x"
    client.results[link] = {"status": "Ready", "title": "My mix", "songs": [song()]}

    response = http.get("/client/search", query_string={"q": link})

    assert "My mix" in response.text
    assert f'value="{SONG_URL}"' in response.text
    assert f'data-link="{link}" checked' in response.text
    assert 'data-active="false"' in response.text


@pytest.mark.parametrize("query", ["", "q=", "q=+++"])
def test_empty_search_finds_nothing(http, monkeypatch, query):
    monkeypatch.setattr(routes.Song, "search", lambda term: pytest.fail("searched"))

    response = http.get(f"/client/search?{query}")

    assert response.status_code == 200 and "No songs found." in response.text


def test_resolve_error_is_shown(client, monkeypatch):
    def resolve(links):
        if links == ["bad"]:
            raise KeyError("uri")
        return [song()]

    monkeypatch.setattr(web_utils, "get_simple_songs", resolve)

    client.find_songs(["bad", "good"])

    assert client.results["bad"]["status"] == "Error"
    assert client.results["good"]["status"] == "Ready"
    assert client.results["good"]["title"] == "My mix"


def test_search_error_is_shown(http, monkeypatch):
    def fail(term):
        raise ValueError("spotify is down")

    monkeypatch.setattr(routes, "search_songs", fail)

    response = http.get("/client/search?q=test")

    assert "Search failed: spotify is down" in response.text


def test_other_websites_cant_start_downloads(http, client):
    response = http.post(
        "/client/jobs",
        json={"links": ["https://open.spotify.com/track/a"], "destination": {}},
        headers={"Sec-Fetch-Site": "cross-site"},
    )

    assert response.status_code == 403 and client.jobs == {}


def test_resolve_ignores_other_links(client, monkeypatch):
    monkeypatch.setattr(type(client), "find_songs", lambda self, links: None)

    client.resolve(["C:/music/songs.spotdl", "http://evil.test/x"])

    assert client.results == {}


def test_options_only_offer_safe_settings(http, client):
    local = http.get("/client/options").text
    remote = http.get("/client/options", environ_base=REMOTE).text

    assert "Folder on this computer" in local
    assert "Folder on this computer" not in remote
    assert '<option value="mp3" selected>' in remote
    assert 'value="browser" checked' in local and 'value="browser" checked' in remote
    for flag in [
        "--yt-dlp-args",
        "--ffmpeg-args",
        "--proxy",
    ]:
        assert flag not in local
    assert "--m3u" in local and "--genius-access-token" in local


def test_language_files_match():
    english, spanish = [
        json.loads((routes.LOCALES / f"{language}.json").read_text("utf-8"))
        for language in routes.LANGUAGES
    ]

    assert list(english) == sorted(english)
    assert list(spanish) == sorted(spanish)
    assert english.keys() == spanish.keys()


def test_texts_used_exist():
    english = routes.locale_texts("en")
    web = Path(routes.__file__).parent
    used = set()
    for path in [*web.glob("components/*.j2"), web / "static/assets/spotdl.js"]:
        used |= set(re.findall(r"\bt\(\s*[\"']([\w.]+)[\"']", path.read_text("utf-8")))
    # Keys built in the templates, like "status." ~ message, are added here
    used = {key for key in used if not key.endswith(".")}
    used |= {f"language.{language}" for language in routes.LANGUAGES}
    for section in [*options.WEB_OPTION_SECTIONS, "cookies"]:
        used.add(f"section.{section}")
    for key in options.WEB_OPTION_KEYS:
        used |= {f"option.{key}.title", f"option.{key}.help"}

    assert used - english.keys() == set()


def test_pages_use_the_chosen_language(http, client):
    english = http.get("/client/options").text
    http.set_cookie("lang", "es")
    spanish = http.get("/client/options").text
    http.set_cookie("lang", "xx")
    unknown = http.get("/client/options").text

    assert "Download options" in english and "Download options" in unknown
    assert "Opciones de descarga" in spanish
    # Empty English descriptions show spotDL's own help
    assert "The format to download the song in." in english
    assert "El formato en que se descarga la canción." in spanish


def test_empty_texts_fall_back_to_english(monkeypatch, tmp_path):
    (tmp_path / "en.json").write_text('{"a": "One", "b": "Two"}', "utf-8")
    (tmp_path / "es.json").write_text('{"a": "Uno", "b": ""}', "utf-8")
    monkeypatch.setattr(routes, "LOCALES", tmp_path)
    routes.locale_texts.cache_clear()

    assert routes.locale_texts("es") == {"a": "Uno", "b": "Two"}
    routes.locale_texts.cache_clear()


def test_start_job(http, client, monkeypatch):
    started = []
    monkeypatch.setattr(
        type(client), "run_job", lambda self, *args: started.append(args)
    )

    response = post_job(http, settings={"format": "flac", "threads": 2})

    assert response.status_code == 200
    job, links, urls, settings = started[0]
    assert client.jobs[response.get_json()] is job
    assert job.mode == "browser" and links == [SONG_URL] and urls == {SONG_URL}
    assert settings["format"] == "flac" and settings["threads"] == 2


@pytest.mark.parametrize("name", ["songs.m3u8", "{list}.m3u8", "lists/{list[0]}.m3u8"])
def test_m3u_names_with_lists_are_allowed(name):
    assert options.job_settings({"m3u": name})["m3u"] == name


@pytest.mark.parametrize(
    "body, environ, status",
    [
        ({"settings": {"format": "exe"}}, {}, 400),
        ({"settings": {"threads": "4"}}, {}, 400),
        ({"settings": {"output": "../{title}.{output-ext}"}}, {}, 400),
        ({"settings": {"output": "C:/{title}.{output-ext}"}}, {}, 400),
        ({"settings": {"output": "/etc/{title}.{output-ext}"}}, {}, 400),
        ({"settings": {"output": "..\\{title}.{output-ext}"}}, {}, 400),
        ({"settings": {"archive": "/tmp/archive.txt"}}, {}, 400),
        ({"settings": {"yt_dlp_args": "--exec calc"}}, {}, 400),
        # A playlist named ".." would move the file out of the folder
        ({"settings": {"m3u": "{list}/songs.m3u8"}}, {}, 400),
        ({"settings": {"m3u": "{list.__class__}.m3u8"}}, {}, 400),
        ({"settings": {"archive": "{list}.txt"}}, {}, 400),
        ({"destination": {"mode": "folder", "path": "/"}}, REMOTE, 403),
        ({"destination": {"mode": "folder", "path": "relative"}}, {}, 400),
        ({"destination": {}}, {}, 400),
        ({"links": ["http://evil.test/x"]}, {}, 400),
    ],
)
def test_invalid_jobs_are_rejected(http, client, monkeypatch, body, environ, status):
    monkeypatch.setattr(type(client), "run_job", lambda self, *args: None)

    assert post_job(http, environ=environ, **body).status_code == status
    assert not client.jobs


@pytest.mark.parametrize(
    "headers",
    [
        {"Host": "evil.test:8800"},
        {"X-Forwarded-For": "203.0.113.5"},
        {"Forwarded": "for=x"},
    ],
)
def test_rebound_or_proxied_requests_are_not_local(http, client, headers):
    response = post_job(
        http, destination={"mode": "folder", "path": "/"}, headers=headers
    )

    assert response.status_code == 403
    assert http.get("/client/folders", headers=headers).status_code == 403


def test_run_job_downloads_to_subfolder(client, tmp_path, monkeypatch, downloaded):
    found = song()
    monkeypatch.setattr(
        web_utils, "get_simple_songs", lambda *args: [found, song("other")]
    )
    job = web_utils.Job("job", "folder", folder=tmp_path, subfolder=True)

    client.run_job(job, [SONG_URL], {SONG_URL}, options.job_settings({}))

    assert downloaded == [found]
    assert job.status == "Done" and job.title == "My mix"
    assert job.folder == tmp_path / "My mix"
    assert job.songs[SONG_URL].path == str(tmp_path / "My mix" / "a.mp3")
    assert job.relative(job.songs[SONG_URL].path) == "a.mp3"


@pytest.mark.parametrize("output", ["{title}", "sub/{title}"])
def test_output_dir_comes_from_the_server(http, client, tmp_path, monkeypatch, output):
    music_dir = tmp_path / "music"
    app_state.web_settings["web_use_output_dir"] = True
    app_state.downloader_settings["output"] = str(music_dir / "{artists} - {title}")
    monkeypatch.setattr(web_utils, "get_simple_songs", lambda *args: [song()])
    (tmp_path / "outside.mp3").write_bytes(b"secret")
    job = client.jobs["job"] = web_utils.Job("job", "browser")

    client.run_job(
        job, [SONG_URL], {SONG_URL}, options.job_settings({"output": output})
    )

    assert job.folder == client.output_dir == music_dir
    name = job.relative(job.songs[SONG_URL].path)
    assert (
        http.get("/client/jobs/job/file", query_string={"name": name}).status_code
        == 200
    )
    for outside in ("../outside.mp3", str(tmp_path / "outside.mp3")):
        response = http.get("/client/jobs/job/file", query_string={"name": outside})
        assert response.status_code == 404


def test_job_zip(http, client, tmp_path):
    (tmp_path / "Artist").mkdir()
    (tmp_path / "Artist" / "a.mp3").write_bytes(b"audio")
    job = web_utils.Job("job", "browser", title="My mix", folder=tmp_path)
    job.songs[SONG_URL] = web_utils.ClientSongDownload(
        song(), 100, "Done", str(tmp_path / "Artist" / "a.mp3")
    )
    client.jobs[job.id] = job

    response = http.get("/client/jobs/job/zip")

    assert 'filename="My mix.zip"' in response.headers["Content-Disposition"]
    with zipfile.ZipFile(io.BytesIO(response.data)) as archive:
        assert archive.read("Artist/a.mp3") == b"audio"
    assert http.get("/client/jobs/nope/zip").status_code == 404


def test_folders(http, tmp_path):
    (tmp_path / "music").mkdir()
    (tmp_path / ".hidden").mkdir()

    listed = http.get(
        "/client/folders", query_string={"path": str(tmp_path)}
    ).get_json()
    created = http.post(
        "/client/folders", json={"path": str(tmp_path), "name": "new"}
    ).get_json()

    assert listed["folders"] == ["music"]
    assert listed["parent"] == str(tmp_path.parent)
    assert (tmp_path / "new").is_dir() and created["path"] == str(tmp_path / "new")
    for name in ["../up", "a/b", "..", ""]:
        response = http.post(
            "/client/folders", json={"path": str(tmp_path), "name": name}
        )
        assert response.status_code == 400
    assert http.get("/client/folders", environ_base=REMOTE).status_code == 403


def test_pick_folder(http, monkeypatch, tmp_path):
    started = []

    def window(command, **kwargs):
        started.append(command[-1])
        return subprocess.CompletedProcess(command, 0, f"{tmp_path}\n")

    monkeypatch.setattr(routes.subprocess, "run", window)

    picked = http.post("/client/folders/pick", json={"path": "/start"})
    remote = http.post("/client/folders/pick", environ_base=REMOTE)

    assert picked.get_json() == {"path": str(tmp_path)} and started == ["/start"]
    assert remote.status_code == 403 and len(started) == 1


def test_song_url_is_escaped(http, monkeypatch):
    song = type("Song", (), {"url": '"><img src=x>', "artists": [], "explicit": False})
    monkeypatch.setattr(routes, "search_songs", lambda term: [song])

    response = http.get("/client/search?q=test")

    assert "<img src=x>" not in response.text


def test_query_client_id_is_ignored(http):
    response = http.get("/?client_id=someone-else")

    assert "someone-else" not in response.headers["Set-Cookie"]
    assert "someone-else" not in app_state.clients


def test_slow_search_times_out(http, monkeypatch):
    monkeypatch.setattr(routes, "SEARCH_TIMEOUT", 0.1)
    monkeypatch.setattr(routes, "search_songs", lambda term: time.sleep(1))

    response = http.get("/client/search?q=test")

    assert "Search failed: no answer from Spotify" in response.text


def test_idle_clients_are_forgotten(client):
    client.last_seen -= web_utils.CLIENT_TIMEOUT + 1

    web_utils.get_client("other-client")

    assert "test-client" not in app_state.clients
    assert "other-client" in app_state.clients


def test_busy_idle_clients_are_kept(client):
    client.last_seen -= web_utils.CLIENT_TIMEOUT + 1
    client.results["https://open.spotify.com/track/a"] = {"status": "Resolving"}

    web_utils.get_client("other-client")

    assert "test-client" in app_state.clients


def test_search_songs_uses_search_results_only(monkeypatch):
    track = {
        "id": "0VjIjW4GlUZAMYd2vXMi3b",
        "name": "Blinding Lights",
        "artists": [{"name": "The Weeknd"}],
        "album": {
            "name": "After Hours",
            "images": [{"url": "small", "width": 64}, {"url": "big", "width": 640}],
        },
        "explicit": False,
    }
    monkeypatch.setattr(
        routes.Song, "search", lambda term: {"tracks": {"items": [track]}}
    )

    assert routes.search_songs("blinding lights") == [
        {
            "name": "Blinding Lights",
            "artists": ["The Weeknd"],
            "album_name": "After Hours",
            "cover_url": "big",
            "explicit": False,
            "url": "https://open.spotify.com/track/0VjIjW4GlUZAMYd2vXMi3b",
        }
    ]


def test_cors_uses_server_port():
    from spotdl.console.web import create_app

    app = create_app({"allowed_origins": None, "port": 9000}).test_client()

    allowed = app.get("/client/status", headers={"Origin": "http://localhost:9000"})
    other = app.get("/client/status", headers={"Origin": "http://localhost:8800"})

    assert allowed.headers["Access-Control-Allow-Origin"] == "http://localhost:9000"
    assert "Access-Control-Allow-Origin" not in other.headers
