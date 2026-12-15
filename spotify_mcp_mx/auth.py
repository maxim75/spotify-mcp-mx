"""Per-request authentication.

This server holds no Spotify credentials of its own. Every caller supplies their
own on every request, and each tool call gets a freshly built client that is
dropped as soon as the call returns. spotipy holds the access token on the
``spotipy.Spotify`` instance itself (``self._auth``) and attaches it fresh to
the headers of every request that instance makes, so keeping clients per-call
(rather than caching one per caller) means one caller's token can never serve
another's request.

``spotipy.oauth2.SpotifyOAuth`` is deliberately unused: its default cache
handler writes a ``.cache`` token file to disk, which is exactly the credential
storage this server must not do. Passing ``auth=<token>`` to ``spotipy.Spotify``
bypasses all of it.
"""

from __future__ import annotations

import hashlib
import logging
import threading
import time
from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import requests
import spotipy
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from .errors import (
    MissingCredentialsError,
    SpotifyMCPError,
    SpotifyMCPErrorCode,
    TokenRefreshError,
)

# spotipy logs the full request, including the `Authorization: Bearer <token>`
# header, at DEBUG level. Root defaults to WARNING so this is latent today, but
# any operator who flips on DEBUG logging (e.g. `logging.basicConfig(level=
# logging.DEBUG)`) would otherwise dump every caller's access token to logs.
# This module owns the "no credential in any log record" invariant, so the
# defense belongs here rather than relying on every deployment's log config.
logging.getLogger("spotipy").setLevel(logging.INFO)

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping

__all__ = [
    "CLIENT_ID_HEADER",
    "CLIENT_SECRET_HEADER",
    "REFRESH_TOKEN_HEADER",
    "RETRY_STATUS_CODES",
    "Credentials",
    "access_token_for",
    "credentials_from_headers",
    "reset_token_cache",
    "spotify_for",
]

CLIENT_ID_HEADER = "X-Spotify-Client-Id"
CLIENT_SECRET_HEADER = "X-Spotify-Client-Secret"
REFRESH_TOKEN_HEADER = "X-Spotify-Refresh-Token"

TOKEN_URL = "https://accounts.spotify.com/api/token"  # nosec B105 - a URL, not a secret

# Retry transient server errors but never 429. Since July 2026 Spotify counts
# quota per developer account, so retrying a QUOTA_EXCEEDED 429 burns the pool
# for every app the caller owns; surface it and let them back off.
#
# spotipy only builds a Retry from `status_forcelist` inside its own
# `_build_session()`, which it skips whenever a caller (us) passes in a ready
# `requests_session`. Passing `status_forcelist` to `spotipy.Spotify(...)` is
# therefore inert — it is stored on the instance and never consulted. The
# retry behaviour actually comes from the `Retry` mounted on `_SHARED_POOL`
# below, built from this same tuple; the kwarg on `spotipy.Spotify(...)` is
# kept only as documentation of intent.
RETRY_STATUS_CODES = (500, 502, 503, 504)

# Refresh a little early so a token cannot expire in flight.
EXPIRY_SKEW_SECONDS = 60

MAX_CACHED_TOKENS = 512

_MISSING_MESSAGE = (
    f"No Spotify credentials supplied. Send {CLIENT_ID_HEADER}, {CLIENT_SECRET_HEADER} "
    f"and {REFRESH_TOKEN_HEADER} on every request to this server, or an "
    f"'Authorization: Bearer <access token>' header. This server stores no credentials."
)


@dataclass(frozen=True)
class Credentials:
    """One caller's credentials, valid for the lifetime of a single request."""

    client_id: str = ""
    client_secret: str = field(default="", repr=False)
    refresh_token: str = field(default="", repr=False)
    access_token: str | None = field(default=None, repr=False)

    @property
    def cache_scope(self) -> str:
        """Key for anything memoised per Spotify app (see spotify_api regime memo).

        The three-header form scopes on the client id. The bearer form has no
        client id, but callers must still not collide with one another — two
        different bearer tokens must land in two different regime-memo
        buckets — so it scopes on an opaque digest of the token instead. The
        raw token is never returned here.
        """
        if self.access_token:
            return hashlib.sha256(self.access_token.encode()).hexdigest()[:16]
        return self.client_id


def _header(headers: Mapping[str, str], name: str) -> str:
    wanted = name.lower()
    for key, value in headers.items():
        if key.lower() == wanted:
            return (value or "").strip()
    return ""


