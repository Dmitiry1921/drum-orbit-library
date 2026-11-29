"""Build the read-only exporter against an isolated snapshot of the real native code."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile


def build(app_root, output):
    output = Path(output).resolve()
    if output.exists() or output.with_suffix('.sources.json').exists():
        raise ValueError('Use a new output path')
    native = Path(app_root).resolve() / 'groove/native'
    source_files = [native / 'Sources' / name for name in
                    ('Song.swift', 'EmbeddedVideo.swift', 'MIDIParser.swift', 'NativeMedia.swift')]
    with tempfile.TemporaryDirectory(prefix='drum-cover-build-') as temporary:
        work = Path(temporary)
        hashes = {}
        for source in source_files:
            relative = source.relative_to(native)
            target = work / relative
            target.parent.mkdir(exist_ok=True)
            data = source.read_bytes()
            hashes[str(relative)] = hashlib.sha256(data).hexdigest()
            if source.name == 'Song.swift' and b'#if !DRUM_AGENT_WORKER\nstruct LocalSong:' not in data:
                # The unused local-library index depends on the whole UI/catalogue model.
                # Newer sources guard it with DRUM_AGENT_WORKER (set below); older ones are cut.
                # Keep the actual Package, MIDI, SongLoader and validation code unchanged.
                start = data.index(b'struct LocalSong:')
                end = data.index(b'enum SongFailure:', start)
                data = data[:start] + data[end:]
            target.write_bytes(data)
        runner = Path(__file__).with_name('export_cover.swift')
        shutil.copyfile(runner, work / runner.name)
        hashes[runner.name] = hashlib.sha256(runner.read_bytes()).hexdigest()
        subprocess.run(['swiftc', '-whole-module-optimization', '-Onone', '-D', 'DRUM_AGENT_WORKER', '-module-cache-path',
                        str(work / 'modules'), '-parse-as-library',
                        *map(str, sorted(work.glob('Sources/*.swift'))),
                        str(work / runner.name),
                        '-o', str(work / 'export-cover')], check=True)
        output.parent.mkdir(parents=True, exist_ok=True)
        # A hard link fails if another process has occupied the requested destination.
        fd, name = tempfile.mkstemp(dir=output.parent, prefix='.cover-build-')
        temporary_output = Path(name)
        try:
            with os.fdopen(fd, 'wb') as stream:
                stream.write((work / 'export-cover').read_bytes())
            temporary_output.chmod(0o755)
            os.link(temporary_output, output)
        finally:
            temporary_output.unlink(missing_ok=True)
        with output.with_suffix('.sources.json').open('x') as stream:
            stream.write(json.dumps(hashes, indent=2) + '\n')
    return output


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--app-root', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    print(build(args.app_root, args.output))
