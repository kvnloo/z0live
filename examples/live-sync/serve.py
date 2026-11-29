"""Serve only the fictional replay, on loopback. macOS speech is generated offline."""
import argparse
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import shutil
import subprocess
import tempfile


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port', type=int, default=0)
    parser.add_argument('--tmp', type=Path, help='Parent directory for disposable assets')
    args = parser.parse_args()
    here = Path(__file__).resolve().parent
    with tempfile.TemporaryDirectory(dir=args.tmp) as directory:
        root = Path(directory)
        for name in ('index.html', 'replay.mjs'):
            shutil.copyfile(here / name, root / name)
        for stem, text in [('checks', 'The link check passed. All sample links are reachable.'),
                           ('reports', 'The release summary is ready. You can review it on the reports page.')]:
            source = root / (stem + '.aiff')
            subprocess.run(['/usr/bin/say', '-o', str(source), text], check=True)
            subprocess.run(['/usr/bin/afconvert', '-f', 'WAVE', '-d', 'LEI16', str(source),
                            str(root / (stem + '.wav'))], check=True)
            source.unlink()
        handler = partial(SimpleHTTPRequestHandler, directory=root)
        with ThreadingHTTPServer(('127.0.0.1', args.port), handler) as server:
            print(f'http://127.0.0.1:{server.server_port}/', flush=True)
            server.serve_forever()


if __name__ == '__main__':
    main()
