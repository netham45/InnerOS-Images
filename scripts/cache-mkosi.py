"""Fetch and verify the mkosi source before it enters the Docker build context."""
import hashlib
from pathlib import Path
import shutil
import sys
import tempfile
from urllib.error import HTTPError
from urllib.request import urlopen


def verify(path, expected):
    with path.open('rb') as stream:
        actual = hashlib.file_digest(stream, 'sha256').hexdigest()
    if actual != expected:
        sys.exit(f'{path}: SHA256 mismatch: expected {expected}, got {actual}')


archive, upstream, expected = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
if not archive.is_file():
    mirror = f'https://github.com/netham45/InnerOS-Images/releases/download/deps-cache/{archive.name}'
    try:
        response = urlopen(mirror, timeout=120)
    except HTTPError as exc:
        if exc.code != 404:
            raise
        exc.close()
        print(f'No mirror asset for {archive.name}; fetching {upstream}', file=sys.stderr)
        response = urlopen(upstream, timeout=120)
    with response:
        archive.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=archive.parent) as directory:
            staged = Path(directory) / archive.name
            with staged.open('wb') as stream:
                shutil.copyfileobj(response, stream)
            verify(staged, expected)
            staged.replace(archive)
else:
    verify(archive, expected)
