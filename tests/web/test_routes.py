import time

import pytest

from spotdl.utils import web as web_utils
from spotdl.utils.web import app_state
from spotdl.web import routes


def post_settings(http, form):
    """Post the settings form, return the settings form sent back"""

    response = http.post("/client/settings?client_id=test-client", data=form)
    assert response.status_code == 200

    return response.get_data(as_text=True)


@pytest.mark.parametrize("path", ["/", "/search?q=lil+wayne", "/downloads"])
def test_pages(http, path):
    response = http.get(path)

    assert response.status_code == 200
    assert "/assets/spotdl.js" in response.get_data(as_text=True)


def test_page_sets_client_cookie(http):
    # The API version doesn't need a client
    assert "Set-Cookie" not in http.get("/api/version").headers

    response = http.get("/")
    client_id = response.headers["Set-Cookie"].split(";")[0].split("=")[1]

    assert client_id in app_state.clients
    # The next request uses the same client, so no new cookie is set
    assert "Set-Cookie" not in http.get("/client/status").headers


def test_assets(http):
    assert http.get("/assets/spotdl.js").status_code == 200


def test_status_counts_queue(http, client):
    assert http.get("/client/status?client_id=test-client").text == "0"


def test_downloads_empty(http, client):
    response = http.get("/client/downloads?client_id=test-client")

    assert "No downloads are queued" in response.text


def test_search_lists_songs(http, monkeypatch):
    monkeypatch.setattr(routes, "search_songs", lambda term: [])

    response = http.get("/client/search?q=lil+wayne")

    assert 'id="search-list"' in response.text


def test_search_links_are_queued_once(http, client, monkeypatch):
    links = [
        "https://open.spotify.com/track/4vfN00PlILRXy5dcXHQE9M",
        "https://open.spotify.com/album/4yP0hdKOZPNshxUOjY0cZj",
    ]
    resolved = []
    monkeypatch.setattr(
        type(client), "download", lambda self, links: resolved.append(links)
    )

    for _ in range(2):
        response = http.get(
            "/search", query_string={"client_id": "test-client", "q": " ".join(links)}
        )
        assert response.status_code == 302
        assert response.headers["Location"] == "/downloads"

    # The second search finds the links still resolving and skips them
    assert resolved == [links]
    assert client.resolving == {link: "Resolving" for link in links}


def test_resolved_songs_are_not_queued_twice(client, monkeypatch):
    song = type("Song", (), {"url": "https://open.spotify.com/track/a"})
    monkeypatch.setattr(web_utils, "get_simple_songs", lambda links: [song, song])
    queued = []
    monkeypatch.setattr(
        web_utils.asyncio,
        "run_coroutine_threadsafe",
        lambda coro, loop: queued.append(coro),
    )
    monkeypatch.setattr(type(client), "download_song", lambda self, song: song)

    client.download(["link", "other link"])
    client.download(["link"])

    assert queued == [song]
    assert client.resolving == {}
    # The song shows in the queue before its download starts
    assert client.songs[song.url].message == "Queued"
    assert client.active


def test_resolve_error_is_shown(http, client, monkeypatch):
    def fail(links):
        raise ValueError("no such playlist")

    monkeypatch.setattr(web_utils, "get_simple_songs", fail)

    client.download(["https://open.spotify.com/playlist/x"])
    response = http.get("/client/downloads?client_id=test-client")

    assert "Error: could not load this link" in response.text
    assert 'data-active="false"' in response.text


@pytest.mark.parametrize("query", ["", "q=", "q=+++"])
def test_empty_search_finds_nothing(http, monkeypatch, query):
    monkeypatch.setattr(routes.Song, "search", lambda term: pytest.fail("searched"))

    response = http.get(f"/client/search?{query}")

    assert response.status_code == 200 and "No songs found." in response.text


def test_search_error_is_shown(http, monkeypatch):
    def fail(term):
        raise ValueError("spotify is down")

    monkeypatch.setattr(routes, "search_songs", fail)

    response = http.get("/client/search?q=test")

    assert "Search failed: spotify is down" in response.text


