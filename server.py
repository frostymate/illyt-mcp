"""
MCP Server – direct port of the illyt FastAPI backend (main.py).

Exposes the same download, metadata-enrichment and album-art workflows
as agentic MCP tools so Copilot / any MCP client can drive them.

Tools:
  - download_youtube:  Download audio from a YouTube video or playlist URL
  - download_song:     Search by song title (+ optional artist), download with metadata
  - download_album:    Search by album name, download all tracks with metadata
"""

import os
import glob
import io
import re
import shutil
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Optional
from urllib.parse import quote_plus

import httpx
from mcp.server.fastmcp import FastMCP
from yt_dlp import YoutubeDL


class _NullLogger:
    """Discard all yt-dlp log output so nothing leaks to stdout/stderr,
    which would corrupt the MCP stdio transport."""
    def debug(self, msg): pass
    def info(self, msg): pass
    def warning(self, msg): pass
    def error(self, msg): pass


@contextmanager
def _suppress_stdio():
    """Temporarily redirect stdout/stderr to devnull so stray prints
    from yt-dlp or ffmpeg cannot corrupt the MCP JSON-RPC stream."""
    real_stdout, real_stderr = sys.stdout, sys.stderr
    sys.stdout = io.StringIO()
    sys.stderr = io.StringIO()
    try:
        yield
    finally:
        sys.stdout = real_stdout
        sys.stderr = real_stderr

# ── Config (mirrors main.py) ───────────────────────────────────────────────
_repo_root = Path(__file__).resolve().parent.parent
DOWNLOAD_ROOT = Path(
    os.getenv("ILLYT_DOWNLOAD_ROOT", str(_repo_root / "downloads" / "downloads"))
).expanduser().resolve()
DOWNLOAD_ROOT.mkdir(parents=True, exist_ok=True)

COOKIES_FILE = Path(os.getenv("COOKIES_FILE", str(_repo_root / "cookies.txt")))

# Same suffix list used throughout the backend for title cleaning
_TITLE_SUFFIXES = [
    "(Official Video)",
    "(Official Audio)",
    "(Audio)",
    "(Lyrics)",
    "(Official Music Video)",
    "(Official Lyric Video)",
    "[Official Video]",
    "[Official Audio]",
    "(Remastered)",
    "(Visualizer)",
]

mcp = FastMCP(
    "illyt-downloader",
    instructions=(
        "Download music and audio. Use this tool when the user asks to download "
        "a song, track, album, playlist, or YouTube/YouTube Music URL. "
        "Handles requests like 'download [song] by [artist]', "
        "'download [album] album by [artist]', 'download this URL', "
        "'get me [song/album]', or 'rip audio from [URL]'. "
        "Downloads audio with correct metadata (artist, title, album, track number, genre) "
        "and embedded album art. Supports mp3, m4a, flac, opus, and wav."
    ),
)


# ── Helpers (1-to-1 from main.py) ──────────────────────────────────────────


def _safe_filename(s: str) -> str:
    """Sanitise a string for use as a filename.
    Preserves common music characters (+, &, ', (), .) while removing
    filesystem-unsafe characters (/, \\, :, *, ?, \", <, >, |).
    Collapses multiple spaces into one."""
    s = "".join(c for c in s if c.isalnum() or c in " -_+&'().,!")
    s = re.sub(r"\s+", " ", s).strip()
    return s or "Unknown"


def _clean_title(title: str) -> str:
    """Strip common YouTube suffixes – same list as the backend search/playlist enrichment."""
    for suffix in _TITLE_SUFFIXES:
        title = title.replace(suffix, "").strip()
    return title


def _parse_artist_title(video_title: str, uploader: str = "") -> tuple[str, str]:
    """Parse 'Artist - Title' from a YouTube video title, same as backend."""
    parts = video_title.split(" - ", 1)
    if len(parts) == 2:
        artist, title = parts[0].strip(), parts[1].strip()
    else:
        artist, title = uploader, video_title
    title = _clean_title(title)
    return artist, title


def _itunes_search(query: str, entity: str = "song", limit: int = 1) -> list[dict]:
    """iTunes Search API lookup – same params as backend /album-art endpoint."""
    try:
        with httpx.Client(timeout=10) as client:
            resp = client.get(
                "https://itunes.apple.com/search",
                params={"term": query, "media": "music", "entity": entity, "limit": limit},
            )
            if resp.status_code == 200:
                return resp.json().get("results", [])
    except Exception:
        pass
    return []


def _itunes_lookup(query: str) -> dict | None:
    """Return first song hit or None."""
    hits = _itunes_search(query, entity="song", limit=1)
    return hits[0] if hits else None


