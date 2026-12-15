"""Download a public Hugging Face model file with durable, verified HTTP resume."""

import argparse
from contextlib import contextmanager
from datetime import datetime
from email.utils import parsedate_to_datetime
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import sys
import time
from urllib.parse import quote, urljoin, urlsplit
from uuid import uuid4

import requests
from urllib3.exceptions import HTTPError as StreamError


MIB = 1024 ** 2
BLOCK = 64 * 1024
DEFAULT_SOURCES = ["https://huggingface.co", "https://hf-mirror.com"]
COMMIT = re.compile(r"[0-9a-f]{40}")
SHA256 = re.compile(r"[0-9a-f]{64}")
REPO = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*/[A-Za-z0-9_][A-Za-z0-9_.-]*")
CONTENT_RANGE = re.compile(r"bytes (\d+)-(\d+)/(\d+)")
RESERVED = re.compile(r"(?i)(?:CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])(?:\..*)?")


class StopTask(Exception):
    pass


class Retry(Exception):
    def __init__(self, message, *, status=None, delay=0):
        super().__init__(message)
        self.status = status
        self.delay = delay


def safe_segments(value):
    parts = value.split("/")
    for part in parts:
        if (not part or part in {".", ".."} or part.endswith((" ", "."))
                or re.search(r'[\x00-\x1f<>:"\\|?*]', part) or RESERVED.fullmatch(part)):
            raise StopTask(f"Invalid Windows path segment: {part!r}")
    return parts


def checked_url(url):
    parsed = urlsplit(url)
    local = parsed.hostname in {"127.0.0.1", "localhost", "::1"}
    if not parsed.hostname or parsed.username or parsed.password or not (
            parsed.scheme == "https" or (parsed.scheme == "http" and local)):
        raise StopTask("Only HTTPS origins and loopback HTTP test origins are accepted")
    return parsed


def retry_after(value):
    try:
        delay = int(value)
    except (ValueError, TypeError):
        try:
            delay = parsedate_to_datetime(value).timestamp() - time.time()
        except (ValueError, TypeError, OverflowError):
            delay = 0
    return min(3600, max(0, delay))


class Reporter:
    def __init__(self, path):
        self.path = path

    def __call__(self, line):
        now = datetime.now().astimezone().isoformat(timespec="seconds")
        with self.path.open("a", encoding="utf-8") as log:
            log.write(f"{now} {line}\n")
        print(line, flush=True)


