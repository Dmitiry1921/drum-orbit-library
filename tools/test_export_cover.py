"""Silent native smoke checks; set DRUM_COVER_EXPORTER to the built console binary."""
import base64
import hashlib
import json
import os
from pathlib import Path
import struct
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import build_cover_exporter


class ExporterBuildCheck(unittest.TestCase):
    def test_build_preserves_unrelated_temporary_file_and_records_sources(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            sources = root/'app/groove/native/Sources'
            sources.mkdir(parents=True)
            for name in ('Song.swift', 'EmbeddedVideo.swift', 'MIDIParser.swift', 'NativeMedia.swift'):
                data = b'struct LocalSong: Codable {}\nenum SongFailure: Error {}' if name == 'Song.swift' else b'// test source'
                (sources/name).write_bytes(data)
            output = root/'export-cover'
            sibling = root/'export-cover.tmp'
            sibling.write_bytes(b'owner file')
            def compile_fixture(command, **kwargs):
                Path(command[-1]).write_bytes(b'test executable')
            with patch('build_cover_exporter.subprocess.run', side_effect=compile_fixture):
                build_cover_exporter.build(root/'app', output)
            self.assertEqual(sibling.read_bytes(), b'owner file')
            self.assertEqual(output.read_bytes(), b'test executable')
            hashes = json.loads(output.with_suffix('.sources.json').read_text())
            self.assertEqual(hashes['Sources/Song.swift'], hashlib.sha256((sources/'Song.swift').read_bytes()).hexdigest())

    def test_existing_outputs_fail_without_changes(self):
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder)/'export-cover'
            for path in (output, output.with_suffix('.sources.json')):
                path.write_bytes(b'keep')
                with self.assertRaises(ValueError):
                    build_cover_exporter.build(folder, output)
                self.assertEqual(path.read_bytes(), b'keep')
                path.unlink()


@unittest.skipUnless(os.environ.get('DRUM_COVER_EXPORTER'), 'Native cover executable not configured')
class NativeCoverCheck(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix='cover-check-')
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)

    def package(self, black=False, dark=False):
        video = self.root / 'video.mp4'
        if black:
            source = 'color=c=black:s=640x360:r=10:d=2'
        elif dark:
            source = 'color=c=0x050505:s=640x360:r=10:d=2'
        else:
            source = 'testsrc2=s=640x360:r=10:d=2'
        command = ['ffmpeg', '-nostdin', '-v', 'error', '-f', 'lavfi', '-i', source,
                   '-f', 'lavfi', '-i', 'sine=frequency=440:duration=2']
        if not black:
            detail = 'drawbox=x=100:y=70:w=320:h=180:color=0x303030:t=fill,' if dark else ''
            command += ['-vf', detail+"drawbox=color=black:t=fill:enable='lt(t,0.5)'"]
        subprocess.run(command + ['-c:v', 'libx264', '-pix_fmt', 'yuv420p', '-g', '1',
                                  '-c:a', 'aac', '-shortest', str(video)], check=True)
        track = bytes.fromhex('009924647889240000ff2f00')
        midi = b'MThd' + struct.pack('>IHHH', 6, 0, 1, 120) + b'MTrk' + struct.pack('>I', len(track)) + track
        song = dict(format='drum-song', version=1, songId='cover-test', revision=7,
                    title='Synthetic', artist='Test', midiChannel=10, videoOffsetSeconds=0,
                    midiBase64=base64.b64encode(midi).decode(),
                    video=dict(mime='video/mp4', base64=base64.b64encode(video.read_bytes()).decode()))
        path = self.root / 'test.drum'
        path.write_text(json.dumps(song))
        return path

    def run_export(self, package, target, sha=None):
        sha = sha or hashlib.sha256(package.read_bytes()).hexdigest()
        return subprocess.run([os.environ['DRUM_COVER_EXPORTER'], str(package), sha, str(target)],
                              capture_output=True, text=True, timeout=90)

    def test_native_fallback_parity_and_unchanged_package(self):
        package = self.package()
        before = package.read_bytes()
        a, b = self.root / 'a.jpg', self.root / 'b.jpg'
        first, second = self.run_export(package, a), self.run_export(package, b)
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(second.returncode, 0, second.stderr)
        result = json.loads(first.stdout)
        cover = result['cover']
        self.assertEqual((result['songId'], result['revision']), ('cover-test', 7))
        self.assertEqual((result['title'], result['artist'], result['videoHeight']), ('Synthetic', 'Test', 360))
        self.assertAlmostEqual(result['durationSeconds'], 2, delta=0.1)
        self.assertIn(result['difficulty'], range(1, 11))
        self.assertEqual((cover['width'], cover['height'], cover['mimeType']), (480, 270, 'image/jpeg'))
        self.assertEqual(cover['sha256'], hashlib.sha256(a.read_bytes()).hexdigest())
        self.assertEqual(cover['sizeBytes'], a.stat().st_size)
        self.assertLessEqual(cover['sizeBytes'], 1048576)
        self.assertEqual(a.read_bytes(), b.read_bytes())
        self.assertEqual(before, package.read_bytes())

    def test_wrong_hash_and_existing_output_fail_closed(self):
        package = self.package()
        target = self.root / 'new.jpg'
        self.assertNotEqual(self.run_export(package, target, '0' * 64).returncode, 0)
        self.assertFalse(target.exists())
        target.write_bytes(b'keep')
        self.assertNotEqual(self.run_export(package, target).returncode, 0)
        self.assertEqual(target.read_bytes(), b'keep')
        invalid = json.loads(package.read_text())
        invalid['revision'] = 0
        package.write_text(json.dumps(invalid))
        self.assertNotEqual(self.run_export(package, self.root/'invalid.jpg').returncode, 0)
        self.assertFalse((self.root/'invalid.jpg').exists())

    def test_black_video_is_not_published_as_cover(self):
        package = self.package(black=True)
        target = self.root / 'black.jpg'
        self.assertNotEqual(self.run_export(package, target).returncode, 0)
        self.assertFalse(target.exists())

    def test_dark_visible_video_is_not_rejected_as_black(self):
        package = self.package(dark=True)
        target = self.root/'dark.jpg'
        result = self.run_export(package, target)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(target.exists())