def _itunes_album_tracks(album: str, artist: str = "") -> list[dict]:
    """Look up album then fetch all its tracks – same two-step as backend.
    Searches multiple results and picks the one whose artist best matches."""
    query = f"{artist} {album}".strip()
    try:
        with httpx.Client(timeout=10) as client:
            resp = client.get(
                "https://itunes.apple.com/search",
                params={"term": query, "media": "music", "entity": "album", "limit": 10},
            )
            if resp.status_code != 200:
                return []
            albums = resp.json().get("results", [])
            if not albums:
                return []

            # Pick the album whose name AND artist best match
            album_lower = album.lower()
            chosen = None

            # First pass: match both album name and artist
            if artist:
                artist_lower = artist.lower()
                for a in albums:
                    a_name = a.get("collectionName", "").lower()
                    a_artist = a.get("artistName", "").lower()
                    if album_lower in a_name and artist_lower in a_artist:
                        chosen = a
                        break

            # Second pass: match album name only
            if not chosen:
                for a in albums:
                    a_name = a.get("collectionName", "").lower()
                    if album_lower in a_name:
                        chosen = a
                        break

            # No album name match → return empty so we fall back to Deezer/YouTube
            if not chosen:
                return []

            collection_id = chosen["collectionId"]

            resp2 = client.get(
                "https://itunes.apple.com/lookup",
                params={"id": collection_id, "entity": "song"},
            )
            if resp2.status_code != 200:
                return []
            results = resp2.json().get("results", [])
            tracks = [r for r in results if r.get("wrapperType") == "track"]
            # Verify the artist actually matches (reject cover albums)
            if artist and tracks:
                track_artist = tracks[0].get("artistName", "").lower()
                if artist.lower() not in track_artist and track_artist not in artist.lower():
                    return []  # Force fallback to YouTube
            return tracks
    except Exception:
        return []


def _artwork_hires(url: str) -> str:
    """Swap iTunes 100x100 → 600x600 – same as backend."""
    return url.replace("100x100bb", "600x600bb") if url else ""


def _release_year(date_str: str) -> str | None:
    """Extract year from iTunes releaseDate like '1983-10-31T12:00:00Z'."""
    if date_str and len(date_str) >= 4:
        return date_str[:4]
    return None


# ── Deezer API helpers (free, no key required) ─────────────────────────────


def _deezer_search(query: str, limit: int = 1) -> list[dict]:
    """Search Deezer for tracks. Returns raw Deezer result dicts."""
    try:
        with httpx.Client(timeout=10) as client:
            resp = client.get(
                "https://api.deezer.com/search",
                params={"q": query, "limit": limit},
            )
            if resp.status_code == 200:
                return resp.json().get("data", [])
    except Exception:
        pass
    return []


def _deezer_lookup(query: str) -> dict | None:
    """Return first Deezer track hit or None."""
    hits = _deezer_search(query, limit=1)
    return hits[0] if hits else None


def _deezer_album_tracks(album: str, artist: str = "") -> list[dict]:
    """Search Deezer for an album, fetch its tracks.
    Returns list of track dicts with fields normalised to iTunes-like keys
    so the rest of the code can use either source interchangeably."""
    query = f"{artist} {album}".strip()
    try:
        with httpx.Client(timeout=10) as client:
            resp = client.get(
                "https://api.deezer.com/search/album",
                params={"q": query, "limit": 10},
            )
            if resp.status_code != 200:
                return []
            albums = resp.json().get("data", [])
            if not albums:
                return []

            # Pick the album whose name AND artist best match
            album_lower = album.lower()
            chosen = None

            # First pass: match both album name and artist
            if artist:
                artist_lower = artist.lower()
                for a in albums:
                    a_title = a.get("title", "").lower()
                    a_artist_name = a.get("artist", {}).get("name", "").lower()
                    if album_lower in a_title and artist_lower in a_artist_name:
                        chosen = a
                        break

            # Second pass: match album name only
            if not chosen:
                for a in albums:
                    a_title = a.get("title", "").lower()
                    if album_lower in a_title:
                        chosen = a
                        break

            # No album name match → return empty so we fall back to YouTube
            if not chosen:
                return []

            # Verify artist match
            chosen_artist = chosen.get("artist", {}).get("name", "")
            if artist and artist.lower() not in chosen_artist.lower() and chosen_artist.lower() not in artist.lower():
                return []

            album_id = chosen["id"]
            album_title = chosen.get("title", album)
            cover_xl = chosen.get("cover_xl", chosen.get("cover_big", ""))

            # Fetch tracks
            resp2 = client.get(f"https://api.deezer.com/album/{album_id}/tracks")
            if resp2.status_code != 200:
                return []
            tracks_data = resp2.json().get("data", [])

            # Also fetch full album info for genre/date
            resp3 = client.get(f"https://api.deezer.com/album/{album_id}")
            album_info = resp3.json() if resp3.status_code == 200 else {}
            genre_name = ""
            if album_info.get("genres", {}).get("data"):
                genre_name = album_info["genres"]["data"][0].get("name", "")
            release_date = album_info.get("release_date", "")

            # Normalise to iTunes-like keys for compatibility
            normalised = []
            for t in tracks_data:
                normalised.append({
                    "trackName": t.get("title", ""),
                    "artistName": t.get("artist", {}).get("name", chosen_artist),
                    "collectionName": album_title,
                    "trackNumber": t.get("track_position"),
                    "discNumber": t.get("disk_number", 1),
                    "primaryGenreName": genre_name,
                    "releaseDate": release_date,
                    "artworkUrl100": cover_xl,  # already hi-res
                    "_source": "deezer",
                })
            return normalised
    except Exception:
        return []


def _deezer_to_itunes_format(hit: dict) -> dict:
    """Convert a Deezer track result to iTunes-like dict for interoperability."""
    return {
        "trackName": hit.get("title", ""),
        "artistName": hit.get("artist", {}).get("name", ""),
        "collectionName": hit.get("album", {}).get("title", ""),
        "artworkUrl100": hit.get("album", {}).get("cover_xl", hit.get("album", {}).get("cover_big", "")),
        "primaryGenreName": "",  # not in search results
        "releaseDate": "",
        "trackNumber": None,
        "discNumber": None,
        "_source": "deezer",
    }


