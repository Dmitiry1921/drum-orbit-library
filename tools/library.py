#!/usr/bin/env python3
"""Read-only public catalogue preparation; Python stdlib plus ffmpeg/ffprobe."""
import argparse
import base64
from datetime import date, datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import re
import stat
import struct
import subprocess
import sys
import tempfile
import time
import zipfile
from urllib.parse import quote, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

MAX_PACKAGE = 350 * 1024 * 1024
MAX_MANIFEST = 4 * 1024 * 1024
MAX_COVER = 1024 * 1024
# .drum v3 (DrumApp groove/native/docs/drum-package-v3.md): a stored ZIP with these entries only.
V3_ENTRIES = {"song.json": 8*1024*1024, "part.mid": 4*1024*1024, "editor.mid": 4*1024*1024,
              "cover.jpg": 1_050_000, "video.mp4": 256*1024*1024, "video.webm": 256*1024*1024}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result, f"Duplicate JSON key: {key}")
        result[key] = value
    return result


def read_json(path, limit):
    with Path(path).open("rb") as stream:
        raw = stream.read(limit + 1)
    require(len(raw) <= limit, f"File exceeds {limit} bytes")
    def invalid_constant(value):
        raise ValueError(f"Invalid JSON number: {value}")
    return json.loads(raw, object_pairs_hook=unique_object, parse_constant=invalid_constant)


def text(value, label, maximum=200, empty=False):
    require(isinstance(value, str) and (empty or value.strip()) and len(value) <= maximum,
            f"Invalid {label}")


def identifier(value, label):
    text(value, label)
    require(len(value.encode("utf-8")) <= 200, f"{label} exceeds 200 UTF-8 bytes")


def integer(value, label, low, high):
    require(type(value) is int and low <= value <= high, f"Invalid {label}")


def https(url):
    text(url, "HTTPS URL", 4096)
    parsed = urlsplit(url)
    require(parsed.scheme == "https" and parsed.hostname and parsed.username is None
            and parsed.password is None and "#" not in url
            and not any(c.isspace() or ord(c) < 32 for c in url), "Invalid HTTPS URL")
    _ = parsed.port
    return url


# Brands the app names itself (docs «Artist links»); any other brand needs a title.
ICON_BRANDS = {"spotify", "youtube", "applemusic", "yandexmusic", "vk", "bandlink", "kion"}
# These answer scripts with a captcha or a sign-in redirect: an open check proves nothing.
UNVERIFIABLE = {"music.mts.ru", "music.vk.com"}


