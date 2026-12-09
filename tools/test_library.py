import base64
import copy
import hashlib
import json
from pathlib import Path
import struct
import subprocess
import tempfile
import unittest
import zipfile
from unittest.mock import patch

import library


HERE = Path(__file__).resolve().parents[1]


class CatalogueTests(unittest.TestCase):
    def setUp(self):
        self.manifest = library.read_json(HERE/"examples/library.json", library.MAX_MANIFEST)

    def test_examples(self):
        for path in (HERE/"examples").glob("*.json"):
            library.validate(library.read_json(path, library.MAX_MANIFEST))
        self.manifest["futureField"] = {"ignored": True}
        library.validate(self.manifest)

    def test_published_catalogue_at_standard_path(self):
        manifest = library.read_json(HERE/"catalog/library.json", library.MAX_MANIFEST)
        songs = library.validate(manifest, require_covers=True, today=library.utc_today())
        self.assertEqual(len(songs), len(manifest["songs"]))

    def test_available_until(self):
        song = self.manifest["songs"][0]
        for bad in ("2026-02-30", "2026-2-01", "2026-02-01T00:00:00Z", "20260201", "01.02.2026", "", 20260201, None):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "availableUntil"):
                library.validate(dict(self.manifest, songs=[dict(song, availableUntil=bad)]))
        song["availableUntil"] = "2027-12-31"
        library.validate(self.manifest, today=library.date(2027, 12, 31))
        with self.assertRaisesRegex(ValueError, "expired after 2027-12-31"):
            library.validate(self.manifest, today=library.date(2028, 1, 1))
        library.validate(self.manifest, previous=self.manifest)

    def test_rights_ref_is_optional_free_text_for_authors(self):
        song = self.manifest["songs"][0]
        for ref in ("DO-2026-1", "contract 7 / 2025", "любая ссылка автора"):
            song["rightsRef"] = ref
            library.validate(self.manifest)
        for bad in ("", "   ", "x"*201, 1, None):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "rightsRef"):
                song["rightsRef"] = bad
                library.validate(self.manifest)

    def test_official_rights_ref_format(self):
        song = self.manifest["songs"][0]
        for bad in ("DO-2026-1", "do-2026-01", "DO-26-01", "DO-2026-01 ", "2026-11-arizona-dream"):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "rightsRef"):
                song["rightsRef"] = bad
                library.validate(self.manifest, require_rights_ref=True)
        song["rightsRef"] = "DO-2026-01"
        library.validate(self.manifest, require_rights_ref=True)

    def test_official_rights_ref_required_for_new_and_changed_songs(self):
        previous = copy.deepcopy(self.manifest)
        candidate = copy.deepcopy(self.manifest)
        candidate["catalogRevision"] = previous["catalogRevision"] + 1
        library.validate(candidate, previous, require_rights_ref=True)  # already published songs stay valid
        added = dict(copy.deepcopy(candidate["songs"][0]), songId="added-song")
        library.validate(dict(candidate, songs=candidate["songs"]+[added]), previous)  # other authors: optional
        with self.assertRaisesRegex(ValueError, "added-song needs rightsRef"):
            library.validate(dict(candidate, songs=candidate["songs"]+[added]), previous, require_rights_ref=True)
        library.validate(dict(candidate, songs=candidate["songs"]+[dict(added, rightsRef="DO-2026-01")]), previous,
                         require_rights_ref=True)
        changed = copy.deepcopy(candidate)
        changed["songs"][0].update(revision=previous["songs"][0]["revision"]+1, sha256="f"*64,
                                   url=previous["songs"][0]["url"]+"?r=next")
        library.validate(changed, previous)
        with self.assertRaisesRegex(ValueError, "needs rightsRef"):
            library.validate(changed, previous, require_rights_ref=True)
        changed["songs"][0]["rightsRef"] = "DO-2026-01"
        library.validate(changed, previous, require_rights_ref=True)
        previous["songs"][0]["rightsRef"] = "DO-2026-01"
        library.validate(candidate, previous)
        with self.assertRaisesRegex(ValueError, "needs rightsRef"):
            library.validate(candidate, previous, require_rights_ref=True)

    def test_cli_rights_ref_only_with_flag(self):
        previous = copy.deepcopy(self.manifest)
        self.manifest["catalogRevision"] += 1
        self.manifest["songs"].append(dict(copy.deepcopy(self.manifest["songs"][0]), songId="added-song"))
        with tempfile.TemporaryDirectory() as folder:
            paths = {name: Path(folder)/f"{name}.json" for name in ("candidate", "previous")}
            paths["candidate"].write_text(json.dumps(self.manifest))
            paths["previous"].write_text(json.dumps(previous))
            command = ["python3", str(HERE/"tools/library.py"), "check", str(paths["candidate"]), "--previous", str(paths["previous"])]
            plain = subprocess.run(command, capture_output=True, text=True)
            self.assertEqual(plain.returncode, 0, plain.stderr)
            self.assertNotIn("rightsRef", plain.stderr)
            official = subprocess.run(command + ["--require-rights-ref"], capture_output=True, text=True)
            self.assertEqual(official.returncode, 1)
            self.assertIn("added-song needs rightsRef", official.stderr)

    def test_available_until_is_optional(self):
        self.assertTrue(all("availableUntil" not in song for song in self.manifest["songs"]))
        library.validate(self.manifest, today=library.date(9999, 12, 31))
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/"library.json"
            path.write_text(json.dumps(self.manifest))
            result = subprocess.run(["python3", str(HERE/"tools/library.py"), "check", str(path)],
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_cli_rejects_expired_song(self):
        self.manifest["songs"][0]["availableUntil"] = "2020-01-01"
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/"library.json"
            path.write_text(json.dumps(self.manifest))
            result = subprocess.run(["python3", str(HERE/"tools/library.py"), "check", str(path)],
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 1)
            self.assertIn("expired", result.stderr)
            previous = Path(folder)/"previous.json"
            previous.write_text(json.dumps(self.manifest))
            del self.manifest["songs"][0]
            self.manifest["playlists"] = []
            self.manifest["catalogRevision"] += 1
            path.write_text(json.dumps(self.manifest))
            subprocess.run(["python3", str(HERE/"tools/library.py"), "check", str(path), "--previous", str(previous)],
                           capture_output=True, text=True, check=True)

    def test_cover_quality_gate_and_legacy(self):
        library.validate(self.manifest, require_covers=True)
        legacy = library.read_json(HERE/"examples/library-legacy.json", library.MAX_MANIFEST)
        library.validate(legacy)
        with self.assertRaisesRegex(ValueError, "requires a cover"):
            library.validate(legacy, require_covers=True)
        del self.manifest["songs"][0]["durationSeconds"]
        with self.assertRaisesRegex(ValueError, "durationSeconds"):
            library.validate(self.manifest, require_covers=True)

    def test_invalid_cover_metadata(self):
        cover = self.manifest["songs"][0]["cover"]
        invalid = (dict(sizeBytes=library.MAX_COVER+1), dict(width=2049), dict(height=0),
                   dict(mimeType="image/svg+xml"), dict(sha256="A"*64), dict(frameSeconds=-1),
                   dict(frameSeconds=float("nan")), dict(frameSeconds=7201), dict(frameSeconds=True),
                   dict(url="data:image/jpeg;base64,abc"), dict(url="https://user:secret@example.org/x"))
        for change in invalid:
            with self.subTest(change=change), self.assertRaises(ValueError):
                library.validate_cover(dict(cover, **change))
        for field in ("url", "sizeBytes", "sha256", "width", "height", "mimeType"):
            with self.subTest(missing=field), self.assertRaises(ValueError):
                library.validate_cover({k: v for k, v in cover.items() if k != field})

    def test_video_height_is_optional_and_distinct_from_cover_height(self):
        song = self.manifest["songs"][0]
        song["videoHeight"] = 1080
        library.validate(self.manifest)
        self.assertEqual(song["cover"]["height"], 270)
        for value in (0, 16385, True, 1080.5):
            song["videoHeight"] = value
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "videoHeight"):
                library.validate(self.manifest)

    def test_cover_update_requires_immutable_address(self):
        previous = copy.deepcopy(self.manifest)
        self.manifest["catalogRevision"] += 1
        self.manifest["songs"][0]["cover"]["sha256"] = "e"*64
        with self.assertRaisesRegex(ValueError, "Changed cover"):
            library.validate(self.manifest, previous)
        self.manifest["songs"][0]["cover"]["url"] = "https://images.example.org/e.jpg"
        library.validate(self.manifest, previous)

    def test_same_cover_hash_keeps_size_mime_and_dimensions(self):
        previous = copy.deepcopy(self.manifest)
        self.manifest["catalogRevision"] += 1
        self.manifest["songs"][0]["cover"]["width"] -= 1
        with self.assertRaisesRegex(ValueError, "Metadata of an existing cover"):
            library.validate(self.manifest, previous)

    def test_legacy_cli_warns_without_rejecting(self):
        result = subprocess.run(["python3", str(HERE/"tools/library.py"), "check",
                                 str(HERE/"examples/library-legacy.json")], capture_output=True, text=True, check=True)
        self.assertIn("no cover", result.stderr)
        self.assertIn("OK:", result.stdout)

    def test_duration_bound_matches_schema(self):
        song = self.manifest["songs"][0]
        song["durationSeconds"] = 7200
        library.validate(self.manifest)
        song["durationSeconds"] = 7201
        with self.assertRaisesRegex(ValueError, "durationSeconds"):
            library.validate(self.manifest)

    def test_minimum_app_version_length_matches_schema(self):
        song = self.manifest["songs"][0]
        song["minAppVersion"] = "1."+"0"*38
        library.validate(self.manifest)
        song["minAppVersion"] += "0"
        with self.assertRaisesRegex(ValueError, "minAppVersion"):
            library.validate(self.manifest)

    def test_empty_fragment_marker_rejected_in_song_and_cover_urls(self):
        library.https("https://example.org/a%23b.jpg")
        for cover_url in (False, True):
            manifest = copy.deepcopy(self.manifest)
            target = manifest["songs"][0]["cover"] if cover_url else manifest["songs"][0]
            target["url"] += "#"
            with self.subTest(cover_url=cover_url), self.assertRaisesRegex(ValueError, "HTTPS URL"):
                library.validate(manifest)

    def test_feedback_repository_components_match_schema(self):
        self.manifest["feedback"] = dict(githubRepository="a"*100+"/"+"b"*100, issueNumber=1)
        library.validate(self.manifest)
        for repository in ("./repo", "../repo", "owner/.", "owner/..", "a"*101+"/repo",
                           "owner/"+"b"*101, "owner/", "/repo", "owner/repo/extra"):
            self.manifest["feedback"]["githubRepository"] = repository
            with self.subTest(repository=repository), self.assertRaisesRegex(ValueError, "feedback repository"):
                library.validate(self.manifest)

    def test_invalid_catalogues(self):
        mutations = [
            lambda m: m.update(schemaVersion=2),
            lambda m: m.update(schemaVersion=True),
            lambda m: m.update(libraryId="é"*101),
            lambda m: m["songs"].append(copy.deepcopy(m["songs"][0])),
            lambda m: m["songs"][0].update(sha256="abc"),
            lambda m: m["songs"][0].update(url="http://example.org/song.drum"),
            lambda m: m["songs"][0].update(url="https://user:secret@example.org/song.drum"),
            lambda m: m["songs"][0].update(url="https://example.org/song.drum#fragment"),
            lambda m: m["songs"][0].update(sizeBytes=library.MAX_PACKAGE+1),
            lambda m: m["songs"][0].update(revision=True),
            lambda m: m["playlists"][0].update(songIds=["absent"]),
            lambda m: m["playlists"][0].update(songIds=["synthetic-click", "synthetic-click"]),
        ]
        for mutation in mutations:
            with self.subTest(mutation=mutation):
                changed = copy.deepcopy(self.manifest)
                mutation(changed)
                with self.assertRaises(ValueError):
                    library.validate(changed)

    def test_revision_guards(self):
        old = copy.deepcopy(self.manifest)
        library.validate(self.manifest, old)
        self.manifest["catalogRevision"] += 1
        self.manifest["songs"][0]["sha256"] = "f"*64
        with self.assertRaisesRegex(ValueError, "immutable"):
            library.validate(self.manifest, old)
        self.manifest["songs"][0]["revision"] += 1
        with self.assertRaisesRegex(ValueError, "new immutable URL"):
            library.validate(self.manifest, old)
        self.manifest["songs"][0]["url"] = "https://files.example.org/synthetic/r2.drum"
        library.validate(self.manifest, old)
        with self.assertRaisesRegex(ValueError, "downgrade"):
            rollback = copy.deepcopy(old)
            rollback["catalogRevision"] = 3
            library.validate(rollback, self.manifest)

    def test_json_size_duplicates_and_broken_input(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/"input.json"
            for data in ('{"songs":[],"songs":[]}', '{', '{"a":NaN}'):
                path.write_text(data)
                with self.assertRaises(ValueError):
                    library.read_json(path, 100)
            path.write_text('"oversized"')
            with self.assertRaises(ValueError):
                library.read_json(path, 2)

    def test_download_checks_size_hash_and_embedded_identity(self):
        import io
        song = self.manifest["songs"][0]
        raw = b"synthetic-package"
        song.update(sizeBytes=len(raw), sha256=hashlib.sha256(raw).hexdigest())
        actual = {k: song[k] for k in ("songId", "revision", "sha256", "sizeBytes", "packageVersion")}
        with patch("library.build_opener") as opener, patch("library.inspect_package", return_value=actual):
            def response(data):
                opener.return_value.open.return_value = io.BytesIO(data)
            response(raw)
            library.verify_download(song)
            response(raw+b"extra")
            with self.assertRaisesRegex(ValueError, "exceeds"):
                library.verify_download(song)
            response(raw[:-1])
            with self.assertRaisesRegex(ValueError, "truncated"):
                library.verify_download(song)
            response(b"x"*len(raw))
            with self.assertRaisesRegex(ValueError, "SHA"):
                library.verify_download(song)
            response(raw)
            actual["revision"] += 1
            with self.assertRaisesRegex(ValueError, "revision mismatch"):
                library.verify_download(song)

    def test_http_redirect_rejected(self):
        with self.assertRaises(ValueError):
            library.HTTPSRedirects().redirect_request(None, None, 302, "", {}, "http://example.org/file")


class PackageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.folder = tempfile.TemporaryDirectory()
        cls.root = Path(cls.folder.name)
        video = cls.root/"synthetic.mp4"
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
                        "color=c=black:s=32x32:r=10:d=1", "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
                        "-c:v", "mpeg4", "-c:a", "aac", "-shortest", str(video)], check=True)
        track = bytes.fromhex("009924647889240000ff2f00")
        midi = b"MThd"+struct.pack(">IHHH", 6, 0, 1, 120)+b"MTrk"+struct.pack(">I", len(track))+track
        cls.package = dict(format="drum-song", version=1, songId="synthetic-click", revision=1,
                           title="Synthetic click", artist="Test generator", midiChannel=10, videoOffsetSeconds=0,
                           midiBase64=base64.b64encode(midi).decode(),
                           video=dict(mime="video/mp4", base64=base64.b64encode(video.read_bytes()).decode()))

    @classmethod
    def tearDownClass(cls):
        cls.folder.cleanup()

    def test_full_package_read_only(self):
        path = self.root/"synthetic.drum"
        path.write_text(json.dumps(self.package))
        before = path.read_bytes()
        result = library.inspect_package(path)
        self.assertEqual(result["sha256"], hashlib.sha256(before).hexdigest())
        self.assertEqual(result["sizeBytes"], len(before))
        self.assertEqual(result["songId"], "synthetic-click")
        self.assertEqual(path.read_bytes(), before)

    def write_v3(self, path, song=None, entries=None, compress=None, attributes=None, comment=b""):
        """.drum v3: stored ZIP of song.json, part.mid and the video (DrumApp docs/drum-package-v3.md)."""
        package = dict(self.package)
        midi, video = base64.b64decode(package.pop("midiBase64")), base64.b64decode(package["video"]["base64"])
        package.update(version=3, video={"mime": "video/mp4"})
        files = {"song.json": json.dumps(dict(package, **(song or {}))).encode(), "part.mid": midi, "video.mp4": video}
        files.update(entries or {})
        with zipfile.ZipFile(path, "w") as archive:
            for name, data in files.items():
                if data is None:
                    continue
                info = zipfile.ZipInfo(name, (1980, 1, 1, 0, 0, 0))
                info.compress_type = compress.get(name, zipfile.ZIP_STORED) if compress else zipfile.ZIP_STORED
                info.external_attr = (attributes or {}).get(name, 0o100644) << 16
                archive.writestr(info, data)
            archive.comment = comment

    def test_v3_package(self):
        path = self.root/"synthetic-v3.drum"
        self.write_v3(path)
        before = path.read_bytes()
        result = library.inspect_package(path)
        self.assertEqual((result["packageVersion"], result["songId"]), (3, "synthetic-click"))
        self.assertEqual(result["sha256"], hashlib.sha256(before).hexdigest())
        self.assertEqual(path.read_bytes(), before)

    def test_v3_broken(self):
        cases = {"path traversal": dict(entries={"../song.json": b"{}"}),
                 "unknown entry": dict(entries={"notes.txt": b"hi"}),
                 "symlink": dict(attributes={"part.mid": 0o120777}),
                 "compressed": dict(compress={"part.mid": zipfile.ZIP_DEFLATED}),
                 "missing MIDI": dict(entries={"part.mid": None}),
                 "base64 left in song.json": dict(song={"midiBase64": "TVRoZA=="}),
                 "version 2 inside ZIP": dict(song={"version": 2}),
                 "MIME mismatch": dict(song={"video": {"mime": "video/webm"}}),
                 "cover not JPEG": dict(entries={"cover.jpg": b"png"}),
                 "archive comment": dict(comment=b"note")}
        for name, options in cases.items():
            with self.subTest(name):
                path = self.root/"broken-v3.drum"
                self.write_v3(path, **options)
                with self.assertRaises(ValueError):
                    library.inspect_package(path)
        good = self.root/"good-v3.drum"
        self.write_v3(good)
        data = good.read_bytes()
        for name, broken in {"CRC": data[:200] + bytes([data[200] ^ 1]) + data[201:], "truncated": data[:len(data)//2]}.items():
            with self.subTest(name):
                path = self.root/"broken-v3.drum"
                path.write_bytes(broken)
                with self.assertRaises(ValueError):
                    library.inspect_package(path)

    def test_link_only_broken_midi_and_video(self):
        for changes in ({"video": {"url": "https://example.org/video.mp4"}},
                        {"midiBase64": base64.b64encode(b"MThd").decode()},
                        {"video": {"mime": "video/mp4", "base64": "invalid"}},
                        {"songId": None}):
            with self.subTest(changes=changes):
                path = self.root/"broken.drum"
                path.write_text(json.dumps(dict(self.package, **changes)))
                with self.assertRaises(ValueError):
                    library.inspect_package(path)

    def test_no_audio_rejected(self):
        video = self.root/"mute.mp4"
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
                        "color=c=black:s=32x32:r=10:d=1", "-c:v", "mpeg4", str(video)], check=True)
        package = dict(self.package, video=dict(mime="video/mp4", base64=base64.b64encode(video.read_bytes()).decode()))
        path = self.root/"mute.drum"
        path.write_text(json.dumps(package))
        with self.assertRaisesRegex(ValueError, "audio streams"):
            library.inspect_package(path)

    def test_raw_metadata_whitespace_limit(self):
        path = self.root/"padded.drum"
        path.write_text(" "*(8*1024*1024)+json.dumps(self.package))
        with self.assertRaisesRegex(ValueError, "Metadata exceeds"):
            library.inspect_package(path)

    def test_optional_artist_and_entry_command(self):
        path = self.root/"optional-artist.drum"
        path.write_text(json.dumps(dict(self.package, artist=None)))
        command = ["python3", str(HERE/"tools/library.py"), "entry", str(path),
                   "--url", "https://files.example.org/synthetic/r1.drum",
                   "--attribution", "Synthetic test", "--license", "Synthetic test only",
                   "--changes", "Synthetic first revision"]
        result = subprocess.run(command, capture_output=True, text=True, check=True)
        entry = json.loads(result.stdout)
        self.assertEqual(entry["artist"], "")
        self.assertNotIn("rightsRef", entry)
        library.validate(dict(schemaVersion=1, libraryId="synthetic.cli", name="CLI", songs=[entry]))
        for extra in (["--require-rights-ref"], ["--require-rights-ref", "--rights-ref", "contract 7"]):
            with self.subTest(extra=extra):
                self.assertEqual(subprocess.run(command + extra, capture_output=True, text=True).returncode, 1)
        official = subprocess.run(command + ["--require-rights-ref", "--rights-ref", "DO-2026-01"],
                                  capture_output=True, text=True, check=True)
        self.assertEqual(json.loads(official.stdout)["rightsRef"], "DO-2026-01")

    def test_track_title_preferred_without_changing_package(self):
        for track_title in (None, "", "   ", "Synthetic click"):
            with self.subTest(track_title=track_title):
                path = self.root/"track-title.drum"
                path.write_text(json.dumps(dict(self.package, title="Synthetic click — Test generator",
                                                trackTitle=track_title)))
                before = path.read_bytes()
                entry = library.inspect_package(path)
                expected = "Synthetic click" if track_title and track_title.strip() else "Synthetic click — Test generator"
                self.assertEqual(entry["title"], expected)
                self.assertEqual(entry["artist"], "Test generator")
                self.assertEqual(entry["sha256"], hashlib.sha256(before).hexdigest())
                self.assertEqual(path.read_bytes(), before)

    def test_invalid_track_title_rejected(self):
        for track_title in (17, "x"*201):
            with self.subTest(track_title=track_title):
                path = self.root/"invalid-title.drum"
                path.write_text(json.dumps(dict(self.package, trackTitle=track_title)))
                with self.assertRaisesRegex(ValueError, "trackTitle"):
                    library.inspect_package(path)