def _metadata_lookup(query: str) -> dict | None:
    """Unified metadata lookup: try iTunes first, fall back to Deezer."""
    hit = _itunes_lookup(query)
    if hit:
        return hit
    dz = _deezer_lookup(query)
    if dz:
        return _deezer_to_itunes_format(dz)
    return None


def _album_tracks_lookup(album: str, artist: str = "") -> list[dict]:
    """Unified album tracks lookup: try iTunes first, fall back to Deezer."""
    tracks = _itunes_album_tracks(album, artist)
    if tracks:
        return tracks
    return _deezer_album_tracks(album, artist)


# ── Cover art download + square-crop (exact backend flow) ──────────────────


def _download_and_crop_cover(url: str, dest_dir: Path) -> str | None:
    """
    Download album art and square-crop via ffmpeg.
    Mirrors extract_audio_with_metadata's album art handling exactly:
      - save to temp file
      - ffmpeg crop=min(iw,ih):min(iw,ih),scale=500:500
      - fallback: raw copy
      - temp file name: _temp_album_art.jpg
    """
    try:
        with httpx.Client(timeout=10) as client:
            resp = client.get(url)
            if resp.status_code != 200:
                return None

        with tempfile.NamedTemporaryFile(suffix=".jpg", delete=False) as tmp:
            tmp.write(resp.content)
            original_path = tmp.name

        album_art_path = str(dest_dir / f"_temp_album_art_{os.getpid()}.jpg")
        result = subprocess.run(
            [
                "ffmpeg", "-y", "-i", original_path,
                "-vf", "crop=min(iw,ih):min(iw,ih),scale=500:500",
                "-q:v", "2", album_art_path,
            ],
            capture_output=True,
            text=True,
        )

        if result.returncode != 0:
            # Fallback: just copy the original (same as backend)
            shutil.copy(original_path, album_art_path)

        # Clean up original
        if os.path.exists(original_path):
            os.unlink(original_path)

        return album_art_path if os.path.exists(album_art_path) else None
    except Exception:
        return None


# ── Cover art embedding (exact backend flow) ──────────────────────────────


def _embed_album_art(
    audio_file: str,
    album_art_path: str,
    *,
    artist: str | None = None,
    title: str | None = None,
    album: str | None = None,
    track_number: int | None = None,
    genre: str | None = None,
    date: str | None = None,
    disc: int | None = None,
) -> bool:
    """
    Embed cover art into an audio file via ffmpeg.
    Supports mp3 (ID3v2), m4a/aac (MP4), flac, and opus/ogg.
    Also re-applies metadata so the second ffmpeg pass doesn't strip it.
    """
    ext = os.path.splitext(audio_file)[1].lower()
    temp_output = audio_file + ".tmp" + ext

    if ext in (".m4a", ".mp4", ".aac"):
        # MP4 container: embed as mp4 cover
        cmd = [
            "ffmpeg", "-y", "-i", audio_file, "-i", album_art_path,
            "-map", "0:a", "-map", "1:0",
            "-c:a", "copy", "-c:v", "png",
            "-disposition:v", "attached_pic",
            "-map_metadata", "0",
        ]
    elif ext == ".flac":
        # FLAC: embed as attached picture
        cmd = [
            "ffmpeg", "-y", "-i", audio_file, "-i", album_art_path,
            "-map", "0:a", "-map", "1:0",
            "-c:a", "copy", "-c:v", "png",
            "-disposition:v", "attached_pic",
            "-map_metadata", "0",
        ]
    elif ext in (".opus", ".ogg"):
        # Opus/Ogg: ffmpeg can embed but support is limited
        cmd = [
            "ffmpeg", "-y", "-i", audio_file, "-i", album_art_path,
            "-map", "0:a", "-map", "1:0",
            "-c:a", "copy", "-c:v", "png",
            "-disposition:v", "attached_pic",
            "-map_metadata", "0",
        ]
    else:
        # MP3 (default) — ID3v2 with mjpeg cover
        cmd = [
            "ffmpeg", "-y", "-i", audio_file, "-i", album_art_path,
            "-map", "0:a", "-map", "1:0",
            "-c:a", "copy", "-c:v", "mjpeg",
            "-id3v2_version", "3",
            "-map_metadata", "0",
            "-metadata:s:v", "title=Album cover",
            "-metadata:s:v", "comment=Cover (front)",
        ]

    # Re-apply metadata explicitly so it survives the remux
    if artist:
        cmd.extend(["-metadata", f"artist={artist}"])
    if title:
        cmd.extend(["-metadata", f"title={title}"])
    if album:
        cmd.extend(["-metadata", f"album={album}"])
    if track_number:
        cmd.extend(["-metadata", f"track={track_number}"])
    if genre:
        cmd.extend(["-metadata", f"genre={genre}"])
    if date:
        cmd.extend(["-metadata", f"date={date}"])
    if disc:
        cmd.extend(["-metadata", f"disc={disc}"])
    cmd.append(temp_output)
    result = subprocess.run(cmd, capture_output=True, text=True)
    if os.path.exists(temp_output) and os.path.getsize(temp_output) > 0:
        os.replace(temp_output, audio_file)
        return True
    # Clean up failed temp file
    if os.path.exists(temp_output):
        os.unlink(temp_output)
    return False


# ── yt-dlp option builder (mirrors _build_common_opts) ─────────────────────


