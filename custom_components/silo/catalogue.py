"""Profile-scoped Silo catalogue for Home Assistant's native media browser."""

from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass, replace
from typing import Any

from homeassistant.components.media_player import MediaClass, MediaType
from homeassistant.components.media_player.browse_media import (
    BrowseMedia,
    SearchMedia,
    SearchMediaQuery,
)
from homeassistant.components.media_player.errors import BrowseError, SearchError
from yarl import URL

from .api import SiloClient, SiloError, SiloPermissionError

_PAGE_SIZE = 36
_FOLDER_TYPE = "silo_catalogue"
_CATALOGUE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}")
_NODE_KINDS = frozenset(
    {
        "root",
        "movies",
        "series",
        "recent",
        "show",
        "season",
        "collections",
        "personal",
        "server",
        "personal_collection",
        "server_collection",
    }
)
_LABELS = {
    "movies": ("Movies", "Films"),
    "series": ("TV shows", "Séries"),
    "recent": ("Recently added", "Ajouts récents"),
    "collections": ("Collections", "Collections"),
    "personal": ("Personal collections", "Collections personnelles"),
    "server": ("Server collections", "Collections du serveur"),
    "show": ("Seasons", "Saisons"),
    "season": ("Season", "Saison"),
    "personal_collection": ("Collection", "Collection"),
    "server_collection": ("Collection", "Collection"),
    "next": ("Next page", "Page suivante"),
}


@dataclass(frozen=True)
class _Node:
    kind: str = "root"
    item: str = ""
    qualifier: str = ""
    cursor: str = ""

    def encode(self) -> str:
        return json.dumps(
            [self.kind, self.item, self.qualifier, self.cursor], separators=(",", ":")
        )

    @classmethod
    def from_request(cls, content_type: str | None, content_id: str | None) -> _Node:
        if not content_id:
            return cls()
        if content_type != _FOLDER_TYPE or len(content_id) > 14000:
            raise BrowseError("Invalid Silo catalogue location.")
        try:
            values = json.loads(content_id)
        except (ValueError, RecursionError) as err:
            raise BrowseError("Invalid Silo catalogue location.") from err
        if (
            not isinstance(values, list)
            or len(values) != 4
            or not all(isinstance(value, str) for value in values)
            or values[0] not in _NODE_KINDS
            or len(values[3]) > 2048
        ):
            raise BrowseError("Invalid Silo catalogue location.")
        node = cls(*values)
        if node.kind in (
            "show",
            "season",
            "personal_collection",
            "server_collection",
        ) and not _CATALOGUE_ID.fullmatch(node.item):
            raise BrowseError("Invalid Silo catalogue item.")
        if node.kind in ("season", "server_collection") and not re.fullmatch(
            r"[0-9]{1,10}", node.qualifier
        ):
            raise BrowseError("Invalid Silo season or library.")
        return node


def _items(payload: dict[str, Any]) -> list[dict[str, Any]]:
    items = payload.get("items")
    if not isinstance(items, list):
        raise SiloError("Missing items in Silo catalogue response")
    return [item for item in items if isinstance(item, dict)]


def _next_cursor(payload: dict[str, Any]) -> str | None:
    page = payload.get("page")
    cursor = page.get("next_cursor") if isinstance(page, dict) else None
    cursor = cursor or payload.get("next_cursor")
    return cursor if isinstance(cursor, str) and 0 < len(cursor) <= 2048 else None