class CoverTests(unittest.TestCase):
    def test_real_synthetic_jpeg_png_metadata_and_read_only(self):
        manifest = library.read_json(HERE/"examples/library.json", library.MAX_MANIFEST)
        for song, suffix in zip(manifest["songs"], ("jpg", "png")):
            path = HERE/"examples/covers"/("synthetic."+suffix)
            before = path.read_bytes()
            actual = library.inspect_cover(path)
            for field, value in actual.items():
                self.assertEqual(value, song["cover"][field])
            self.assertEqual(path.read_bytes(), before)

    def test_download_verifies_actual_mime_dimensions_and_hash(self):
        import io
        path = HERE/"examples/covers/synthetic.jpg"
        raw = path.read_bytes()
        cover = dict(library.inspect_cover(path), url="https://images.example.org/cover.jpg")
        with patch("library.build_opener") as opener:
            opener.return_value.open.return_value = io.BytesIO(raw)
            library.verify_cover_download(cover)
            for change in (dict(mimeType="image/png"), dict(width=1), dict(sha256="f"*64)):
                opener.return_value.open.return_value = io.BytesIO(raw)
                with self.subTest(change=change), self.assertRaises(ValueError):
                    library.verify_cover_download(dict(cover, **change))

    def test_rejects_non_image_oversized_and_corrupt_files(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/"bad.jpg"
            for raw in (b"<html>login</html>", b"\xff\xd8\xff"+b"x"*library.MAX_COVER, b"\xff\xd8\xff"):
                path.write_bytes(raw)
                with self.subTest(size=len(raw)), self.assertRaises((ValueError, subprocess.SubprocessError)):
                    library.inspect_cover(path)

    def test_dimension_limit_before_decode(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/"large.jpg"
            subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
                            "testsrc2=s=2050x16:r=1", "-frames:v", "1", str(path)], check=True)
            with self.assertRaisesRegex(ValueError, "actual cover width"):
                library.inspect_cover(path)

    def test_cover_entry_cli(self):
        result = subprocess.run(["python3", str(HERE/"tools/library.py"), "cover-entry",
                                 str(HERE/"examples/covers/synthetic.png"), "--url",
                                 "https://images.example.org/synthetic.png"],
                                capture_output=True, text=True, check=True)
        library.validate_cover(json.loads(result.stdout))

    def test_cover_only_check_never_requests_package(self):
        import io
        path = HERE/"examples/covers/synthetic.jpg"
        song = library.read_json(HERE/"examples/library.json", library.MAX_MANIFEST)["songs"][0]
        with tempfile.TemporaryDirectory() as folder:
            manifest = Path(folder)/"library.json"
            manifest.write_text(json.dumps(dict(schemaVersion=1, libraryId="test.cover", name="Cover", songs=[song])))
            with patch("sys.argv", ["library.py", "check", str(manifest), "--download-covers", "--require-covers"]), \
                 patch("library.build_opener") as opener, patch("library.verify_download") as package:
                opener.return_value.open.return_value = io.BytesIO(path.read_bytes())
                with patch("sys.stdout", new=io.StringIO()):
                    library.main()
                opener.return_value.open.assert_called_once_with(song["cover"]["url"], timeout=30)
                package.assert_not_called()