def _build_ydl_opts(
    target_dir: Path,
    filename_template: str = "%(title)s.%(ext)s",
    audio_format: str = "mp3",
    quality: str = "192",
    write_thumbnail: bool = True,
    noplaylist: bool = False,
) -> dict:
    """
    Build yt-dlp options dict.
    Same structure as _build_common_opts / extract_audio_with_metadata in main.py:
      - format, outtmpl, writethumbnail, extractor_args, parse_metadata
      - postprocessors: FFmpegExtractAudio → FFmpegMetadata → (EmbedThumbnail)
      - cookies file
    """
    opts: dict = {
        "format": "bestaudio/best",
        "outtmpl": str(target_dir / filename_template),
        "writethumbnail": write_thumbnail,
        "extractor_args": {"youtube": {"player_client": ["android", "web"]}},
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "no_color": True,
        "logger": _NullLogger(),
        "socket_timeout": 30,
        "retries": 3,
        "parse_metadata": [
            "title:(?P<artist>.+?) - (?P<title>.+)",
            "title:(?P<title>.*) \\((?:Official Video|Audio|Remastered|.*)\\)",
        ],
        "postprocessors": [
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": audio_format,
                "preferredquality": quality,
            },
            {
                "key": "FFmpegMetadata",
                "add_metadata": True,
            },
        ],
    }

    # Only embed YT thumbnail when we don't have custom album art
    if write_thumbnail:
        opts["postprocessors"].append({"key": "EmbedThumbnail"})

    if noplaylist:
        opts["noplaylist"] = True

    if COOKIES_FILE.exists():
        opts["cookiefile"] = str(COOKIES_FILE)

    return opts


# ── Single-track download (mirrors extract_audio_with_metadata) ───────────


def _download_single(
    url: str,
    target_dir: Path,
    *,
    title: str | None = None,
    artist: str | None = None,
    album: str | None = None,
    track_number: int | None = None,
    total_tracks: int | None = None,
    genre: str | None = None,
    date: str | None = None,
    disc: int | None = None,
    cover_url: str | None = None,
    cover_art_path: str | None = None,
    audio_format: str = "mp3",
    quality: str = "192",
) -> dict:
    """
    Download one YouTube URL with optional metadata + album art overrides.
    This is a direct port of the /extract_audio_with_metadata endpoint.

    cover_art_path: path to an already-downloaded cover art file (reused across tracks).
    cover_url: URL to download cover art from (only used if cover_art_path is not set).
    """
    target_dir.mkdir(parents=True, exist_ok=True)

    # ── filename from metadata (same sanitiser as backend) ──
    if title and artist:
        safe_title = _safe_filename(title)
        safe_artist = _safe_filename(artist)
        # Include zero-padded track number in filename for correct sort order
        if track_number:
            padded = f"{track_number:02d}"
            filename_template = f"{padded} - {safe_artist} - {safe_title}.%(ext)s"
            expected_file = target_dir / f"{padded} - {safe_artist} - {safe_title}.{audio_format}"
        else:
            filename_template = f"{safe_artist} - {safe_title}.%(ext)s"
            expected_file = target_dir / f"{safe_artist} - {safe_title}.{audio_format}"
        if expected_file.exists():
            return {"status": "skipped", "file": str(expected_file), "reason": "file_exists"}
    else:
        filename_template = "%(title)s.%(ext)s"
        expected_file = None

    # ── download & square-crop album art ──
    album_art_path = None
    owns_art_file = False  # Track whether we need to clean up the art file
    if cover_art_path and os.path.exists(cover_art_path):
        album_art_path = cover_art_path
    elif cover_url:
        album_art_path = _download_and_crop_cover(cover_url, target_dir)
        owns_art_file = True

    # ── build yt-dlp opts ──
    opts = _build_ydl_opts(
        target_dir,
        filename_template=filename_template,
        audio_format=audio_format,
        quality=quality,
        write_thumbnail=(album_art_path is None),
        noplaylist=True,
    )

    # ── metadata via ffmpeg postprocessor args (same as backend) ──
    metadata_args: list[str] = []
    if artist:
        metadata_args.extend(["-metadata", f"artist={artist}"])
    if title:
        metadata_args.extend(["-metadata", f"title={title}"])
    if album:
        metadata_args.extend(["-metadata", f"album={album}"])
    if track_number:
        track_tag = f"{track_number}/{total_tracks}" if total_tracks else str(track_number)
        metadata_args.extend(["-metadata", f"track={track_tag}"])
    if genre:
        metadata_args.extend(["-metadata", f"genre={genre}"])
    if date:
        metadata_args.extend(["-metadata", f"date={date}"])
    if artist:
        metadata_args.extend(["-metadata", f"album_artist={artist}"])
    if disc:
        metadata_args.extend(["-metadata", f"disc={disc}"])
    if metadata_args:
        opts["postprocessor_args"] = {"ffmpeg": metadata_args}

    # ── download ──
    with _suppress_stdio(), YoutubeDL(opts) as ydl:
        ydl.download([url])

    # ── embed custom album art (same as backend post-download step) ──
    if album_art_path and os.path.exists(album_art_path):
        # Find audio file: expected name first, then newest by ctime
        if expected_file and expected_file.exists():
            audio_file = str(expected_file)
        else:
            audio_files = glob.glob(str(target_dir / f"*.{audio_format}"))
            audio_file = max(audio_files, key=os.path.getctime) if audio_files else None

        if audio_file:
            _embed_album_art(
                audio_file, album_art_path,
                artist=artist, title=title, album=album, track_number=track_number,
                genre=genre, date=date, disc=disc,
            )

        # Cleanup art file only if we downloaded it (not shared)
        if owns_art_file and os.path.exists(album_art_path):
            os.unlink(album_art_path)

    # Clean up leftover thumbnail files from yt-dlp (*.webp, *.jpg that aren't cover art)
    for thumb in glob.glob(str(target_dir / "*.webp")) + glob.glob(str(target_dir / "*.png")):
        try:
            os.unlink(thumb)
        except OSError:
            pass

    final = str(expected_file) if expected_file and expected_file.exists() else "downloaded"
    return {"status": "ok", "file": final}


