"""TypedDicts for the Spotify Web API response shapes this server consumes.

spotipy returns untyped ``dict`` objects (typed as ``Any``), so these only
describe the *subset* of fields the tools actually read. Fields the code
treats as optional are covered by ``total=False``; keys that are always present
are marked ``Required``.
"""

from __future__ import annotations

from typing import Required, TypedDict


class ExternalUrls(TypedDict, total=False):
    spotify: str


class ArtistRef(TypedDict, total=False):
    """An artist as referenced inside a track/album (name always present)."""

    name: Required[str]
    id: str


class AlbumRef(TypedDict, total=False):
    """An album as referenced inside a track (name always present)."""

    name: Required[str]
    id: str
    release_date: str


class Followers(TypedDict, total=False):
    total: int


class TrackObject(TypedDict, total=False):
    name: Required[str]
    id: Required[str]
    artists: list[ArtistRef]
    album: AlbumRef
    release_date: str
    duration_ms: int
    popularity: int
    external_urls: ExternalUrls


class ArtistObject(TypedDict, total=False):
    name: Required[str]
    id: Required[str]
    genres: list[str]
    popularity: int
    followers: Followers


class AlbumObject(TypedDict, total=False):
    name: Required[str]
    id: Required[str]
    artists: list[ArtistRef]
    release_date: str
    release_date_precision: str
    total_tracks: int
    album_type: str
    label: str
    genres: list[str]
    popularity: int
    external_urls: ExternalUrls
    tracks: TrackPage


class PlaylistOwner(TypedDict, total=False):
    display_name: str
    id: str


class TrackPage(TypedDict, total=False):
    """A paging object whose items are (or wrap) tracks."""

    total: int
    items: list[TrackObject]


class PlaylistObject(TypedDict, total=False):
    name: Required[str]
    id: Required[str]
    owner: PlaylistOwner
    description: str
    public: bool
    tracks: TrackPage