class ArtistTests(unittest.TestCase):
    def setUp(self):
        self.manifest = library.read_json(HERE/"catalog/library.json", library.MAX_MANIFEST)
        self.artists = library.read_json(HERE/"catalog/artists.json", library.MAX_MANIFEST)

    def test_published_artists_match_catalogue(self):
        urls = library.validate_artists(self.artists, self.manifest, HERE/"catalog")
        self.assertEqual(len(urls), len(set(urls)))

    def test_artist_image_matches_its_file_and_stays_in_the_folder(self):
        image = self.artists["artists"][0]["image"]
        for change in (lambda: image.update(path="../library.json"),
                       lambda: image.update(path="/etc/passwd"),
                       lambda: image.update(sha256="0"*64),
                       lambda: image.update(source="http://open.spotify.com/artist/x"),
                       lambda: image.pop("retrieved")):
            backup = copy.deepcopy(self.artists)
            image = self.artists["artists"][0]["image"]
            change()
            with self.assertRaises((ValueError, OSError)):
                library.validate_artists(self.artists, self.manifest, HERE/"catalog")
            self.artists = backup
            image = self.artists["artists"][0]["image"]

    def test_rejects_unsafe_or_unknown_entries(self):
        song = self.artists["artists"][0]["songs"][0]
        for change in (lambda: song["links"][0].update(url="http://open.spotify.com/track/x"),
                       lambda: song["links"].append({"brand": "telegram", "url": "https://t.me/x"}),
                       lambda: song["links"].append(dict(song["links"][0])),
                       lambda: song.update(title="Not in the catalogue"),
                       lambda: self.artists.update(schemaVersion=2)):
            backup = copy.deepcopy(self.artists)
            song = self.artists["artists"][0]["songs"][0]
            change()
            with self.assertRaises(ValueError):
                library.validate_artists(self.artists, self.manifest)
            self.artists = backup
            song = self.artists["artists"][0]["songs"][0]
        song["links"].append({"brand": "telegram", "title": "Telegram", "url": "https://t.me/x"})
        song["links"].append({"brand": "vk", "url": "https://vk.com/x"})
        library.validate_artists(self.artists, self.manifest)

    def test_pending_songs_must_not_be_published_yet(self):
        song = self.artists["artists"][0]["songs"][0]
        song["pending"] = True
        with self.assertRaisesRegex(ValueError, "remove pending"):
            library.validate_artists(self.artists, self.manifest)
        song.update(pending=False, title="Not published yet")
        with self.assertRaises(ValueError):
            library.validate_artists(self.artists, self.manifest)
        song["pending"] = True
        library.validate_artists(self.artists, self.manifest)

    def test_captcha_hosts_are_reported_not_trusted(self):
        with patch.object(library, "fetch", side_effect=AssertionError("must not be fetched")):
            self.assertFalse(library.verify_link("https://music.mts.ru/album/1"))
            self.assertFalse(library.verify_link("https://music.vk.com/link/x"))

    def test_apple_track_must_belong_to_the_album(self):
        answer = json.dumps({"results": [{"trackId": 2, "collectionId": 9}]}).encode()
        with patch.object(library, "fetch", return_value=answer):
            library.verify_link("https://music.apple.com/album/9?i=2")
            with self.assertRaises(ValueError):
                library.verify_link("https://music.apple.com/album/8?i=2")


if __name__ == "__main__":
    unittest.main()