# ── YouTube search (via yt-dlp, same as backend fallback) ─────────────────


def _yt_search(query: str, max_results: int = 5) -> list[dict]:
    opts = {
        "skip_download": True,
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "no_color": True,
        "logger": _NullLogger(),
        "socket_timeout": 30,
        "retries": 3,
        "extract_flat": "in_playlist",
        "extractor_args": {"youtube": {"player_client": ["android", "web"]}},
    }
    try:
        with _suppress_stdio(), YoutubeDL(opts) as ydl:
            info = ydl.extract_info(f"ytsearch{max_results}:{query}", download=False)
    except Exception:
        return []
    entries = info.get("entries", []) if info else []
    return [
        {
            "title": e.get("title", ""),
            "url": f"https://www.youtube.com/watch?v={e.get('id', '')}",
            "uploader": e.get("uploader", ""),
            "duration": e.get("duration"),
        }
        for e in entries
        if e
    ]


def _yt_album_playlist(album: str, artist: str = "") -> list[dict] | None:
    """Search YouTube Music for an album playlist and return its tracks.
    Returns list of dicts with 'title', 'url', 'track_number' or None."""
    query = f"{artist} {album} album".strip()
    opts = {
        "skip_download": True,
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "no_color": True,
        "logger": _NullLogger(),
        "socket_timeout": 30,
        "retries": 3,
        "extract_flat": True,
        "extractor_args": {"youtube": {"player_client": ["android", "web"]}},
    }
    if COOKIES_FILE.exists():
        opts["cookiefile"] = str(COOKIES_FILE)

    # Search for album playlists on YouTube Music (OLAK5uy_ prefix = official album)
    try:
        encoded_query = quote_plus(query)
        with _suppress_stdio(), YoutubeDL(opts) as ydl:
            info = ydl.extract_info(
                f"https://music.youtube.com/search?q={encoded_query}", download=False
            )
        # This doesn't always work; fall back to ytsearch for playlists
    except Exception:
        info = None

    # Alternative: search YouTube for "<artist> <album> full album" playlist
    if not info or not info.get("entries"):
        try:
            with _suppress_stdio(), YoutubeDL(opts) as ydl:
                search_info = ydl.extract_info(
                    f"ytsearch5:{artist} {album} full album playlist", download=False
                )
            entries = search_info.get("entries", []) if search_info else []
            # Find a playlist-like result (OLAK5uy_ in the URL or id)
            for entry in entries:
                eid = entry.get("id", "")
                if "OLAK5uy_" in eid or entry.get("_type") == "playlist":
                    # Extract the full playlist
                    with _suppress_stdio(), YoutubeDL(opts) as ydl:
                        info = ydl.extract_info(entry.get("url", ""), download=False)
                    break
        except Exception:
            pass

    if not info or not info.get("entries"):
        return None

    tracks = []
    for i, entry in enumerate(info.get("entries", []), 1):
        if not entry:
            continue
        vid_id = entry.get("id", entry.get("url", ""))
        url = f"https://www.youtube.com/watch?v={vid_id}" if not vid_id.startswith("http") else vid_id
        tracks.append({
            "title": entry.get("title", f"Track {i}"),
            "url": url,
            "track_number": i,
        })
    return tracks if tracks else None


def _metadata_art_for_track(artist: str, title: str) -> str | None:
    """Get the album art URL for a specific track, verifying the artist matches.
    Tries iTunes first, then Deezer."""
    hit = _metadata_lookup(f"{artist} {title}")
    if hit and artist.lower() in hit.get("artistName", "").lower():
        art = hit.get("artworkUrl100", "")
        # Deezer results already have hi-res URLs; iTunes needs swap
        if hit.get("_source") == "deezer":
            return art if art else None
        return _artwork_hires(art) if art else None
    return None


# ═══════════════════════════════════════════════════════════════════════════
# MCP TOOLS
# ═══════════════════════════════════════════════════════════════════════════


@mcp.tool()
def download_youtube(
    url: str,
    subfolder: str = "",
    audio_format: str = "mp3",
    quality: str = "192",
) -> str:
    """
    Download audio from a YouTube video or playlist URL.

    Uses the same yt-dlp pipeline as the illyt backend:
    - parse_metadata extracts artist/title from "Artist - Title" patterns
    - Strips suffixes like (Official Video), (Remastered), etc.
    - For playlists: detects album name from playlist title and applies
      uniform metadata (artist, album, track numbers, album art) to all tracks
    - For single videos: enriches with iTunes metadata and album art
    - Square-crops cover art via ffmpeg (crop=min(iw,ih):min(iw,ih),scale=500:500)

    Args:
        url: YouTube video or playlist URL
        subfolder: Optional subfolder inside the downloads directory
        audio_format: Audio codec (mp3, m4a, opus, flac, wav)
        quality: Audio quality (e.g. 192, 320)
    """
    target_dir = DOWNLOAD_ROOT / subfolder if subfolder else DOWNLOAD_ROOT
    target_dir.mkdir(parents=True, exist_ok=True)

    # ── First, extract info without downloading to detect playlist vs single ──
    probe_opts = {
        "skip_download": True,
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "no_color": True,
        "logger": _NullLogger(),
        "socket_timeout": 30,
        "retries": 3,
        "extract_flat": True,
        "extractor_args": {"youtube": {"player_client": ["android", "web"]}},
    }
    if COOKIES_FILE.exists():
        probe_opts["cookiefile"] = str(COOKIES_FILE)

    try:
        with _suppress_stdio(), YoutubeDL(probe_opts) as ydl:
            probe_info = ydl.extract_info(url, download=False)
    except Exception as exc:
        return f"Error probing URL: {exc}"

    is_playlist = bool(probe_info and probe_info.get("entries"))

    if is_playlist:
        return _download_youtube_playlist(
            url, probe_info, target_dir,
            audio_format=audio_format, quality=quality,
        )
    else:
        return _download_youtube_single(
            url, target_dir,
            audio_format=audio_format, quality=quality,
        )


