"""Profile-scoped browsing, paging and artwork in the Silo catalogue."""

from __future__ import annotations

import pytest
import pytest_asyncio
from custom_components.silo.api import SiloClient
from custom_components.silo.catalogue import SiloCatalogue
from homeassistant.components.media_player import MediaClass, MediaType
from homeassistant.components.media_player.browse_media import SearchMediaQuery
from homeassistant.components.media_player.errors import BrowseError
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMockResponse,
)

from .const import MOCK_API_KEY, MOCK_URL

BASE = f"{MOCK_URL}/api/v2"
PROFILE_ID = "profile-tv"


@pytest_asyncio.fixture
async def catalogue(hass, aioclient_mock):
    client = SiloClient(
        async_get_clientsession(hass, verify_ssl=False), MOCK_URL, MOCK_API_KEY
    )
    return SiloCatalogue(client, PROFILE_ID, "fr")


async def _open(catalogue, item):
    return await catalogue.async_browse(item.media_content_type, item.media_content_id)


async def test_film_preview_and_paging(catalogue, aioclient_mock):
    async def page(method, url, payload):
        if url.query.get("cursor") == "next+?":
            body = {"items": [{"content_id": "movie-2", "title": "Deux"}]}
        else:
            body = {
                "page": {"next_cursor": "next+?"},
                "items": [
                    {
                        "content_id": "movie-1",
                        "title": "Un",
                        "poster_url": "/poster?sig=ok",
                    },
                    {
                        "content_id": "movie-3",
                        "title": "Trois",
                        "poster_url": "https://other.invalid/img",
                    },
                ],
            }
        return AiohttpClientMockResponse(method, url, json=body)

    aioclient_mock.get(f"{BASE}/catalog", side_effect=page)
    root = await catalogue.async_browse(None, None)
    assert [item.title for item in root.children] == [
        "Films",
        "Séries",
        "Ajouts récents",
        "Collections",
    ]
    first = await _open(catalogue, root.children[0])
    movie, third, next_page = first.children
    assert (movie.media_content_id, movie.media_content_type, movie.can_play) == (
        "movie-1",
        MediaType.MOVIE,
        True,
    )
    assert movie.thumbnail == f"{MOCK_URL}/poster?sig=ok"
    assert third.thumbnail is None
    second = await _open(catalogue, next_page)
    assert [item.media_content_id for item in second.children] == ["movie-2"]
    for _method, url, _payload, headers in aioclient_mock.mock_calls:
        assert url.query["type"] == "movie"
        assert headers["X-Profile-Id"] == PROFILE_ID


async def test_series_season_zero_yields_playable_episode(catalogue, aioclient_mock):
    aioclient_mock.get(
        f"{BASE}/catalog",
        json={"items": [{"content_id": "series-one", "title": "One"}]},
    )
    aioclient_mock.get(
        f"{BASE}/catalog/series/series-one/seasons",
        json={"items": [{"season_number": 0, "title": "Spéciales"}]},
    )
    aioclient_mock.get(
        f"{BASE}/catalog/series/series-one/seasons/0/episodes",
        json={
            "items": [
                {
                    "content_id": "episode-one",
                    "title": "Pilote",
                    "season_number": 0,
                    "episode_number": 1,
                }
            ]
        },
    )
    root = await catalogue.async_browse(None, None)
    shows = await _open(catalogue, root.children[1])
    series = shows.children[0]
    assert series.can_expand and not series.can_play
    seasons = await _open(catalogue, series)
    episodes = await _open(catalogue, seasons.children[0])
    assert [item.title for item in episodes.children] == ["S00E01 · Pilote"]
    assert episodes.children[0].can_play
    assert episodes.children[0].media_content_id == "episode-one"


async def test_server_collections_and_search(catalogue, aioclient_mock):
    aioclient_mock.get(
        f"{BASE}/collections/server",
        json={
            "libraries": [
                {
                    "library_id": 12,
                    "collections": [
                        {"id": "set-12", "title": "Soirée"},
                    ],
                }
            ]
        },
    )
    aioclient_mock.get(
        f"{BASE}/catalog",
        json={"items": [{"content_id": "movie-one", "type": "movie"}]},
    )
    root = await catalogue.async_browse(None, None)
    kinds = await _open(catalogue, root.children[3])
    collections = await _open(catalogue, kinds.children[1])
    members = await _open(catalogue, collections.children[0])
    assert members.children[0].media_content_id == "movie-one"
    params = aioclient_mock.mock_calls[-1][1].query
    assert params["library_id"] == "12"
    assert params["collection_id"] == "set-12"
    assert params["source"] == "library"
    result = await catalogue.async_search(
        SearchMediaQuery(
            search_query=" Alien ", media_filter_classes=[MediaClass.MOVIE]
        )
    )
    assert result.result[0].can_play
    assert aioclient_mock.mock_calls[-1][1].query["q"] == "Alien"


async def test_forbidden_catalogue_never_falls_back_to_unscoped(
    catalogue, aioclient_mock
):
    aioclient_mock.get(f"{BASE}/catalog", status=403)
    root = await catalogue.async_browse(None, None)
    with pytest.raises(BrowseError, match="denied catalogue access"):
        await _open(catalogue, root.children[0])
    assert len(aioclient_mock.mock_calls) == 1
    assert aioclient_mock.mock_calls[0][3]["X-Profile-Id"] == PROFILE_ID


async def test_invalid_series_path_does_not_make_an_http_request(
    catalogue, aioclient_mock
):
    with pytest.raises(BrowseError, match="Invalid Silo catalogue item"):
        await catalogue.async_browse("silo_catalogue", '["show","../admin","",""]')
    assert not aioclient_mock.mock_calls