def validate_artist_image(image, label, folder=None):
    """The band's picture next to artists.json; with the folder, the file itself must match the record."""
    require(isinstance(image, dict), f"{label}: image must be an object")
    path = image.get("path")
    require(isinstance(path, str) and re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_./-]*", path) and ".." not in path.split("/"),
            f"{label}: image path must stay inside the catalogue folder")
    validate_cover(dict(image, url="https://catalogue.invalid/"+path))
    https(image.get("source"))
    require(isinstance(image.get("retrieved"), str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", image["retrieved"]),
            f"{label}: image needs the retrieved date YYYY-MM-DD")
    if folder is not None:
        actual = inspect_cover(Path(folder)/path)
        require(all(actual[key] == image[key] for key in actual), f"{label}: {path} does not match its record")


def validate_artists(catalog, manifest=None, folder=None):
    """artists.json (DrumApp groove/native/docs/library-manifest-v1.md, «Artist links»); returns every URL."""
    require(isinstance(catalog, dict) and catalog.get("schemaVersion") == 1, "artists.json needs schemaVersion 1")
    artists = catalog.get("artists")
    require(isinstance(artists, list) and artists, "artists must be a non-empty list")
    known = {(song["artist"].casefold(), song["title"].casefold()) for song in manifest["songs"]} if manifest else None
    names, urls = set(), []

    def links(items, label):
        require(isinstance(items, list), f"{label}: links must be a list")
        require(len({link.get("url") for link in items if isinstance(link, dict)}) == len(items), f"{label}: the same link twice")
        for link in items:
            require(isinstance(link, dict), f"{label}: link must be an object")
            identifier(link.get("brand"), f"{label}: brand")
            if link["brand"] not in ICON_BRANDS or "title" in link:
                text(link.get("title"), f"{label}: title of brand {link['brand']}", 80)
            urls.append(https(link.get("url")))

    for artist in artists:
        require(isinstance(artist, dict), "artist must be an object")
        text(artist.get("name"), "artist name")
        name = artist["name"].casefold()
        require(name not in names, f"Duplicate artist: {artist['name']}")
        names.add(name)
        links(artist.get("links", []), artist["name"])
        if "image" in artist:
            validate_artist_image(artist["image"], artist["name"], folder)
        titles = set()
        for song in artist.get("songs", []):
            text(song.get("title"), f"{artist['name']}: song title")
            require(song["title"].casefold() not in titles, f"Duplicate song: {song['title']}")
            titles.add(song["title"].casefold())
            # "pending": links agreed before the song's package is published (the app ignores the field).
            pending = song.get("pending", False)
            require(isinstance(pending, bool), f"{artist['name']} — {song['title']}: pending must be true or false")
            require(known is None or ((name, song["title"].casefold()) in known) != pending,
                    f"{'Already in' if pending else 'Not in'} the catalogue: {artist['name']} — {song['title']}"
                    + (": remove pending" if pending else ""))
            links(song.get("links"), f"{artist['name']} — {song['title']}")
    return list(dict.fromkeys(urls))  # one release page (an EP's BandLink) may serve several songs


def fetch(url):
    request = Request(url, headers={"User-Agent": "Mozilla/5.0 (Macintosh) drum-orbit-library-check"})
    with build_opener(HTTPSRedirects()).open(request, timeout=30) as response:
        require(response.status == 200, f"HTTP {response.status}")
        return response.read(1024*1024)


def verify_link(url):
    """The linked item exists. YouTube, Spotify and Apple Music answer 200 for missing items too, so ask their APIs.
    Returns False for hosts that cannot be checked by a script."""
    parsed = urlsplit(url)
    if parsed.hostname in UNVERIFIABLE:
        return False
    query = dict(part.split("=", 1) for part in parsed.query.split("&") if "=" in part)
    if parsed.hostname in ("www.youtube.com", "youtube.com") and parsed.path.startswith("/channel/"):
        fetch(f"https://www.youtube.com/feeds/videos.xml?channel_id={quote(parsed.path.split('/')[2])}")  # 404 for a missing channel
    elif parsed.hostname in ("www.youtube.com", "youtube.com", "youtu.be", "open.spotify.com"):
        api = "https://open.spotify.com/oembed" if parsed.hostname == "open.spotify.com" else "https://www.youtube.com/oembed"
        fetch(f"{api}?format=json&url={quote(url, safe='')}")  # 404 or 401 for a missing or private item
    elif parsed.hostname == "music.apple.com":
        parts = parsed.path.strip("/").split("/")
        kind, item = ("track", query.get("i")) if "i" in query else (parts[-2] if len(parts) > 1 else "", parts[-1])
        require(item and item.isdigit(), "Apple Music link without an item id")
        results = json.loads(fetch(f"https://itunes.apple.com/lookup?id={item}"))["results"]
        found = results[0] if results else {}
        if kind == "track":
            require(found.get("trackId") == int(item) and str(found.get("collectionId")) in parts, "No such track in this album")
        else:
            require(found.get(f"{kind}Id") == int(item), f"No such {kind}")
    elif parsed.hostname == "band.link":
        require(b"<title>BandLink</title>" not in fetch(url), "BandLink page does not exist")  # unknown codes answer 200 with a bare title
    else:
        fetch(url)
    return True


def utc_today():
    """availableUntil is inclusive and compared with the current UTC calendar date, like the app."""
    return datetime.now(timezone.utc).date()


def calendar_day(value, label):
    require(isinstance(value, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value), f"Invalid {label}")
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise ValueError(f"Invalid {label}") from None


def validate_cover(cover):
    require(isinstance(cover, dict), "Invalid cover object")
    https(cover.get("url"))
    integer(cover.get("sizeBytes"), "cover sizeBytes", 1, MAX_COVER)
    integer(cover.get("width"), "cover width", 1, 2048)
    integer(cover.get("height"), "cover height", 1, 2048)
    require(isinstance(cover.get("sha256"), str) and re.fullmatch(r"[0-9a-f]{64}", cover["sha256"]),
            "Invalid cover sha256")
    require(cover.get("mimeType") in ("image/jpeg", "image/png"), "Invalid cover mimeType")
    if "frameSeconds" in cover:
        value = cover["frameSeconds"]
        require(type(value) in (int, float) and math.isfinite(value) and 0 <= value <= 7200,
                "Invalid cover frameSeconds")


def validate(manifest, previous=None, require_covers=False, today=None, require_rights_ref=False):
    """today: UTC date of publication; a song past its availableUntil then blocks publication.
    require_rights_ref: the official library's own rule (agreement number DO-YYYY-NN), off for other authors."""
    require(isinstance(manifest, dict), "Manifest must be an object")
    require(type(manifest.get("schemaVersion")) is int and manifest["schemaVersion"] == 1,
            "Unsupported schemaVersion")
    identifier(manifest.get("libraryId"), "libraryId")
    text(manifest.get("name"), "name")
    if "catalogRevision" in manifest:
        integer(manifest["catalogRevision"], "catalogRevision", 1, 2**63-1)
    for key in ("description",):
        if key in manifest:
            text(manifest[key], key, 4000, empty=True)
    songs = manifest.get("songs")
    require(isinstance(songs, list) and len(songs) <= 10000, "Invalid songs")
    by_id = {}
    for song in songs:
        require(isinstance(song, dict), "Song must be an object")
        identifier(song.get("songId"), "songId")
        require(song["songId"] not in by_id, "Duplicate songId")
        by_id[song["songId"]] = song
        integer(song.get("revision"), "revision", 1, 1000000)
        integer(song.get("sizeBytes"), "sizeBytes", 1, MAX_PACKAGE)
        integer(song.get("packageVersion"), "packageVersion", 1, 3)
        text(song.get("title"), "title")
        text(song.get("artist"), "artist", empty=True)
        https(song.get("url"))
        require(isinstance(song.get("sha256"), str) and re.fullmatch(r"[0-9a-f]{64}", song["sha256"]),
                "Invalid sha256")
        for key in ("changes", "attribution", "license"):
            if key in song:
                text(song[key], key, 4000, empty=True)
        if "minAppVersion" in song:
            require(isinstance(song["minAppVersion"], str)
                    and len(song["minAppVersion"]) <= 40
                    and re.fullmatch(r"[0-9]+(?:\.[0-9]+)*", song["minAppVersion"]), "Invalid minAppVersion")
        if "difficulty" in song:
            integer(song["difficulty"], "difficulty", 1, 10)
        if "videoHeight" in song:
            integer(song["videoHeight"], "videoHeight", 1, 16384)
        if "durationSeconds" in song:
            value = song["durationSeconds"]
            require(type(value) in (int, float) and math.isfinite(value) and 0 < value <= 7200,
                    "Invalid durationSeconds")
        if "rightsRef" in song:
            text(song["rightsRef"], "rightsRef")
            require(not require_rights_ref or re.fullmatch(r"DO-[0-9]{4}-[0-9]{2}", song["rightsRef"]),
                    "Invalid rightsRef: expected agreement number DO-YYYY-NN")
        if "availableUntil" in song:
            until = calendar_day(song["availableUntil"], "availableUntil")
            # Older app builds ignore availableUntil, so an expired song must leave the catalogue itself.
            require(today is None or until >= today,
                    f"Song {song['songId']} expired after {until}: remove it from the catalogue and withdraw its release")
        if "cover" in song:
            validate_cover(song["cover"])
        if require_covers:
            require("cover" in song, "Authored catalogue requires a cover for every song")
            require("durationSeconds" in song, "Authored catalogue requires durationSeconds for every song")
    playlists = manifest.get("playlists", [])
    require(isinstance(playlists, list) and len(playlists) <= 1000, "Invalid playlists")
    playlist_ids = set()
    for playlist in playlists:
        require(isinstance(playlist, dict), "Playlist must be an object")
        identifier(playlist.get("playlistId"), "playlistId")
        require(playlist["playlistId"] not in playlist_ids, "Duplicate playlistId")
        playlist_ids.add(playlist["playlistId"])
        text(playlist.get("name"), "playlist name")
        if "description" in playlist:
            text(playlist["description"], "playlist description", 4000, empty=True)
        ids = playlist.get("songIds")
        require(isinstance(ids, list), "Invalid playlist songIds")
        require(all(isinstance(i, str) and i in by_id for i in ids), "Unknown playlist songId")
        require(len(ids) == len(set(ids)), "Duplicate playlist song reference")
    if "feedback" in manifest:
        feedback = manifest["feedback"]
        require(isinstance(feedback, dict), "Invalid feedback")
        require(isinstance(feedback.get("githubRepository"), str) and re.fullmatch(
            r"(?!\.{1,2}/)[A-Za-z0-9_.-]{1,100}/(?!\.{1,2}$)[A-Za-z0-9_.-]{1,100}",
            feedback["githubRepository"]), "Invalid feedback repository")
        integer(feedback.get("issueNumber"), "feedback issueNumber", 1, 2**63-1)
    if previous is not None:
        validate(previous)
        require(previous["libraryId"] == manifest["libraryId"], "libraryId cannot change")
        if previous != manifest and "catalogRevision" in previous:
            require(manifest.get("catalogRevision", 0) > previous["catalogRevision"],
                    "Changed catalogue requires a higher catalogRevision")
        for old in previous["songs"]:
            new = by_id.get(old["songId"])
            if new is None:
                continue
            require(new["revision"] >= old["revision"], "Revision downgrade")
            if new["revision"] == old["revision"]:
                require(all(new[k] == old[k] for k in ("sha256", "sizeBytes", "packageVersion")),
                        "An existing revision is immutable")
            if new["sha256"] != old["sha256"]:
                require(new["url"] != old["url"], "Changed content requires a new immutable URL")
            if "cover" in new and "cover" in old:
                if new["cover"]["sha256"] != old["cover"]["sha256"]:
                    require(new["cover"]["url"] != old["cover"]["url"], "Changed cover requires a new immutable URL")
                else:
                    require(all(new["cover"][k] == old["cover"][k] for k in ("sizeBytes", "width", "height", "mimeType")),
                            "Metadata of an existing cover hash is immutable")
        old_by_id = {old["songId"]: old for old in previous["songs"]}
        for new in songs if require_rights_ref else ():
            old = old_by_id.get(new["songId"])
            # Songs already published before rightsRef existed only warn; new or changed ones must cite the agreement.
            if old is None or "rightsRef" in old or (new["revision"], new["sha256"]) != (old["revision"], old["sha256"]):
                require("rightsRef" in new, f"Song {new['songId']} needs rightsRef: the agreement number from the private rights registry")
    return by_id


def check_midi(data):
    require(len(data) >= 14 and data[:4] == b"MThd", "Invalid MIDI header")
    size, kind, tracks, division = struct.unpack(">IHHH", data[4:14])
    require(size == 6 and kind in (0, 1) and tracks > 0 and division > 0,
            "Invalid MIDI header fields")
    require(kind != 0 or tracks == 1, "Format 0 MIDI must have one track")
    cursor = 14
    for _ in range(tracks):
        require(data[cursor:cursor+4] == b"MTrk" and cursor+8 <= len(data), "Missing MIDI track")
        length = struct.unpack(">I", data[cursor+4:cursor+8])[0]
        cursor += 8
        require(length > 0 and cursor+length <= len(data), "Truncated MIDI track")
        require(data[cursor:cursor+length].endswith(b"\xff\x2f\x00"), "MIDI track lacks end marker")
        cursor += length
    require(cursor == len(data), "Trailing MIDI bytes")


def read_v3(path):
    """Metadata, MIDI and video of a v3 package; every entry is read, so every CRC is checked."""
    try:
        with zipfile.ZipFile(path) as archive:
            infos = archive.infolist()
            names = [info.filename for info in infos]
            require(archive.comment == b"" and len(names) == len(set(names)) and set(names) <= set(V3_ENTRIES),
                    "Disallowed or duplicate entry in .drum v3")
            for info in infos:
                kind = stat.S_IFMT(info.external_attr >> 16)
                require(info.compress_type == zipfile.ZIP_STORED and info.flag_bits & ~0x800 == 0
                        and kind not in (stat.S_IFLNK, stat.S_IFDIR), f"Entry {info.filename} must be a stored plain file")
                require(info.file_size <= V3_ENTRIES[info.filename], f"Entry {info.filename} exceeds its limit")
            entries = {name: archive.read(name) for name in names}
    except zipfile.BadZipFile as error:
        raise ValueError(f"Damaged .drum v3: {error}") from error
    require("song.json" in entries and "part.mid" in entries, "song.json and part.mid required")
    def invalid_constant(value):
        raise ValueError(f"Invalid JSON number: {value}")
    package = json.loads(entries["song.json"], object_pairs_hook=unique_object, parse_constant=invalid_constant)
    require(isinstance(package, dict) and package.get("version") == 3 and "midiBase64" not in package,
            "song.json of v3 must say version 3 and keep MIDI in part.mid")
    video = package.get("video")
    require(isinstance(video, dict) and set(video) == {"mime"} and video["mime"] in ("video/mp4", "video/webm"),
            "Embedded video required")
    sync = package.get("syncSettings", {})
    require(isinstance(sync, dict) and "coverJPEG" not in sync and "editorMIDI" not in sync,
            "Cover and editor MIDI belong in cover.jpg and editor.mid")
    wanted = "video.mp4" if video["mime"] == "video/mp4" else "video.webm"
    require(wanted in entries and len([n for n in entries if n.startswith("video.")]) == 1, "Video MIME mismatch")
    require("cover.jpg" not in entries or entries["cover.jpg"].startswith(b"\xff\xd8\xff"), "cover.jpg is not JPEG")
    return package, entries["part.mid"], entries[wanted]


def inspect_package(path):
    path = Path(path)
    before = path.stat()
    require(path.is_file() and not path.is_symlink(), "Use a regular .drum file")
    require(before.st_size <= MAX_PACKAGE, f"File exceeds {MAX_PACKAGE} bytes")
    with path.open("rb") as stream:
        v3 = stream.read(4) == b"PK\x03\x04"
    if v3:
        package, midi, media = read_v3(path)
    else:
        package = read_json(path, MAX_PACKAGE)
    require(isinstance(package, dict) and package.get("format") == "drum-song", "Invalid .drum format")
    integer(package.get("version"), "package version", 1, 3 if v3 else 2)
    identifier(package.get("songId"), "embedded songId")
    integer(package.get("revision"), "embedded revision", 1, 1000000)
    text(package.get("title"), "package title")
    track_title = package.get("trackTitle")
    if track_title is not None:
        text(track_title, "package trackTitle", empty=True)
    title = track_title if track_title and track_title.strip() else package["title"]
    artist = package.get("artist")
    if artist is None:
        artist = ""
    text(artist, "package artist", empty=True)
    integer(package.get("midiChannel"), "midiChannel", 1, 16)
    offset = package.get("videoOffsetSeconds")
    require(type(offset) in (int, float) and math.isfinite(offset) and 0 <= offset <= 3600,
            "Invalid videoOffsetSeconds")
    video = package.get("video")
    if not v3:
        midi = base64.b64decode(package.get("midiBase64", ""), validate=True)
        require(isinstance(video, dict) and video.get("mime") in ("video/mp4", "video/webm"),
                "Embedded video required")
        encoded = video.get("base64")
        require(isinstance(encoded, str) and len(encoded) <= (256*1024*1024+2)//3*4,
                "Invalid embedded video size")
        media = base64.b64decode(encoded, validate=True)
        # Escaped base64 overhead counts against metadata here, so this cap is conservative.
        require(before.st_size-len(encoded) <= 8*1024*1024, "Metadata exceeds 8 MiB")
        del encoded
    require(len(midi) <= 4*1024*1024, "MIDI exceeds 4 MiB")
    check_midi(midi)
    require(8 < len(media) <= 256*1024*1024, "Invalid video size")
    require((video["mime"] == "video/mp4" and media[4:8] == b"ftyp")
            or (video["mime"] == "video/webm" and media[:4] == b"\x1a\x45\xdf\xa3"), "Video MIME mismatch")
    # shortcut: one bounded package in memory; use a streaming parser if the 350 MiB app cap grows.
    with tempfile.TemporaryDirectory(prefix="drum-public-") as folder:
        media_path = Path(folder)/("video.mp4" if video["mime"] == "video/mp4" else "video.webm")
        media_path.write_bytes(media)
        probe = subprocess.run(["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json",
                                str(media_path)], capture_output=True, text=True, check=True, timeout=60)
        info = json.loads(probe.stdout)
        kinds = {s.get("codec_type") for s in info["streams"]}
        require({"video", "audio"} <= kinds, "Video must include both video and audio streams")
        duration = float(info["format"].get("duration", 0))
        require(math.isfinite(duration) and duration > 0, "Invalid media duration")
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-i", str(media_path),
                        "-map", "0:v:0", "-map", "0:a:0", "-f", "null", "-"],
                       stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, check=True, timeout=600)
    with path.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    after = path.stat()
    require((before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns)
            == (after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns), "Package changed during check")
    return {"songId": package["songId"], "revision": package["revision"], "title": title,
            "artist": artist, "sizeBytes": after.st_size,
            "sha256": digest, "packageVersion": package["version"], "durationSeconds": duration}