def _download_youtube_single(
    url: str,
    target_dir: Path,
    *,
    audio_format: str = "mp3",
    quality: str = "192",
) -> str:
    """Download a single YouTube video with iTunes metadata enrichment."""
    opts = _build_ydl_opts(target_dir, audio_format=audio_format, quality=quality)

    try:
        with _suppress_stdio(), YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=True)

        if not info:
            return "Error: no info returned"

        raw_title = info.get("title", "")
        uploader = info.get("uploader", "")
        artist_q, title_q = _parse_artist_title(raw_title, uploader)

        result_line = f"✓ {raw_title}"

        # Enrich with album art from iTunes/Deezer (verify artist matches)
        meta_hit = _metadata_lookup(f"{artist_q} {title_q}")
        if meta_hit and artist_q.lower() in meta_hit.get("artistName", "").lower():
            raw_art = meta_hit.get("artworkUrl100", "")
            artwork = raw_art if meta_hit.get("_source") == "deezer" else _artwork_hires(raw_art)
            if artwork:
                candidates = glob.glob(
                    str(target_dir / f"*{_safe_filename(title_q)}*.{audio_format}")
                )
                if not candidates:
                    candidates = glob.glob(str(target_dir / f"*.{audio_format}"))
                if candidates:
                    audio_file = max(candidates, key=os.path.getctime)
                    cover = _download_and_crop_cover(artwork, target_dir)
                    if cover:
                        _embed_album_art(
                            audio_file, cover,
                            artist=meta_hit.get("artistName", artist_q),
                            title=meta_hit.get("trackName", title_q),
                            album=meta_hit.get("collectionName", ""),
                            track_number=meta_hit.get("trackNumber"),
                            genre=meta_hit.get("primaryGenreName"),
                            date=_release_year(meta_hit.get("releaseDate", "")),
                            disc=meta_hit.get("discNumber"),
                        )
                        if os.path.exists(cover):
                            os.unlink(cover)
                        result_line += f" (+ album art: {meta_hit.get('collectionName', '')})"

        return f"Downloaded 1 track to {target_dir}:\n{result_line}"

    except Exception as exc:
        return f"Error: {exc}"


def _download_youtube_playlist(
    url: str,
    probe_info: dict,
    target_dir: Path,
    *,
    audio_format: str = "mp3",
    quality: str = "192",
) -> str:
    """Download a YouTube playlist with uniform album metadata.
    Detects the artist from video titles and uses iTunes for album art."""
    entries = probe_info.get("entries", [])
    playlist_title = probe_info.get("title", "")
    total_tracks = len([e for e in entries if e])

    # Detect artist from playlist entries (most "Artist - Title" patterns)
    artists: dict[str, int] = {}
    track_titles: list[tuple[str, str, str]] = []  # (vid_url, artist, title)
    for entry in entries:
        if not entry:
            continue
        raw = entry.get("title", "")
        vid_id = entry.get("id", entry.get("url", ""))
        vid_url = f"https://www.youtube.com/watch?v={vid_id}" if not vid_id.startswith("http") else vid_id
        a, t = _parse_artist_title(raw, entry.get("uploader", ""))
        track_titles.append((vid_url, a, t))
        a_lower = a.strip().lower()
        if a_lower:
            artists[a_lower] = artists.get(a_lower, 0) + 1

    # Most frequent artist = album artist
    album_artist = ""
    if artists:
        album_artist = max(artists, key=artists.get)
        # Find the original-case version
        for vid_url, a, t in track_titles:
            if a.strip().lower() == album_artist:
                album_artist = a.strip()
                break

    album_name = playlist_title or "Unknown Album"

    # Try to get album art from iTunes/Deezer using known tracks (try several)
    cover_url = None
    album_genre = None
    album_date = None
    if album_artist and track_titles:
        for _, a, t in track_titles:
            if a.strip().lower() == album_artist.lower():
                hit = _metadata_lookup(f"{album_artist} {t}")
                if hit and album_artist.lower() in hit.get("artistName", "").lower():
                    raw_art = hit.get("artworkUrl100", "")
                    cover_url = raw_art if hit.get("_source") == "deezer" else _artwork_hires(raw_art)
                    album_genre = hit.get("primaryGenreName")
                    album_date = _release_year(hit.get("releaseDate", ""))
                    # Use metadata album name if it looks right
                    meta_album = hit.get("collectionName", "")
                    if meta_album:
                        album_name = meta_album
                    break
                # Keep trying other tracks if this one didn't match

    # Download album art once and reuse for all tracks
    album_art_path = None
    if cover_url:
        album_art_path = _download_and_crop_cover(cover_url, target_dir)

    results: list[str] = []
    for track_num, (vid_url, detected_artist, detected_title) in enumerate(track_titles, 1):
        track_artist = album_artist or detected_artist
        track_title = _clean_title(detected_title)

        try:
            result = _download_single(
                vid_url,
                target_dir,
                title=track_title,
                artist=track_artist,
                album=album_name,
                track_number=track_num,
                total_tracks=total_tracks,
                genre=album_genre,
                date=album_date,
                cover_art_path=album_art_path,
                audio_format=audio_format,
                quality=quality,
            )
            if result["status"] == "skipped":
                results.append(f"⊘ {track_num:2d}. {track_title} (exists)")
            else:
                results.append(f"✓ {track_num:2d}. {track_title}")
        except Exception as exc:
            results.append(f"✗ {track_num:2d}. {track_title} — {exc}")

    # Clean up shared album art
    if album_art_path and os.path.exists(album_art_path):
        os.unlink(album_art_path)

    header = f"Album: {album_artist} – {album_name} ({total_tracks} tracks)\nSaved to: {target_dir}\n"
    return header + "\n".join(results)


