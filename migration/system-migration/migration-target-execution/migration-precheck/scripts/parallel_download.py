#!/usr/bin/env python3
"""Multi-connection parallel downloader for slow mirrors.

Used by prepare-packages.sh when single-stream curl is too slow.
Supports resume from existing .part files and automatic retry.
"""
import os
import sys
import threading
import time
from urllib.request import Request, urlopen

USER_AGENT = 'curl/7.81.0'
CHUNK_SIZE = 65536
CONNECT_TIMEOUT = int(os.environ.get('DL_CONNECT_TIMEOUT', '10'))
MAX_TIME = int(os.environ.get('DL_MAX_TIME', '600'))
READ_TIMEOUT = max(MAX_TIME, 300)

# Global download deadline (monotonic seconds). Set in main(), checked in
# download_chunk() so a slow mirror cannot run past MAX_TIME.
DEADLINE: float = 0.0


def get_content_length(url):
    """Return remote file size via HEAD request, 0 if unknown."""
    req = Request(url, method='HEAD', headers={'User-Agent': USER_AGENT})
    with urlopen(req, timeout=CONNECT_TIMEOUT) as resp:
        return int(resp.headers.get('Content-Length', 0))


def download_chunk(url, start, end, part_path, results, chunk_id):
    """Download byte range [start, end] to part_path."""
    headers = {
        'User-Agent': USER_AGENT,
        'Range': f'bytes={start}-{end}',
    }
    req = Request(url, headers=headers)
    try:
        with urlopen(req, timeout=READ_TIMEOUT) as resp:
            with open(part_path, 'wb') as f:
                while True:
                    if DEADLINE and time.monotonic() >= DEADLINE:
                        print(f'  [chunk {chunk_id}] deadline reached, aborting', file=sys.stderr)
                        results[chunk_id] = None
                        return
                    data = resp.read(CHUNK_SIZE)
                    if not data:
                        break
                    f.write(data)
        results[chunk_id] = part_path
    except Exception as e:
        print(f'  [chunk {chunk_id}] error: {e}', file=sys.stderr)
        results[chunk_id] = None


def main():
    global DEADLINE
    if len(sys.argv) < 3:
        print('Usage: parallel_download.py <url> <output> [connections=6]', file=sys.stderr)
        sys.exit(2)
    url = sys.argv[1]
    output = sys.argv[2]
    connections = int(sys.argv[3]) if len(sys.argv) > 3 else 6

    # Whole-download deadline: a slow mirror cannot run past MAX_TIME seconds.
    DEADLINE = time.monotonic() + MAX_TIME

    total = get_content_length(url)
    if total == 0:
        print('Cannot determine file size, falling back to single stream', file=sys.stderr)
        rc = os.system(
            f'curl -fL --proto \'=https\' --proto-redir \'=https\' -C - '
            f'--connect-timeout {CONNECT_TIMEOUT} --max-time {MAX_TIME} '
            f'-o "{output}" "{url}" </dev/null >/dev/null 2>&1'
        )
        sys.exit(rc >> 8)

    # Determine existing download progress
    existing = 0
    if os.path.exists(output):
        existing = os.path.getsize(output)

    if existing >= total:
        print(f'File already complete: {existing} bytes')
        sys.exit(0)

    remaining = total - existing
    print(f'Total: {total} bytes, existing: {existing}, remaining: {remaining}, '
          f'connections: {connections}', file=sys.stderr)

    # Split remaining into parallel ranges
    chunk_size = max(remaining // connections, 1024 * 1024)
    ranges = []
    pos = existing
    for i in range(connections):
        start = pos
        end = min(pos + chunk_size - 1, total - 1)
        if start > end:
            break
        ranges.append((start, end, i))
        pos = end + 1

    # Small remaining → single curl resume
    if len(ranges) <= 1:
        print(f'Small remaining ({remaining} bytes), using single curl resume', file=sys.stderr)
        rc = os.system(
            f'curl -fL --proto \'=https\' --proto-redir \'=https\' -C - '
            f'--connect-timeout {CONNECT_TIMEOUT} --max-time {MAX_TIME} '
            f'-o "{output}" "{url}" </dev/null >/dev/null 2>&1'
        )
        sys.exit(rc >> 8)

    print(f'Downloading {remaining} bytes in {len(ranges)} chunks from byte {existing}',
          file=sys.stderr)
    results = {}
    threads = []
    for start, end, cid in ranges:
        part_path = f'{output}.chunk{cid}'
        t = threading.Thread(target=download_chunk,
                             args=(url, start, end, part_path, results, cid))
        t.start()
        threads.append(t)

    # Wait and show progress
    for t in threads:
        while t.is_alive():
            if DEADLINE and time.monotonic() >= DEADLINE:
                print('\n  deadline reached, stopping wait for remaining chunks', file=sys.stderr)
                break
            downloaded = existing
            for i in range(len(ranges)):
                part_path = f'{output}.chunk{i}'
                if os.path.exists(part_path):
                    downloaded += os.path.getsize(part_path)
            pct = downloaded * 100 // total
            print(f'\r  Progress: {downloaded}/{total} bytes ({pct}%)', end='', file=sys.stderr, flush=True)
            t.join(timeout=5)
        else:
            continue
        # deadline reached: stop waiting remaining threads
        break

    # Merge completed chunks
    merged = 0
    with open(output, 'ab') as out_f:
        for _, _, cid in ranges:
            part_path = results.get(cid)
            if part_path and os.path.exists(part_path):
                with open(part_path, 'rb') as part_f:
                    out_f.write(part_f.read())
                os.unlink(part_path)
                merged += 1
    print(f'  Merged {merged}/{len(ranges)} chunks', file=sys.stderr)

    final_size = os.path.getsize(output)
    if final_size >= total:
        print(f'Download complete: {final_size} bytes')
        sys.exit(0)
    else:
        print(f'Download incomplete: {final_size}/{total} bytes', file=sys.stderr)
        sys.exit(1)


if __name__ == '__main__':
    main()