class HTTPSRedirects(HTTPRedirectHandler):
    max_redirections = 5
    max_repeats = 5

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        https(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def download_file(item, path):
    https(item["url"])
    deadline = time.monotonic()+120
    with build_opener(HTTPSRedirects()).open(item["url"], timeout=30) as response, path.open("wb") as output:
        remaining = item["sizeBytes"]
        while chunk := response.read(min(1024*1024, remaining+1)):
            require(time.monotonic() <= deadline, "Download exceeded 120 seconds")
            remaining -= len(chunk)
            require(remaining >= 0, "Download exceeds declared size")
            output.write(chunk)
    require(remaining == 0, "Download is truncated")
    with path.open("rb") as stream:
        require(hashlib.file_digest(stream, "sha256").hexdigest() == item["sha256"], "Download SHA mismatch")


def inspect_cover(path):
    path = Path(path)
    require(path.is_file() and not path.is_symlink(), "Use a regular cover file")
    with path.open("rb") as stream:
        raw = stream.read(MAX_COVER+1)
    require(0 < len(raw) <= MAX_COVER, "Cover exceeds 1 MiB or is empty")
    if raw.startswith(b"\xff\xd8\xff"):
        mime, suffix, codec = "image/jpeg", ".jpg", "mjpeg"
    elif raw.startswith(b"\x89PNG\r\n\x1a\n"):
        mime, suffix, codec = "image/png", ".png", "png"
    else:
        raise ValueError("Cover must be JPEG or PNG")
    with tempfile.TemporaryDirectory(prefix="drum-cover-") as folder:
        image = Path(folder)/("cover"+suffix)
        image.write_bytes(raw)
        probe = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                                "stream=codec_name,width,height", "-of", "json", str(image)],
                               capture_output=True, text=True, check=True, timeout=30)
        streams = json.loads(probe.stdout).get("streams", [])
        require(len(streams) == 1 and streams[0].get("codec_name") == codec, "Cover MIME mismatch")
        width, height = streams[0].get("width"), streams[0].get("height")
        integer(width, "actual cover width", 1, 2048)
        integer(height, "actual cover height", 1, 2048)
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-i", str(image),
                        "-frames:v", "1", "-f", "null", "-"], stdout=subprocess.DEVNULL,
                       stderr=subprocess.PIPE, check=True, timeout=30)
    return {"sizeBytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest(),
            "mimeType": mime, "width": width, "height": height}