@mcp.tool()
def download_song(
    query: str,
    artist: str = "",
    subfolder: str = "",
    audio_format: str = "mp3",
    quality: str = "192",
) -> str:
    """
    Search for a song by title (and optional artist), download from YouTube
    with correct metadata and album art from iTunes.

    Workflow (same as illyt backend):
    1. iTunes lookup → get artist, title, album, track number, hi-res artwork
    2. YouTube search → find best video match
    3. yt-dlp download → extract audio with metadata overrides
    4. ffmpeg → square-crop album art & embed into mp3

    Args:
        query: Song title to search for
        artist: Artist name (improves search accuracy)
        subfolder: Optional subfolder inside the downloads directory
        audio_format: Audio codec (mp3, m4a, opus, flac, wav)
        quality: Audio quality (e.g. 192, 320)
    """
    target_dir = DOWNLOAD_ROOT / subfolder if subfolder else DOWNLOAD_ROOT
    target_dir.mkdir(parents=True, exist_ok=True)

    search_query = f"{artist} {query}".strip()

    # 1. Metadata lookup (iTunes → Deezer fallback)
    itunes = _metadata_lookup(search_query)
    meta_artist = artist
    meta_title = query
    meta_album = ""
    cover_url = None
    track_number = None
    meta_genre = None
    meta_date = None
    meta_disc = None

    if itunes:
        itunes_artist = itunes.get("artistName", "")
        # Only use iTunes metadata if the artist matches (or no artist was specified)
        if not artist or artist.lower() in itunes_artist.lower() or itunes_artist.lower() in artist.lower():
            meta_artist = itunes_artist or artist
            meta_title = itunes.get("trackName", query)
            meta_album = itunes.get("collectionName", "")
            track_number = itunes.get("trackNumber")
            meta_genre = itunes.get("primaryGenreName")
            meta_date = _release_year(itunes.get("releaseDate", ""))
            meta_disc = itunes.get("discNumber")
            artwork = itunes.get("artworkUrl100", "")
            if artwork:
                cover_url = _artwork_hires(artwork)
        else:
            # iTunes returned wrong artist; try with more results
            hits = _itunes_search(search_query, entity="song", limit=10)
            for hit in hits:
                hit_artist = hit.get("artistName", "")
                if artist.lower() in hit_artist.lower() or hit_artist.lower() in artist.lower():
                    meta_artist = hit_artist
                    meta_title = hit.get("trackName", query)
                    meta_album = hit.get("collectionName", "")
                    track_number = hit.get("trackNumber")
                    meta_genre = hit.get("primaryGenreName")
                    meta_date = _release_year(hit.get("releaseDate", ""))
                    meta_disc = hit.get("discNumber")
                    artwork = hit.get("artworkUrl100", "")
                    if artwork:
                        cover_url = _artwork_hires(artwork)
                    break

    # 2. YouTube search
    yt_results = _yt_search(f"{meta_artist} {meta_title}", max_results=3)
    if not yt_results:
        return f"No YouTube results found for: {search_query}"

    yt_url = yt_results[0]["url"]

    # 3. Download with metadata + album art
    try:
        result = _download_single(
            yt_url,
            target_dir,
            title=meta_title,
            artist=meta_artist,
            album=meta_album,
            track_number=track_number,
            genre=meta_genre,
            date=meta_date,
            disc=meta_disc,
            cover_url=cover_url,
            audio_format=audio_format,
            quality=quality,
        )
    except Exception as exc:
        return f"Error downloading: {exc}"

    if result["status"] == "skipped":
        return f"Already exists: {result['file']}"

    parts = [f"✓ Downloaded: {meta_artist} - {meta_title}"]
    if meta_album:
        parts.append(f"  Album: {meta_album}")
    if cover_url:
        parts.append("  Album art: embedded")
    parts.append(f"  Saved to: {target_dir}")
    return "\n".join(parts)