class SiloCatalogue:
    """Browse and search without changing the admin API's account scope."""

    def __init__(self, client: SiloClient, profile_id: str, language: str) -> None:
        self._client = client
        self._profile_id = profile_id
        self._fr = language.split("-", 1)[0].lower() == "fr"
        self._base = URL(client.url)

    def _label(self, kind: str) -> str:
        return _LABELS[kind][int(self._fr)] if kind in _LABELS else "Silo"

    def _thumbnail(self, row: dict[str, Any]) -> str | None:
        for key in ("poster_url", "still_url", "series_poster_url", "backdrop_url"):
            value = row.get(key)
            if not isinstance(value, str) or not value:
                continue
            try:
                url = self._base.join(URL(value))
                if url.origin() == self._base.origin() and not url.user:
                    return str(url.with_fragment(None))
            except ValueError:
                continue
        return None

    def _folder(
        self,
        node: _Node,
        *,
        title: str | None = None,
        thumb: str | None = None,
        media_class: MediaClass = MediaClass.DIRECTORY,
        children: list[BrowseMedia] | None = None,
    ) -> BrowseMedia:
        return BrowseMedia(
            media_class=media_class,
            media_content_id=node.encode(),
            media_content_type=_FOLDER_TYPE,
            title=title or self._label(node.kind),
            can_play=False,
            can_expand=True,
            can_search=node.kind in ("root", "movies", "series"),
            thumbnail=thumb,
            children=children,
        )

    def _title(self, row: dict[str, Any], fallback: str) -> str:
        title = row.get("title") or row.get("name")
        return title[:250] if isinstance(title, str) and title else fallback

    def _item(
        self, row: dict[str, Any], default_kind: str | None = None
    ) -> BrowseMedia | None:
        content_id = row.get("content_id")
        if not isinstance(content_id, str) or not _CATALOGUE_ID.fullmatch(content_id):
            return None
        kind = row.get("type") or default_kind
        title = self._title(row, content_id)
        thumb = self._thumbnail(row)
        if kind == "series":
            return self._folder(
                _Node("show", content_id),
                title=title,
                thumb=thumb,
                media_class=MediaClass.TV_SHOW,
            )
        if kind == "episode":
            season, episode = row.get("season_number"), row.get("episode_number")
            if type(season) is int and type(episode) is int:
                title = f"S{season:02}E{episode:02} · {title}"
            media_class, media_type = MediaClass.EPISODE, MediaType.EPISODE
        elif kind == "movie":
            year = row.get("year")
            if type(year) is int and year > 0:
                title = f"{title} ({year})"
            media_class, media_type = MediaClass.MOVIE, MediaType.MOVIE
        else:
            return None
        return BrowseMedia(
            media_class=media_class,
            media_content_id=content_id,
            media_content_type=media_type,
            title=title,
            can_play=True,
            can_expand=False,
            thumbnail=thumb,
        )

    def _titles(
        self, payload: dict[str, Any], default_kind: str | None = None
    ) -> list[BrowseMedia]:
        return [
            item for row in _items(payload) if (item := self._item(row, default_kind))
        ]

    def _collection(self, row: dict[str, Any], library: str = "") -> BrowseMedia | None:
        ref = row.get("id") or row.get("collection_id")
        if not isinstance(ref, str) or not _CATALOGUE_ID.fullmatch(ref):
            return None
        kind = "server_collection" if library else "personal_collection"
        return self._folder(
            _Node(kind, ref, library),
            title=self._title(row, self._label(kind)),
            thumb=self._thumbnail(row),
        )

    async def async_browse(
        self, content_type: str | None, content_id: str | None
    ) -> BrowseMedia:
        node = _Node.from_request(content_type, content_id)
        try:
            children = await self._async_children(node)
        except SiloPermissionError as err:
            raise BrowseError(
                "Silo denied catalogue access for this profile. "
                "Check the API key's permissions and profile settings."
            ) from err
        except SiloError as err:
            raise BrowseError("The Silo catalogue could not be loaded.") from err
        title = (
            f"{self._label('season')} {int(node.qualifier)}"
            if node.kind == "season"
            else None
        )
        return self._folder(node, title=title, children=children)

    async def _async_children(self, node: _Node) -> list[BrowseMedia]:
        kind = node.kind
        if kind == "root":
            return [
                self._folder(_Node(item))
                for item in ("movies", "series", "recent", "collections")
            ]
        if kind == "collections":
            return [self._folder(_Node(item)) for item in ("personal", "server")]

        client, profile = self._client, self._profile_id
        if kind in ("personal", "server"):
            payload = await client.async_catalogue_collections(
                profile, server=kind == "server"
            )
            if kind == "personal":
                return [
                    item for row in _items(payload) if (item := self._collection(row))
                ]
            libraries = payload.get("libraries")
            if not isinstance(libraries, list):
                raise SiloError("Missing Silo server collection libraries")
            children = []
            for library in libraries:
                if not isinstance(library, dict):
                    continue
                library_id = str(library.get("library_id", ""))
                collections = library.get("collections")
                if not re.fullmatch(r"[0-9]{1,10}", library_id) or not isinstance(
                    collections, list
                ):
                    continue
                children.extend(
                    item
                    for row in collections
                    if isinstance(row, dict)
                    and (item := self._collection(row, library_id))
                )
            return children
        if kind == "show":
            payload = await client.async_catalogue_seasons(profile, node.item)
            return [
                self._folder(
                    _Node("season", node.item, str(season)),
                    title=self._title(row, f"{self._label('season')} {season}"),
                    thumb=self._thumbnail(row),
                    media_class=MediaClass.SEASON,
                )
                for row in _items(payload)
                if type(season := row.get("season_number")) is int
                and 0 <= season < 10**10
            ]

        params: dict[str, Any] = {"limit": _PAGE_SIZE}
        if node.cursor:
            params["cursor"] = node.cursor
        default_kind = None
        if kind == "season":
            payload = await client.async_catalogue_episodes(
                profile, node.item, int(node.qualifier)
            )
            return self._titles(payload, "episode")
        params["sort"] = "-added_at" if kind == "recent" else "title"
        if kind in ("movies", "series"):
            default_kind = "movie" if kind == "movies" else "series"
            params["type"] = default_kind
        elif kind in ("personal_collection", "server_collection"):
            params.update(
                collection_id=node.item,
                source="user" if kind == "personal_collection" else "library",
            )
            if kind == "server_collection":
                params["library_id"] = node.qualifier
        payload = await client.async_catalogue_page(profile, **params)
        children = self._titles(payload, default_kind)
        if (cursor := _next_cursor(payload)) and cursor != node.cursor:
            children.append(
                self._folder(replace(node, cursor=cursor), title=self._label("next"))
            )
        return children

    async def async_search(self, query: SearchMediaQuery) -> SearchMedia:
        term = query.search_query.strip()
        if not term:
            return SearchMedia(result=[])
        try:
            node = _Node.from_request(query.media_content_type, query.media_content_id)
            classes = query.media_filter_classes
            kinds = [
                kind
                for kind, media_class, folder in (
                    ("movie", MediaClass.MOVIE, "movies"),
                    ("series", MediaClass.TV_SHOW, "series"),
                )
                if node.kind in ("root", folder)
                and (not classes or media_class in classes)
            ]
            pages = await asyncio.gather(
                *(
                    self._client.async_catalogue_page(
                        self._profile_id,
                        type=kind,
                        q=term[:200],
                        sort="title",
                        limit=_PAGE_SIZE,
                    )
                    for kind in kinds
                )
            )
            return SearchMedia(
                result=[
                    item
                    for kind, page in zip(kinds, pages, strict=True)
                    for item in self._titles(page, kind)
                ]
            )
        except (SiloError, BrowseError) as err:
            raise SearchError(
                "The Silo catalogue search could not be completed."
            ) from err
