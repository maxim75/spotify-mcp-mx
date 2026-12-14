"""Catalog lookup tools: search, tracks, artists and albums."""

from __future__ import annotations

from typing import TYPE_CHECKING

from mcp.server.mcpserver import Context  # noqa: TC002 - the SDK injects by runtime type

from ..logging_utils import log_tool_execution
from ..models import AlbumInfo, ArtistInfo, SearchResults, Track, TrackList
from ..parsing import parse_album, parse_artist, parse_track
from ..server import READ_ONLY, SPOTIFY_ICON, mcp, run_tool

if TYPE_CHECKING:
    import spotipy


@mcp.tool(
    title="Search Spotify",
    annotations=READ_ONLY,
    icons=[SPOTIFY_ICON],
)
@log_tool_execution
async def search_music(
    query: str,
    qtype: str = "track",
    limit: int = 10,
    offset: int = 0,
    year: str | None = None,
    year_range: str | None = None,
    genre: str | None = None,
    artist: str | None = None,
    album: str | None = None,
    ctx: Context | None = None,
) -> SearchResults:
    """Search Spotify for tracks, albums, artists, or playlists.

    Args:
        query: Search query
        qtype: Type ('track', 'album', 'artist', 'playlist')
        limit: Max results per page (1-50, default 10)
        offset: Number of results to skip for pagination (default 0)
        year: Filter by year (e.g., '2024')
        year_range: Filter by year range (e.g., '2020-2024')
        genre: Filter by genre (e.g., 'electronic', 'hip-hop')
        artist: Filter by artist name
        album: Filter by album name

    Returns:
        SearchResults with 'items' (list of tracks) and pagination info ('total', 'limit', 'offset')

    Note: Filters use Spotify's search syntax. For large result sets, use offset to paginate.
    Example: query='love', year='2024', genre='pop' searches for 'love year:2024 genre:pop'
    """

    def work(client: spotipy.Spotify, scope: str) -> SearchResults:
        clamped_limit = max(1, min(50, limit))

        filters = [
            ("artist", artist),
            ("album", album),
            ("year", year),
            ("year", year_range),
            ("genre", genre),
        ]
        full_query = " ".join([query, *(f"{field}:{value}" for field, value in filters if value)])

        result = client.search(q=full_query, type=qtype, limit=clamped_limit, offset=offset)

        section = result.get(f"{qtype}s", {})
        # Spotify can return null entries in items (e.g. removed content), so drop them.
        items = [item for item in section.get("items") or [] if item]
        if qtype == "track":
            tracks = [parse_track(item) for item in items]
        else:
            # Convert other types to track-like format for consistency
            tracks = [
                Track(
                    name=item["name"],
                    id=item["id"],
                    artist=(
                        item["name"]
                        if qtype == "artist"
                        else item.get("artists", [{}])[0].get("name", "Unknown")
                    ),
                    external_urls=item.get("external_urls"),
                )
                for item in items
            ]

        return SearchResults(
            items=tracks,
            total=section.get("total", 0),
            limit=section.get("limit", clamped_limit),
            offset=section.get("offset", offset),
            next=section.get("next"),
            previous=section.get("previous"),
        )

    return await run_tool(ctx, work)


@mcp.tool(
    title="Get Track Info",
    annotations=READ_ONLY,
    icons=[SPOTIFY_ICON],
)
@log_tool_execution
async def get_track_info(track_ids: str | list[str], ctx: Context | None = None) -> TrackList:
    """Get detailed information about one or more Spotify tracks.

    Args:
        track_ids: Single track ID or list of track IDs (up to 50)

    Returns:
        TrackList with 'tracks' containing track metadata including release_date.
        For single ID, returns {'tracks': [track]}.

    Note: Batch lookup is much more efficient - 50 tracks = 1 API call instead of 50.
    """

    def work(client: spotipy.Spotify, scope: str) -> TrackList:
        ids = [track_ids] if isinstance(track_ids, str) else track_ids

        if len(ids) > 50:
            raise ValueError("Maximum 50 track IDs per request (Spotify API limit)")

        if len(ids) == 1:
            result = client.track(ids[0])
            tracks = [parse_track(result)]
        else:
            result = client.tracks(ids)
            tracks = [parse_track(item) for item in result.get("tracks", []) if item]

        return TrackList(tracks=tracks)

    return await run_tool(ctx, work)


@mcp.tool(
    title="Get Artist Info",
    annotations=READ_ONLY,
    icons=[SPOTIFY_ICON],
)
@log_tool_execution
async def get_artist_info(artist_id: str, ctx: Context | None = None) -> ArtistInfo:
    """Get detailed information about a Spotify artist.

    Args:
        artist_id: Spotify artist ID
    Returns:
        ArtistInfo with the artist and their top tracks
    """

    def work(client: spotipy.Spotify, scope: str) -> ArtistInfo:
        result = client.artist(artist_id)
        top_tracks = client.artist_top_tracks(artist_id)

        artist = parse_artist(result)
        tracks = [parse_track(track) for track in top_tracks.get("tracks", [])[:10]]

        return ArtistInfo(artist=artist, top_tracks=tracks)

    return await run_tool(ctx, work)


@mcp.tool(
    title="Get Album Info",
    annotations=READ_ONLY,
    icons=[SPOTIFY_ICON],
)
@log_tool_execution
async def get_album_info(album_id: str, ctx: Context | None = None) -> AlbumInfo:
    """Get detailed information about a Spotify album.

    Args:
        album_id: Spotify album ID

    Returns:
        AlbumInfo with album metadata (release_date, label) and its tracks
    """

    def work(client: spotipy.Spotify, scope: str) -> AlbumInfo:
        result = client.album(album_id)
        # The album embeds only its first page of tracks (50), so follow the rest.
        page = result.get("tracks") or {}
        items = list(page.get("items") or [])
        while page.get("next"):
            page = client.next(page) or {}
            items.extend(page.get("items") or [])

        return AlbumInfo(
            album=parse_album(result),
            # Album track items carry no album of their own, so fill in the parent.
            tracks=[parse_track(item | {"album": result}) for item in items if item],
        )

    return await run_tool(ctx, work)