@mcp.tool()
def download_album(
    album: str,
    artist: str = "",
    subfolder: str = "",
    audio_format: str = "mp3",
    quality: str = "192",
) -> str:
    """
    Search for an album by name (and optional artist), find all tracks via iTunes,
    and download each from YouTube with correct metadata, track numbers, and album art.

    Falls back to YouTube Music album search if the album isn't on iTunes
    or if iTunes returns a wrong artist (e.g. cover albums).

    Files are named with track numbers for correct sort order:
      01 - Artist - Title.mp3

    Args:
        album: Album name to search for
        artist: Artist name (improves accuracy)
        subfolder: Optional subfolder (defaults to "Artist - Album")
        audio_format: Audio codec (mp3, m4a, opus, flac, wav)
        quality: Audio quality (e.g. 192, 320)
    """
    # ── Try iTunes/Deezer first ──
    itunes_tracks = _album_tracks_lookup(album, artist)

    if itunes_tracks:
        return _download_album_from_itunes(
            itunes_tracks, artist=artist, subfolder=subfolder,
            audio_format=audio_format, quality=quality,
        )

    # ── Fallback: search YouTube for the album playlist ──
    yt_tracks = _yt_album_playlist(album, artist)
    if yt_tracks:
        album_artist = artist or "Unknown Artist"
        folder_name = subfolder or _safe_filename(f"{album_artist} - {album}")
        target_dir = DOWNLOAD_ROOT / folder_name
        target_dir.mkdir(parents=True, exist_ok=True)

        # Get album art from iTunes/Deezer via known tracks (try several)
        cover_url = None
        album_genre = None
        album_date = None
        for yt_track in yt_tracks:
            t = yt_track["title"]
            _, clean_t = _parse_artist_title(t)
            cover_url = _metadata_art_for_track(album_artist, clean_t)
            if cover_url:
                hit = _metadata_lookup(f"{album_artist} {clean_t}")
                if hit:
                    album_genre = hit.get("primaryGenreName")
                    album_date = _release_year(hit.get("releaseDate", ""))
                break

        # Download album art once and reuse
        album_art_path = None
        if cover_url:
            album_art_path = _download_and_crop_cover(cover_url, target_dir)

        total = len(yt_tracks)
        results: list[str] = []

        for yt_track in yt_tracks:
            raw_title = yt_track["title"]
            _, track_title = _parse_artist_title(raw_title)
            track_num = yt_track["track_number"]

            try:
                result = _download_single(
                    yt_track["url"],
                    target_dir,
                    title=track_title,
                    artist=album_artist,
                    album=album,
                    track_number=track_num,
                    total_tracks=total,
                    genre=album_genre,
                    date=album_date,
                    cover_art_path=album_art_path,
                    audio_format=audio_format,
                    quality=quality,
                )
                if result["status"] == "skipped":
                    results.append(f"⊘ {track_num:2d}. {track_title} (exists)")
                else:
                    results.append(f"✓ {track_num:2d}. {track_title}")
            except Exception as exc:
                results.append(f"✗ {track_num:2d}. {track_title} — {exc}")

        # Clean up shared album art
        if album_art_path and os.path.exists(album_art_path):
            os.unlink(album_art_path)

        header = f"Album: {album_artist} – {album} ({total} tracks) [via YouTube]\nSaved to: {target_dir}\n"
        return header + "\n".join(results)

    return f"No album found for: {artist} - {album}. Try providing a YouTube playlist URL with download_youtube."


def _download_album_from_itunes(
    tracks: list[dict],
    *,
    artist: str = "",
    subfolder: str = "",
    audio_format: str = "mp3",
    quality: str = "192",
) -> str:
    """Download an album using iTunes track metadata."""
    album_name = tracks[0].get("collectionName", "")
    album_artist = tracks[0].get("artistName", artist)
    artwork = _artwork_hires(tracks[0].get("artworkUrl100", ""))
    album_genre = tracks[0].get("primaryGenreName")
    album_date = _release_year(tracks[0].get("releaseDate", ""))
    total = len(tracks)

    folder_name = subfolder or _safe_filename(f"{album_artist} - {album_name}")
    target_dir = DOWNLOAD_ROOT / folder_name
    target_dir.mkdir(parents=True, exist_ok=True)

    # Download album art once and reuse for all tracks
    album_art_path = None
    if artwork:
        album_art_path = _download_and_crop_cover(artwork, target_dir)

    results: list[str] = []

    for track in tracks:
        track_name = track.get("trackName", "")
        track_artist = track.get("artistName", album_artist)
        track_num = track.get("trackNumber")
        track_disc = track.get("discNumber")

        # Search YouTube
        yt_results = _yt_search(f"{track_artist} {track_name}", max_results=3)
        if not yt_results:
            results.append(f"✗ {track_num:2d}. {track_name} (not found on YouTube)")
            continue

        yt_url = yt_results[0]["url"]

        try:
            result = _download_single(
                yt_url,
                target_dir,
                title=track_name,
                artist=track_artist,
                album=album_name,
                track_number=track_num,
                total_tracks=total,
                genre=album_genre,
                date=album_date,
                disc=track_disc,
                cover_art_path=album_art_path,
                audio_format=audio_format,
                quality=quality,
            )
            if result["status"] == "skipped":
                results.append(f"⊘ {track_num:2d}. {track_name} (exists)")
            else:
                results.append(f"✓ {track_num:2d}. {track_name}")
        except Exception as exc:
            results.append(f"✗ {track_num:2d}. {track_name} — {exc}")

    # Clean up shared album art
    if album_art_path and os.path.exists(album_art_path):
        os.unlink(album_art_path)

    header = f"Album: {album_artist} – {album_name} ({total} tracks)\nSaved to: {target_dir}\n"
    return header + "\n".join(results)


# ── Entry point ─────────────────────────────────────────────────────────────

if __name__ == "__main__":
    mcp.run()
