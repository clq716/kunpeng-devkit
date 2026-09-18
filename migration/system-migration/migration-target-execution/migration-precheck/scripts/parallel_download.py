#!/usr/bin/env python3
"""Multi-connection parallel downloader for slow mirrors.

Used by prepare-packages.sh when single-stream curl is too slow.
Supports resume from existing .part files and automatic retry.

Resume strategy:
  - The full file range [0, total) is split into N chunks, each written
    to a .chunkN file. Ranges are always computed from 0 so they are
    deterministic across runs.
  - On timeout/failure, completed .chunkN files are preserved on disk.
  - On next run, existing .chunkN files are validated by size: if the
    file size matches the expected range size, the chunk is skipped;
    otherwise it is re-downloaded from scratch.
  - Any partial .part content from a failed curl run is discarded at
    start so chunk ranges stay deterministic.
  - Chunks are merged into the output file ONLY when all chunks are
    complete. Partial/missing chunks never get merged, preventing
    data misalignment that would break resume.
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
    """Return remote file size via HEAD request, 0 if unknown or on error.

    Many mirrors reject HEAD (405) or time out; returning 0 lets the caller
    fall back to a single curl that doesn't need a precomputed size.
    """
    try:
        req = Request(url, method='HEAD', headers={'User-Agent': USER_AGENT})
        with urlopen(req, timeout=CONNECT_TIMEOUT) as resp:
            return int(resp.headers.get('Content-Length', 0))
    except Exception as e:
        print(f'HEAD request failed ({e}), will fall back to single stream',
              file=sys.stderr)
        return 0


def download_chunk(url, start, end, part_path, results, chunk_id):
    """Download byte range [start, end] to part_path."""
    expected_size = end - start + 1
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
                        print(f'  [chunk {chunk_id}] deadline reached, aborting',
                              file=sys.stderr)
                        results[chunk_id] = None
                        return
                    data = resp.read(CHUNK_SIZE)
                    if not data:
                        break
                    f.write(data)
        actual_size = os.path.getsize(part_path)
        if actual_size == expected_size:
            results[chunk_id] = part_path
        else:
            print(f'  [chunk {chunk_id}] size mismatch: {actual_size}/{expected_size}',
                  file=sys.stderr)
            results[chunk_id] = None
    except Exception as e:
        print(f'  [chunk {chunk_id}] error: {e}', file=sys.stderr)
        results[chunk_id] = None


def is_chunk_complete(part_path, start, end):
    """Check if a .chunkN file already contains the full byte range."""
    if not os.path.exists(part_path):
        return False
    expected = end - start + 1
    actual = os.path.getsize(part_path)
    return actual == expected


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

    # If the output file is already complete, done.
    if os.path.exists(output) and os.path.getsize(output) >= total:
        print(f'File already complete: {os.path.getsize(output)} bytes')
        sys.exit(0)

    # parallel_download always splits the FULL file range [0, total) so that
    # .chunkN files have deterministic byte ranges across runs (enabling
    # safe resume). Any partial .part content from a failed curl run is
    # discarded — parallel_download is only invoked after curl has exhausted
    # its retries, so the partial content is not worth preserving at the
    # cost of breaking chunk-level resume.
    if os.path.exists(output):
        os.unlink(output)
    remaining = total

    print(f'Total: {total} bytes, connections: {connections}', file=sys.stderr)

    # Split total into parallel ranges starting from 0
    chunk_size = max(remaining // connections, 1024 * 1024)
    ranges = []
    pos = 0
    for i in range(connections):
        start = pos
        end = min(pos + chunk_size - 1, total - 1)
        if start > end:
            break
        ranges.append((start, end, i))
        pos = end + 1

    # Small file → single curl
    if len(ranges) <= 1:
        print(f'Small file ({remaining} bytes), using single curl', file=sys.stderr)
        rc = os.system(
            f'curl -fL --proto \'=https\' --proto-redir \'=https\' -C - '
            f'--connect-timeout {CONNECT_TIMEOUT} --max-time {MAX_TIME} '
            f'-o "{output}" "{url}" </dev/null >/dev/null 2>&1'
        )
        sys.exit(rc >> 8)

    # Identify which chunks still need downloading (skip already-complete ones)
    pending_ranges = []
    skipped = 0
    for start, end, cid in ranges:
        part_path = f'{output}.chunk{cid}'
        if is_chunk_complete(part_path, start, end):
            skipped += 1
        else:
            pending_ranges.append((start, end, cid))

    if skipped > 0:
        print(f'Resuming: {skipped}/{len(ranges)} chunks already complete, '
              f'{len(pending_ranges)} to download', file=sys.stderr)

    if not pending_ranges:
        # All chunks already complete, proceed to merge
        print('All chunks already complete, merging...', file=sys.stderr)
    else:
        print(f'Downloading {len(pending_ranges)} chunks', file=sys.stderr)
        results = {}
        threads = []
        for start, end, cid in pending_ranges:
            part_path = f'{output}.chunk{cid}'
            # Truncate any partial/stale chunk file before re-downloading
            try:
                os.unlink(part_path)
            except FileNotFoundError:
                pass
            t = threading.Thread(target=download_chunk,
                                 args=(url, start, end, part_path, results, cid),
                                 daemon=True)
            t.start()
            threads.append(t)

        # Wait and show progress
        for t in threads:
            while t.is_alive():
                if DEADLINE and time.monotonic() >= DEADLINE:
                    print('\n  deadline reached, stopping wait for remaining chunks',
                          file=sys.stderr)
                    break
                downloaded = 0
                for _, _, cid in ranges:
                    part_path = f'{output}.chunk{cid}'
                    if os.path.exists(part_path):
                        downloaded += os.path.getsize(part_path)
                pct = downloaded * 100 // total
                print(f'\r  Progress: {downloaded}/{total} bytes ({pct}%)',
                      end='', file=sys.stderr, flush=True)
                t.join(timeout=5)
            else:
                continue
            # deadline reached: stop waiting remaining threads
            break

        # If deadline broke the loop, give remaining threads a short grace
        # period to return on their own (download_chunk checks DEADLINE
        # between reads). Threads are daemon=True so sys.exit won't block
        # on them; any partial .chunkN left by a killed thread is caught
        # by the is_chunk_complete check below and re-downloaded next run.
        if DEADLINE and time.monotonic() >= DEADLINE:
            for t in threads:
                if t.is_alive():
                    t.join(timeout=5)

    # Check if ALL chunks are complete before merging
    all_complete = True
    incomplete_chunks = []
    for start, end, cid in ranges:
        part_path = f'{output}.chunk{cid}'
        if not is_chunk_complete(part_path, start, end):
            all_complete = False
            incomplete_chunks.append(cid)

    if not all_complete:
        # Do NOT merge incomplete chunks — this prevents data misalignment
        # that would corrupt the output file and break curl -C - resume.
        # Completed .chunkN files are preserved for the next run.
        print(f'Download incomplete: {len(incomplete_chunks)}/{len(ranges)} chunks '
              f'missing or incomplete (kept: {len(ranges) - len(incomplete_chunks)})',
              file=sys.stderr)
        print(f'Completed chunks preserved for resume: {output}.chunk*', file=sys.stderr)
        sys.exit(1)

    # All chunks complete — safe to merge in order
    print(f'  All {len(ranges)} chunks complete, merging...', file=sys.stderr)
    merged = 0
    with open(output, 'wb') as out_f:
        for start, end, cid in ranges:
            part_path = f'{output}.chunk{cid}'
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