def credentials_from_headers(headers: Mapping[str, str] | None) -> Credentials:
    """Pull the caller's Spotify credentials out of *headers*.

    Raises:
        MissingCredentialsError: if neither the three-header form nor a bearer
            access token is present. The message names the expected headers and
            never echoes a supplied value.
    """
    headers = headers or {}

    client_id = _header(headers, CLIENT_ID_HEADER)
    client_secret = _header(headers, CLIENT_SECRET_HEADER)
    refresh_token = _header(headers, REFRESH_TOKEN_HEADER)
    if client_id and client_secret and refresh_token:
        return Credentials(
            client_id=client_id, client_secret=client_secret, refresh_token=refresh_token
        )

    authorization = _header(headers, "Authorization")
    parts = authorization.split(None, 1)
    if len(parts) == 2 and parts[0].lower() == "bearer":
        return Credentials(access_token=parts[1])

    raise MissingCredentialsError(_MISSING_MESSAGE)


# --- token exchange and cache --------------------------------------------

_TOKEN_CACHE: OrderedDict[str, tuple[str, float]] = OrderedDict()
_CACHE_LOCK = threading.Lock()


def reset_token_cache() -> None:
    """Drop every cached access token. Test seam; never called in production."""
    with _CACHE_LOCK:
        _TOKEN_CACHE.clear()


def _cache_key(creds: Credentials) -> str:
    # Includes client_secret: a cache key of only (client_id, refresh_token)
    # would let a caller who supplies the right id and refresh token but the
    # WRONG secret be served a token that a different, correctly-authenticated
    # caller warmed — skipping client authentication entirely for the life of
    # that cache entry.
    identity = "\0".join((creds.client_id, creds.client_secret, creds.refresh_token))
    return hashlib.sha256(identity.encode()).hexdigest()


def _post_token(url: str, **kwargs: Any) -> Any:
    """Seam for tests. Real calls go out over the token pool (see _TOKEN_POOL)."""
    return _session_on(_TOKEN_POOL).post(url, timeout=10, **kwargs)