def verify_cover_download(cover):
    validate_cover(cover)
    with tempfile.TemporaryDirectory(prefix="drum-cover-download-") as folder:
        path = Path(folder)/"cover"
        download_file(cover, path)
        actual = inspect_cover(path)
        for key in ("sizeBytes", "sha256", "width", "height", "mimeType"):
            require(actual[key] == cover[key], f"Downloaded cover {key} mismatch")


def verify_download(song):
    with tempfile.TemporaryDirectory(prefix="drum-download-") as folder:
        path = Path(folder)/"download.drum"
        download_file(song, path)
        actual = inspect_package(path)
        for key in ("songId", "revision", "sha256", "sizeBytes", "packageVersion"):
            require(actual[key] == song[key], f"Downloaded package {key} mismatch")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    entry = commands.add_parser("entry", help="Inspect a .drum and print a song entry; never rewrites the package")
    entry.add_argument("package", type=Path)
    entry.add_argument("--url", required=True)
    entry.add_argument("--attribution", required=True)
    entry.add_argument("--license", required=True)
    entry.add_argument("--rights-ref", help="Optional reference to the rights document behind this song")
    entry.add_argument("--require-rights-ref", action="store_true",
                       help="Official library rule: --rights-ref is required and must be an agreement number DO-YYYY-NN")
    entry.add_argument("--changes", required=True)
    cover = commands.add_parser("cover-entry", help="Inspect an existing native cover sidecar; never re-extracts or rewrites it")
    cover.add_argument("image", type=Path)
    cover.add_argument("--url", required=True)
    check = commands.add_parser("check", help="Check catalogue; --download verifies every public file anonymously")
    check.add_argument("manifest", type=Path)
    check.add_argument("--previous", type=Path)
    check.add_argument("--download", action="store_true")
    check.add_argument("--download-covers", action="store_true", help="Check only cover downloads, without fetching .drum files")
    check.add_argument("--require-covers", action="store_true", help="Require covers and duration for every authored song")
    check.add_argument("--require-rights-ref", action="store_true",
                       help="Official library rule: new or changed songs need rightsRef DO-YYYY-NN (with --previous)")
    artists = commands.add_parser("artists", help="Check artists.json; --online opens every link")
    artists.add_argument("catalog", type=Path)
    artists.add_argument("--manifest", type=Path, help="Every song must be in this catalogue")
    artists.add_argument("--online", action="store_true")
    args = parser.parse_args()
    try:
        if args.command == "entry":
            for name in ("attribution", "license", "changes"):
                text(getattr(args, name), name, 4000)
            song = inspect_package(args.package)
            require(args.rights_ref is not None or not args.require_rights_ref, "--require-rights-ref needs --rights-ref")
            song.update(url=https(args.url), attribution=args.attribution, license=args.license, changes=args.changes)
            if args.rights_ref is not None:
                song["rightsRef"] = args.rights_ref
            validate(dict(schemaVersion=1, libraryId="entry-check", name="Entry check", songs=[song]),
                     require_rights_ref=args.require_rights_ref)
            print(json.dumps(song, ensure_ascii=False, indent=2))
        elif args.command == "artists":
            manifest = read_json(args.manifest, MAX_MANIFEST) if args.manifest else None
            if manifest:
                validate(manifest)
            urls = validate_artists(read_json(args.catalog, MAX_MANIFEST), manifest, args.catalog.parent)
            failed, unchecked = [], []
            for url in urls if args.online else []:
                try:
                    if not verify_link(url):
                        unchecked.append(url)
                except (ValueError, OSError) as error:
                    failed.append(f"{url}: {error}")
            require(not failed, "Links do not open:\n" + "\n".join(failed))
            for url in unchecked:
                print(f"Not checked (captcha or sign-in): {url}", file=sys.stderr)
            print(f"OK: {len(urls)} links; " + (f"{len(urls)-len(unchecked)} opened, {len(unchecked)} not checkable" if args.online else "structure only"))
        elif args.command == "cover-entry":
            cover = dict(inspect_cover(args.image), url=https(args.url))
            validate_cover(cover)
            print(json.dumps(cover, ensure_ascii=False, indent=2))
        else:
            manifest = read_json(args.manifest, MAX_MANIFEST)
            songs = validate(manifest, read_json(args.previous, MAX_MANIFEST) if args.previous else None,
                             require_covers=args.require_covers, today=utc_today(),
                             require_rights_ref=args.require_rights_ref)
            unreferenced = sum("rightsRef" not in song for song in songs.values())
            if unreferenced and args.require_rights_ref:
                print(f"Warning: {unreferenced} songs have no rightsRef; new or changed songs require it with --previous", file=sys.stderr)
            missing = sum("cover" not in song for song in songs.values())
            if missing:
                print(f"Warning: {missing} songs have no cover; legacy catalogue, visual parity is unavailable", file=sys.stderr)
            if args.download or args.download_covers:
                for song in songs.values():
                    if "cover" in song:
                        verify_cover_download(song["cover"])
            if args.download:
                for song in songs.values():
                    verify_download(song)
            checked = "anonymous downloads and media checked" if args.download else "cover downloads checked" if args.download_covers else "catalogue only"
            print(f"OK: {len(songs)} songs; {checked}")
    except (ValueError, TypeError, KeyError, OSError, RecursionError, subprocess.SubprocessError) as error:
        parser.exit(1, f"Check failed: {error}\n")


if __name__ == "__main__":
    main()