def test_other_websites_cant_queue_songs(http, client, monkeypatch):
    queued = []
    monkeypatch.setattr(
        type(client), "enqueue", lambda self, links: queued.extend(links)
    )
    link = "https://open.spotify.com/track/a"
    other_site = {"Sec-Fetch-Site": "cross-site"}

    button = http.post(
        "/client/download?client_id=test-client",
        data={"url": link},
        headers=other_site,
    )
    page = http.get(
        "/search",
        query_string={"client_id": "test-client", "q": link},
        headers=other_site,
    )

    assert button.status_code == 403
    assert page.status_code == 200 and queued == []


def test_download_button_queues_song(http, client, monkeypatch):
    queued = []
    monkeypatch.setattr(
        type(client), "enqueue", lambda self, links: queued.extend(links)
    )

    response = http.post(
        "/client/download?client_id=test-client",
        data={"url": "https://open.spotify.com/track/a"},
    )

    assert response.status_code == 204
    assert queued == ["https://open.spotify.com/track/a"]


def test_enqueue_ignores_other_links(client, monkeypatch):
    monkeypatch.setattr(type(client), "download", lambda self, links: None)

    client.enqueue(["C:/music/songs.spotdl", "http://evil.test/x"])

    assert client.resolving == {}


def test_get_settings_selects_format(http, client):
    client.downloader_settings["format"] = "flac"

    response = http.get("/client/settings?client_id=test-client")

    assert '<option value="flac" selected>' in response.text


def test_post_settings_applies(http, client):
    response = post_settings(
        http,
        {"audio_providers": ["youtube"], "lyrics_providers": [], "format": "flac"},
    )

    assert "Changes saved" in response
    assert client.downloader_settings["format"] == "flac"
    assert client.downloader_settings["audio_providers"] == ["youtube"]
    # The downloader is re-initialized with the new settings
    assert client.downloader.settings["format"] == "flac"


def test_post_settings_rejects_invalid(http, client):
    original = dict(client.downloader_settings)

    response = post_settings(http, {"audio_providers": ["evil"], "format": "exe"})

    assert "Error! Unable to save settings" in response
    assert client.downloader_settings == original


def test_song_url_is_escaped(http, monkeypatch):
    song = type("Song", (), {"url": '"><img src=x>', "artists": [], "explicit": False})
    monkeypatch.setattr(routes, "search_songs", lambda term: [song])

    response = http.get("/client/search?q=test")

    assert "<img src=x>" not in response.text


def test_query_client_id_is_not_stored_in_cookie(http):
    response = http.get("/?client_id=someone-else")

    assert "Set-Cookie" not in response.headers


def test_slow_search_times_out(http, monkeypatch):
    monkeypatch.setattr(routes, "SEARCH_TIMEOUT", 0.1)
    monkeypatch.setattr(routes, "search_songs", lambda term: time.sleep(1))

    response = http.get("/client/search?q=test")

    assert "Search failed: no answer from Spotify" in response.text


def test_bad_link_does_not_stop_others(client, monkeypatch):
    def resolve(links):
        if links == ["bad"]:
            raise KeyError("uri")
        return []

    monkeypatch.setattr(web_utils, "get_simple_songs", resolve)

    client.download(["bad", "good"])

    assert client.resolving == {"bad": "Error: could not load this link"}


def test_idle_clients_are_forgotten(client):
    client.last_seen -= web_utils.CLIENT_TIMEOUT + 1

    web_utils.get_client("other-client")

    assert "test-client" not in app_state.clients
    assert "other-client" in app_state.clients


def test_busy_idle_clients_are_kept(client):
    client.last_seen -= web_utils.CLIENT_TIMEOUT + 1
    client.resolving["https://open.spotify.com/track/a"] = "Resolving"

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


def test_version_numbers_compare_as_numbers():
    assert routes.version_numbers("v4.10.0") > routes.version_numbers("4.9.0")


def test_cors_uses_server_port():
    from spotdl.console.web import create_app

    app = create_app({"allowed_origins": None, "port": 9000}).test_client()

    allowed = app.get("/api/version", headers={"Origin": "http://localhost:9000"})
    other = app.get("/api/version", headers={"Origin": "http://localhost:8800"})

    assert allowed.headers["Access-Control-Allow-Origin"] == "http://localhost:9000"
    assert "Access-Control-Allow-Origin" not in other.headers