def _exchange(creds: Credentials) -> tuple[str, float]:
    try:
        response = _post_token(
            TOKEN_URL,
            data={"grant_type": "refresh_token", "refresh_token": creds.refresh_token},
            auth=(creds.client_id, creds.client_secret),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
    except requests.RequestException as exc:
        # Unreachable, timed out, or still answering 5xx after every retry.
        raise SpotifyMCPError(
            SpotifyMCPErrorCode.API_UNAVAILABLE,
            "Spotify's login service is unavailable",
            suggestion="Try again in a few minutes",
        ) from exc

    # Neither says anything about the credentials, so don't blame them below.
    if response.status_code == 429 or response.status_code >= 500:
        raise spotipy.SpotifyException(
            response.status_code, -1, "Token exchange failed", headers=response.headers
        )

    try:
        payload = response.json()
    except ValueError:
        payload = {}

    if response.status_code != 200 or "access_token" not in payload:
        # Report Spotify's own error words, never the credentials that produced them.
        detail = payload.get("error_description") or payload.get("error") or "unknown error"
        raise TokenRefreshError(
            f"Spotify rejected the refresh token ({response.status_code}): {detail}. "
            f"Check {CLIENT_ID_HEADER}, {CLIENT_SECRET_HEADER} and {REFRESH_TOKEN_HEADER}."
        )

    expires_in = int(payload.get("expires_in", 3600))
    return payload["access_token"], time.monotonic() + expires_in - EXPIRY_SKEW_SECONDS


def access_token_for(creds: Credentials) -> str:
    """Return a usable access token for *creds*, exchanging and caching as needed.

    Blocking. Only ever call this from a worker thread.
    """
    if creds.access_token:
        return creds.access_token

    key = _cache_key(creds)
    now = time.monotonic()

    with _CACHE_LOCK:
        entry = _TOKEN_CACHE.get(key)
        if entry is not None:
            token, expires_at = entry
            if expires_at > now:
                _TOKEN_CACHE.move_to_end(key)
                return token
            del _TOKEN_CACHE[key]

    # Exchange outside the lock: a slow Spotify response must not block every
    # other caller's cache lookup. A concurrent duplicate exchange is harmless.
    token, expires_at = _exchange(creds)

    with _CACHE_LOCK:
        _TOKEN_CACHE[key] = (token, expires_at)
        _TOKEN_CACHE.move_to_end(key)
        while len(_TOKEN_CACHE) > MAX_CACHED_TOKENS:
            _TOKEN_CACHE.popitem(last=False)

    return token


# --- connection pooling ---------------------------------------------------


class _SharedPoolAdapter(HTTPAdapter):
    """An adapter whose connection pool outlives the sessions that mount it.

    ``Session.close()`` closes every adapter it holds. Each tool call gets its
    own short-lived session, so the default behaviour would discard the pool
    with it and every call would pay a fresh TCP and TLS handshake. Closing is
    a no-op here: the pool is process-wide and dies with the process.
    """

    def close(self) -> None:  # pragma: no cover - trivial override
        pass


def _retry_for(methods: frozenset[str]) -> Retry:
    """The retry policy both pools use; only the retry-eligible *methods* differ."""
    return Retry(
        total=3,
        status=3,
        read=False,
        backoff_factor=0.3,
        status_forcelist=RETRY_STATUS_CODES,
        allowed_methods=methods,
        # Otherwise urllib3 also retries any 429 that carries Retry-After,
        # whatever the forcelist says, and sleeps for as long as it asks.
        respect_retry_after_header=False,
    )


# Shared across every *spotipy* call (playback, playlists, library writes,
# ...). Safe precisely because a connection pool is keyed by host, not by
# credential: it holds sockets to api.spotify.com and nothing about who is
# calling. urllib3's PoolManager is thread-safe, which matters because tool
# calls run on anyio worker threads.
#
# The Retry lives here, not on spotipy.Spotify(...), where it would be inert
# (see the note on RETRY_STATUS_CODES above).
#
# The eligible methods are set explicitly to GET, HEAD, OPTIONS, TRACE and DELETE.
# This pool is mounted on every per-call spotipy client, and spotipy issues
# POST for genuine writes — add_to_queue, add_tracks_to_playlist,
# create_playlist. A POST that reached Spotify and succeeded but returned a
# 502/503/504 from a gateway on the way back would, if retried, duplicate
# that write, so POST is excluded. PUT is excluded too, even though urllib3's
# default retry set includes it: spotipy's PUT calls are mixed. save_tracks
# (PUT me/library) is idempotent, but playlist_reorder_items (PUT
# playlists/{id}/items) is not — replaying a reorder after Spotify already
# applied it moves a *different* block of tracks and can scramble the
# playlist, and reorder's snapshot_id guard is optional and usually absent.
# One non-idempotent, user-data-corrupting write outweighs retry coverage on
# an idempotent one, so PUT stays off the whole pool. DELETE stays eligible
# because both DELETE call sites (playlist_remove_items,
# remove_saved_tracks) remove specific named URIs, so a replay is a no-op.
_SHARED_POOL = _SharedPoolAdapter(
    pool_connections=4,
    pool_maxsize=32,
    max_retries=_retry_for(frozenset(["GET", "HEAD", "OPTIONS", "TRACE", "DELETE"])),
)

# The refresh-token exchange is its own, separate pool. It is safely
# repeatable — a retried POST here re-submits the same refresh_token and
# either gets back the same class of result or a fresh access token, never a
# duplicated side effect — so POST is explicitly retry-eligible. This MUST
# stay separate from _SHARED_POOL: that pool is mounted on every spotipy
# client and deliberately excludes POST (see the comment above) precisely
# because a duplicated write there is a real user-visible bug. Merging the
# two pools would silently re-enable POST retries for every spotipy write.
_TOKEN_POOL = _SharedPoolAdapter(
    pool_connections=2,
    pool_maxsize=8,
    max_retries=_retry_for(frozenset(["POST"])),
)


def _session_on(pool: _SharedPoolAdapter) -> requests.Session:
    """Return a fresh session that borrows one of the process-wide connection pools."""
    session = requests.Session()
    session.mount("https://", pool)
    session.mount("http://", pool)
    return session


@contextmanager
def spotify_for(headers: Mapping[str, str] | None) -> Iterator[tuple[spotipy.Spotify, str]]:
    """Yield ``(client, cache_scope)`` built from one request's headers.

    Blocking — it may perform a token exchange. Only ever enter this from a
    worker thread; ``server.run_tool`` is the sole caller.

    The client and its session are per-call, but connections are pooled
    process-wide. The split matters: the access token is held on the
    ``spotipy.Spotify`` instance and attached to each request's headers as it
    is made, so sharing one *client* between callers would let a second
    caller's token serve a first caller's request. Sharing only the pool
    (keyed by host, not by credential) keeps credentials strictly per-call
    while still reusing sockets.
    """
    creds = credentials_from_headers(headers)
    token = access_token_for(creds)
    session = _session_on(_SHARED_POOL)
    client = spotipy.Spotify(
        auth=token,
        requests_session=session,
        status_forcelist=RETRY_STATUS_CODES,
        # anyio.to_thread.run_sync is non-cancellable and its default limiter
        # caps the worker pool at 40 threads. Without a timeout, one hung
        # api.spotify.com socket blocks its thread forever; 40 such calls
        # would permanently exhaust the pool and stall the server for every
        # caller. `_post_token` already bounds the token exchange the same way.
        requests_timeout=10,
    )
    try:
        yield client, creds.cache_scope
    finally:
        session.close()