def write_state(path, data):
    temp = path.with_name(path.name + ".tmp")
    with temp.open("w", encoding="utf-8") as stream:
        json.dump(data, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    for attempt in range(5):
        try:
            os.replace(temp, path)
            return
        except PermissionError:
            if attempt == 4:
                raise
            time.sleep(0.15)


@contextmanager
def task_lock(path):
    with path.open("a+b") as lock:
        if not path.stat().st_size:
            lock.write(b"\0")
            lock.flush()
        lock.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise StopTask("Another process is already handling this job") from exc
        yield


def load_state(path):
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
        if state["version"] != 1 or not isinstance(state["job"], dict):
            raise ValueError("incompatible job state")
        return state
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise StopTask(f"Cannot read job state: {path}") from error


class Hub:
    def __init__(self, job):
        self.job = job
        self.session = requests.Session()
        # Inherit proxy and CA environment only. Do not use netrc or HF tokens.
        self.session.trust_env = False
        self.verify = os.getenv("REQUESTS_CA_BUNDLE") or os.getenv("CURL_CA_BUNDLE") or True

    def resolve(self, origin, revision, method, byte_range=None, nonce=False):
        repo = quote(self.job["repo"], safe="/")
        filename = quote(self.job["file"], safe="/")
        url = f"{origin}/{repo}/resolve/{quote(revision, safe='')}/{filename}"
        if nonce:
            url += f"?download=true&hf_fetch={uuid4().hex}"
        headers = {"Accept-Encoding": "identity", "Cache-Control": "no-cache", "User-Agent": "hf-fetch-resume/1"}
        if byte_range:
            headers["Range"] = byte_range
        for _ in range(8):
            parsed = checked_url(url)
            proxy = self.job["proxy"]
            if parsed.hostname in {"127.0.0.1", "localhost", "::1"}:
                proxies = {}
            else:
                proxies = {"http": proxy, "https": proxy} if proxy else requests.utils.get_environ_proxies(url)
            try:
                res = self.session.request(method, url, headers=headers, stream=True, allow_redirects=False,
                                           timeout=(self.job["connect_timeout"], self.job["read_timeout"]),
                                           proxies=proxies, verify=self.verify)
            except requests.RequestException as exc:
                raise Retry(f"{parsed.hostname}: {type(exc).__name__}") from exc
            has_hub_metadata = method == "HEAD" and res.headers.get("X-Repo-Commit")
            if res.status_code in {301, 302, 303, 307, 308} and res.headers.get("Location") and not has_hub_metadata:
                url = urljoin(url, res.headers["Location"])
                res.close()
                continue
            return res
        raise Retry("Too many redirects")

    def metadata(self, origin, revision):
        with self.resolve(origin, revision, "HEAD") as res:
            status = res.status_code
            if status not in {200, 301, 302, 303, 307, 308}:
                raise Retry(f"metadata HTTP {status}", status=status, delay=retry_after(res.headers.get("Retry-After")))
            commit = res.headers.get("X-Repo-Commit", "").lower()
            etag = (res.headers.get("X-Linked-Etag") or res.headers.get("ETag", "")).removeprefix('W/').strip('"').lower()
            size = res.headers.get("X-Linked-Size") or (res.headers.get("Content-Length") if status == 200 else "")
            if not COMMIT.fullmatch(commit) or not size or not size.isdecimal():
                raise Retry("Hub commit or exact file size unavailable")
            if SHA256.fullmatch(etag):
                algorithm = "sha256"
                if self.job["sha256"] and self.job["sha256"] != etag:
                    raise Retry("Hub SHA-256 conflicts with the supplied SHA-256")
            elif COMMIT.fullmatch(etag):
                algorithm = "git-sha1"
            elif self.job["sha256"]:
                algorithm, etag = "sha256", self.job["sha256"]
            else:
                raise Retry("Hub checksum unavailable; supply a trusted --sha256")
            return {"commit": commit, "size": int(size), "algorithm": algorithm, "digest": etag}


def human(size):
    return f"{size / MIB:,.2f} MiB"


def show_progress(report, offset, size, rate):
    remaining = size - offset
    percent = 100 * offset / size if size else 100
    eta = f"{remaining / rate / 60:.1f} min" if rate > 0 else "--"
    report(f"{percent:6.2f}%  {human(offset)}/{human(size)}  left {human(remaining)}"
           f"  {human(rate)}/s  ETA {eta}")


def verify_file(file, meta, extra_sha256, report):
    algorithm = meta["algorithm"]
    primary = hashlib.sha256() if algorithm == "sha256" else hashlib.sha1(usedforsecurity=False)
    extra = hashlib.sha256() if extra_sha256 and algorithm != "sha256" else None
    if file.stat().st_size != meta["size"]:
        raise StopTask(f"File size mismatch: {file}")
    if algorithm == "git-sha1":
        primary.update(f"blob {meta['size']}\0".encode("ascii"))
    confirmed = 0
    last = time.monotonic()
    with file.open("rb") as stream:
        for chunk in iter(lambda: stream.read(4 * MIB), b""):
            primary.update(chunk)
            if extra:
                extra.update(chunk)
            confirmed += len(chunk)
            if time.monotonic() - last >= 10:
                report(f"Verifying {human(confirmed)}/{human(meta['size'])}")
                last = time.monotonic()
    digest = primary.hexdigest()
    if digest != meta["digest"] or (extra and extra.hexdigest() != extra_sha256):
        raise StopTask(f"Checksum mismatch; preserved {file}. Move the bad file aside before retrying.")
    report(f"Verified {algorithm}: {digest}")


def transfer(hub, origin, meta, part, start, report):
    config = hub.job
    size = meta["size"]
    end = min(start + config["segment_mib"] * MIB, size) - 1
    range_header = f"bytes={start}-{end}"
    with hub.resolve(origin, meta["commit"], "GET", range_header, nonce=True) as res:
        host = urlsplit(res.url).hostname
        response_range = CONTENT_RANGE.fullmatch(res.headers.get("Content-Range", ""))
        exact = res.status_code == 206 and response_range and tuple(map(int, response_range.groups())) == (start, end, size)
        full = (res.status_code == 200 and start == 0 and end == size - 1
                and res.headers.get("Content-Length") == str(size))
        if not (exact or full):
            raise Retry(f"{host}: HTTP {res.status_code}, expected {range_header}; no bytes appended",
                        status=res.status_code, delay=retry_after(res.headers.get("Retry-After")))
        if res.headers.get("Content-Encoding", "identity").lower() != "identity":
            raise Retry(f"{host}: compressed response refused; no bytes appended")
        content_length = res.headers.get("Content-Length")
        if content_length is not None and content_length != str(end - start + 1):
            raise Retry(f"{host}: invalid Content-Length; no bytes appended")
        report(f"{host}: HTTP {res.status_code}, receiving {range_header}")
        begin = last = time.monotonic()
        synced = last
        offset = last_offset = sync_offset = stall_offset = start
        stall_from = begin
        limit = config["limit_mib"] * MIB
        with part.open("ab", buffering=0) as file:
            try:
                for chunk in iter(lambda: res.raw.read1(BLOCK, decode_content=False), b""):
                    if offset + len(chunk) > end + 1:
                        raise Retry("Response body exceeded the validated range")
                    if file.write(chunk) != len(chunk):
                        raise OSError("Short local disk write")
                    offset += len(chunk)
                    if limit:
                        time.sleep(max(0, begin + (offset - start) / limit - time.monotonic()))
                    now = time.monotonic()
                    if now - synced >= 10 or offset - sync_offset >= 16 * MIB:
                        os.fsync(file.fileno())
                        synced, sync_offset = now, offset
                    if now - last >= 5:
                        show_progress(report, offset, size, (offset - last_offset) / (now - last))
                        last, last_offset = now, offset
                    if now - stall_from >= config["stall_seconds"]:
                        if (offset - stall_offset) / (now - stall_from) < config["stall_bps"]:
                            raise Retry(f"Low throughput below {config['stall_bps']} B/s")
                        stall_from, stall_offset = now, offset
            except (requests.RequestException, StreamError) as exc:
                raise Retry(f"{host}: {type(exc).__name__} while reading body") from exc
            finally:
                os.fsync(file.fileno())
        if offset != end + 1:
            raise Retry(f"{host}: premature EOF at byte {offset}")
        show_progress(report, offset, size, (offset - start) / max(0.001, time.monotonic() - begin))


def backoff(report, failures, job, server_delay):
    if job["attempts"] and failures >= job["attempts"]:
        raise StopTask("Retry budget exhausted; run the same job to resume")
    wait = max(server_delay, min(300, job["retry_delay"] * 2 ** min(failures - 1, 8)))
    report(f"Retrying in {wait:g}s")
    time.sleep(wait)


def get_manifest(hub, report):
    failures = 0
    while True:
        errors = []
        for origin in hub.job["sources"]:
            try:
                meta = hub.metadata(origin, hub.job["revision"])
                report(f"Pinned {meta['commit']} from {origin}: {meta['size']} bytes")
                return meta, origin
            except Retry as exc:
                errors.append(exc)
                report(f"{origin}: {exc}")
        if errors and all(exc.status in {400, 401, 403, 404, 410} for exc in errors):
            raise StopTask("All sources rejected metadata. Check the file path, revision, and public access.")
        failures += 1
        backoff(report, failures, hub.job, max(err.delay for err in errors))


def run_job(state, job_path, output, part, report, force_verify=False):
    job = state["job"]
    hub = Hub(job)
    meta = state.get("meta")
    approved = set()
    if meta is None:
        if part.exists():
            raise StopTask("Found a .part file without a pinned manifest; kept it untouched")
        meta, origin = get_manifest(hub, report)
        state.update(meta=meta, metadata_origin=origin)
        write_state(job_path, state)
        approved.add(origin)
    if output.exists():
        stat = output.stat()
        if force_verify or state.get("verified") != [stat.st_size, stat.st_mtime_ns]:
            verify_file(output, meta, job["sha256"], report)
            state["verified"] = [stat.st_size, stat.st_mtime_ns]
            write_state(job_path, state)
        report(f"Complete: {output}")
        return
    if force_verify:
        raise StopTask("The final file does not exist yet")

    sources = job["sources"]
    failures = source_index = 0
    offset = part.stat().st_size if part.exists() else 0
    if offset > meta["size"]:
        raise StopTask("Partial file is larger than the pinned file; kept it untouched")
    if shutil.disk_usage(output.parent).free < meta["size"] - offset:
        raise StopTask("Insufficient free disk space for the remaining bytes; partial retained")
    report(f"Start/resume at byte {offset}/{meta['size']}")
    if meta["size"] == 0:
        part.touch(exist_ok=True)
    while offset < meta["size"]:
        origin = sources[source_index]
        try:
            if origin not in approved:
                if hub.metadata(origin, meta["commit"]) != meta:
                    raise Retry("Pinned commit, length or checksum differs; source not used")
                approved.add(origin)
            transfer(hub, origin, meta, part, offset, report)
            offset = part.stat().st_size
            failures = 0
        except Retry as exc:
            new_offset = part.stat().st_size if part.exists() else 0
            failures = 1 if new_offset > offset else failures + 1
            offset = new_offset
            report(f"{origin}: {exc}; preserved {offset} bytes")
            source_index = (source_index + 1) % len(sources)
            backoff(report, failures, job, exc.delay)
    report("Checking complete file before publishing")
    verify_file(part, meta, job["sha256"], report)
    if output.exists():
        raise StopTask("A file appeared at the final path; partial kept untouched")
    os.rename(part, output)
    stat = output.stat()
    state["verified"] = [stat.st_size, stat.st_mtime_ns]
    write_state(job_path, state)
    report(f"Complete: {output}")


def settings(args):
    if not REPO.fullmatch(args.repo):
        raise StopTask("Use a model repo in owner/name form")
    safe_segments(args.repo)
    safe_segments(args.file)
    if args.sha256 and not SHA256.fullmatch(args.sha256.lower()):
        raise StopTask("--sha256 must be a 64-digit hexadecimal digest")
    sources = list(dict.fromkeys(item.rstrip("/") for item in (args.source or DEFAULT_SOURCES)))
    for origin in sources:
        endpoint = checked_url(origin)
        if endpoint.path or endpoint.query or endpoint.fragment:
            raise StopTask("--source must be a Hub-compatible origin without a path")
    if args.proxy:
        proxy = urlsplit(args.proxy)
        if (proxy.scheme not in {"http", "https"} or not proxy.hostname or proxy.username or proxy.password
                or proxy.path not in {"", "/"} or proxy.query or proxy.fragment):
            raise StopTask("--proxy requires an HTTP(S) proxy URL without credentials")
    decimals = (args.connect_timeout, args.read_timeout, args.stall_seconds, args.retry_delay, args.limit_mib)
    if (not all(map(math.isfinite, decimals))
            or not 1 <= args.segment_mib <= 256 or args.connect_timeout <= 0 or args.read_timeout <= 0
            or args.stall_seconds <= 0 or args.stall_bps < 0 or args.attempts < 0
            or args.retry_delay < 0 or args.limit_mib < 0):
        raise StopTask("Invalid timeout, speed, segment or retry setting")
    if args.limit_mib and args.stall_bps >= args.limit_mib * MIB:
        raise StopTask("--stall-bps must be lower than the requested bandwidth cap")
    return {"repo": args.repo, "file": args.file, "revision": args.revision,
            "sha256": args.sha256.lower() if args.sha256 else None, "sources": sources, "proxy": args.proxy,
            "segment_mib": args.segment_mib, "connect_timeout": args.connect_timeout, "read_timeout": args.read_timeout,
            "stall_seconds": args.stall_seconds, "stall_bps": args.stall_bps, "attempts": args.attempts,
            "retry_delay": args.retry_delay, "limit_mib": args.limit_mib}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repo", nargs="?")
    parser.add_argument("file", nargs="?")
    parser.add_argument("--dest", type=Path, default=Path("downloads"))
    parser.add_argument("--revision", default="main")
    parser.add_argument("--source", action="append", help="Hub-compatible HTTPS origin, repeatable")
    parser.add_argument("--sha256", help="Optional independent trusted publisher SHA-256")
    parser.add_argument("--proxy", help="Per-job HTTP(S) proxy without credentials")
    parser.add_argument("--limit-mib", type=float, default=1.0, help="MiB/s cap, 0 for unlimited")
    parser.add_argument("--segment-mib", type=int, default=32)
    parser.add_argument("--connect-timeout", type=float, default=15)
    parser.add_argument("--read-timeout", type=float, default=35)
    parser.add_argument("--stall-seconds", type=float, default=120)
    parser.add_argument("--stall-bps", type=int, default=1024)
    parser.add_argument("--retry-delay", type=float, default=5)
    parser.add_argument("--attempts", type=int, default=0, help="Consecutive failed attempts, 0 for no limit")
    parser.add_argument("--job", type=Path, help="Resume using the saved .hf-job.json")
    parser.add_argument("--prepare", action="store_true", help="Write a job without making network requests")
    parser.add_argument("--status", action="store_true", help="Read local saved progress without using the network")
    parser.add_argument("--verify", action="store_true", help="Recompute the checksum of a completed file")
    args = parser.parse_args()
    report = None
    try:
        if args.job:
            if args.repo or args.file or args.prepare or not args.job.name.endswith(".hf-job.json"):
                raise StopTask("Use --job PATH alone, optionally with --status or --verify")
            job_path = args.job.resolve()
            output = job_path.with_name(job_path.name.removesuffix(".hf-job.json"))
        else:
            if not args.repo or not args.file:
                parser.error("provide REPO and FILE, or --job PATH")
            job = settings(args)
            output = args.dest.resolve().joinpath(*safe_segments(job["repo"]), *safe_segments(job["file"]))
            job_path = output.with_name(output.name + ".hf-job.json")
        part = output.with_name(output.name + ".part")
        if args.status:
            state = load_state(job_path)
            meta = state.get("meta")
            local = output if output.exists() else part
            have = local.stat().st_size if local.exists() else 0
            print(json.dumps({"file": str(output), "bytes_present": have,
                              "total_bytes": meta["size"] if meta else None,
                              "published": output.exists(), "commit": meta["commit"] if meta else None},
                             ensure_ascii=False, indent=2))
            return 0
        if not args.job:
            output.parent.mkdir(parents=True, exist_ok=True)
        elif not job_path.is_file():
            raise StopTask(f"Saved job not found: {job_path}")
        report = Reporter(output.with_name(output.name + ".hf.log"))
        with task_lock(output.with_name(output.name + ".hf.lock")):
            if job_path.exists():
                state = load_state(job_path)
                if not args.job and any(state["job"][k] != job[k] for k in ("repo", "file", "revision", "sha256")):
                    raise StopTask("This path already has a different job identity; use a separate destination")
                if not args.job:
                    state["job"] = job
                    write_state(job_path, state)
            else:
                state = {"version": 1, "job": job}
                write_state(job_path, state)
            report(f"Job: {job_path}")
            if not args.prepare:
                run_job(state, job_path, output, part, report, args.verify)
        return 0
    except KeyboardInterrupt:
        (report or print)("Interrupted; rerun the saved job to resume")
        return 130
    except (StopTask, OSError, ValueError) as exc:
        try:
            (report or print)(f"Stopped: {exc}")
        except OSError:
            print(f"Stopped: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
