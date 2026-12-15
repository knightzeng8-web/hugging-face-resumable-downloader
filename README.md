# Hugging Face Resumable Downloader

A small, dependency-light downloader for **public Hugging Face model files** that treats interrupted downloads as a normal event: byte-exact HTTP Range resume, a pinned repository commit with mandatory checksum verification, and optional Windows Task Scheduler integration that resumes the job at logon.

The core downloader is plain Python and works on any platform with Python 3.10+. The scheduled-resume helper is Windows-only.

中文说明见 [docs/zh-CN.md](docs/zh-CN.md).

## Advantages

- **Interruptions never cost you the download.** This is the case that motivated the tool: switching a VPN changed the CDN edge and the server closed the transfer mid-stream; a Ctrl+C or a restart in another client then found an empty download directory and re-downloaded from byte 0. Here every received byte is appended to `<file>.part` immediately, so the next run requests the range starting at the current `.part` size — whether the interruption was a VPN/CDN switch, Ctrl+C, a killed process, or a reboot. Verified in practice across several network switches with 36 GB of GGUF shards.
- **Resume from the exact byte already on disk.** Every retry re-resolves a fresh signed URL from the pinned commit and asks for the range starting at the current `.part` size.
- **Pinned content.** The first run stores the repository commit, exact file size, and checksum (SHA-256 for LFS/Xet files, Git blob SHA-1 for regular files) in a `.hf-job.json` file. Later runs reuse that identity; a moving `main` branch cannot silently change the bytes mid-download.
- **Verify before publishing.** The `.part` file is renamed to the final filename only after the size and checksum match. A bad download is never handed to a model runner.
- **Survives real-world network changes.** Retries use backoff and `Retry-After`, alternate between `huggingface.co` and `hf-mirror.com` after re-validating the pinned metadata, and never append bytes from a misbehaving response.
- **Background resume.** `HfResumeTask.ps1` registers the saved job as a Windows scheduled task that runs at logon with `pythonw.exe`, has no execution-time limit, and restarts after a crash.

## Requirements

- Python 3.10+ (tested with 3.14)
- `requests>=2.32`, `urllib3>=2,<3`
- Windows 10/11 for `HfResumeTask.ps1` and the Task Scheduler workflow; the downloader itself is cross-platform

```powershell
python -m pip install -r requirements.txt
```

## Install

```powershell
git clone https://github.com/knightzeng8-web/hugging-face-resumable-downloader
cd hugging-face-resumable-downloader
```

## Quick start

Download one file from a public repository (`owner/name` form required). The file path may contain subdirectories:

```powershell
python .\hf_fetch.py 'org/repo' 'model-Q4_K_M.gguf' --dest 'D:\HF-Downloads'
```

The download is saved to `D:\HF-Downloads\org\repo\model-Q4_K_M.gguf`.

The default speed cap is 1 MiB/s. Remove it or choose another cap:

```powershell
python .\hf_fetch.py 'org/repo' 'model-Q4_K_M.gguf' --dest 'D:\HF-Downloads' --limit-mib 0
python .\hf_fetch.py 'org/repo' 'model-Q4_K_M.gguf' --dest 'D:\HF-Downloads' --limit-mib 0.3
```

Sharded models (for example a GGUF split into `-00001-of-00002.gguf` and `-00002-of-00002.gguf`): run the command once per file, with the same `--dest`. Both parts end up in the same directory.

Pin a specific revision or supply an independent checksum at creation time:

```powershell
python .\hf_fetch.py 'org/repo' 'model.gguf' --dest 'D:\HF-Downloads' --revision v1.0 --sha256 <64-hex-digits>
```

## Resume, status and verification

After Ctrl+C, a crash, a reboot, or a network change, resume with the saved job:

```powershell
python .\hf_fetch.py --job 'D:\HF-Downloads\org\repo\model.gguf.hf-job.json'
```

Useful local-only commands (no network access):

```powershell
python .\hf_fetch.py --job '...\model.gguf.hf-job.json' --status
python .\hf_fetch.py --job '...\model.gguf.hf-job.json' --verify
```

`--status` prints the bytes present and whether the final file has been published. `--verify` recomputes the checksum of a completed file.

Files created next to the download:

| File | Purpose |
| --- | --- |
| `<file>.part` | Partial data, written sequentially |
| `<file>.hf-job.json` | Pinned job: repo, file, revision, checksum, and transfer settings |
| `<file>.hf.log` | Timestamped progress, speed, ETA, and retry reasons |
| `<file>.hf.lock` | Inter-process lock; the OS releases it when the process exits |

## Background resume at logon (Windows)

Prepare a job without making network requests, then register it as a scheduled task:

```powershell
python .\hf_fetch.py 'org/repo' 'model.gguf' --dest 'D:\HF-Downloads' --prepare
$job = 'D:\HF-Downloads\org\repo\model.gguf.hf-job.json'

.\HfResumeTask.ps1 -Job $job -Action Register -Python 'C:\Path\To\python.exe'
.\HfResumeTask.ps1 -Job $job -Action Start
.\HfResumeTask.ps1 -Job $job -Action Status
.\HfResumeTask.ps1 -Job $job -Action Remove
```

- The scheduled task runs when the user logs on and can also be started manually. It uses the `pythonw.exe` next to the selected interpreter and the same log file.
- `-Python` must point to an interpreter that has the dependencies; the interpreter's directory must contain `pythonw.exe`.
- The task is registered for the current user in the interactive session, with no execution-time limit and up to three restarts (two-minute interval) after an abnormal exit.
- The task does not inherit proxy variables that only existed in your terminal. If your proxy address is fixed, pass `--proxy` when creating the job.
- Remove the task with `-Action Remove` when the download is complete.

## Options

| Option | Default | Meaning |
| --- | --- | --- |
| `repo` | required | Repository in `owner/name` form |
| `file` | required | File path inside the repository (subdirectories allowed) |
| `--dest` | `downloads` | Destination root directory |
| `--revision` | `main` | Branch, tag, or commit to pin |
| `--source` | HF + HF-Mirror | Hub-compatible HTTPS origin, repeatable |
| `--sha256` | none | Independent trusted publisher SHA-256 (64 hex digits) |
| `--proxy` | none | Per-job HTTP(S) proxy URL without credentials |
| `--limit-mib` | `1.0` | MiB/s cap; `0` for unlimited |
| `--segment-mib` | `32` | Maximum bytes per ranged request (1–256) |
| `--connect-timeout` | `15` | Connect timeout in seconds |
| `--read-timeout` | `35` | Read timeout in seconds |
| `--stall-seconds` | `120` | Window for the stall detector |
| `--stall-bps` | `1024` | Average bytes/s below this over the window triggers a reconnect |
| `--retry-delay` | `5` | Base backoff delay in seconds |
| `--attempts` | `0` | Consecutive failed attempts before stopping; `0` means unlimited |
| `--job` | none | Resume using a saved `.hf-job.json` |
| `--prepare` | off | Write the job file without making network requests |
| `--status` | off | Read local saved progress without using the network |
| `--verify` | off | Recompute the checksum of a completed file |

## How it works

1. **Pin.** A `HEAD` request to the Hub origin returns the commit (`X-Repo-Commit`), the exact size (`X-Linked-Size`), and a digest (`X-Linked-Etag`, or `ETag`): SHA-256 for LFS/Xet files and a Git blob SHA-1 for regular Git files. An optional `--sha256` is checked for conflicts and stored. These values go into the job file.
2. **Transfer.** Each request is a ranged `GET` against the pinned commit (`/resolve/<commit>/...`), at most `--segment-mib` bytes. The response must be `206` with the exact requested `Content-Range`, `Content-Encoding: identity`, and a matching `Content-Length`. A range-ignoring `200` or any other mismatch appends nothing.
3. **Durability.** Data is appended to the `.part` file; the script `fsync`s every 10 seconds or 16 MiB, and again when a segment ends.
4. **Resume.** On start, the next range begins at the `.part` file size. If the connection drops mid-body, the buffered file size is the resume point. Signed redirect URLs are re-resolved on every attempt.
5. **Verify.** Size and checksum must match before the `.part` is renamed to the final filename. On mismatch the `.part` is kept for inspection and the final name is not created.
6. **Retry and source switching.** Transient failures are retried with exponential backoff (capped) and `Retry-After` is honoured. Before switching to another origin, that origin's metadata is re-validated against the pinned commit, size, and digest.

## Notes and limitations

- **Public repositories only.** Private or gated repositories need `hf download` with the official Hugging Face login. This tool deliberately ignores tokens and `.netrc`.
- **Plain HTTP ranges, not the Xet chunk protocol.** Some Hugging Face routes redirect to a CDN edge that is much slower than the Xet path used by `hf`/`hf_xet`; throughput depends on the route. `--source` lets you choose the origin, but the final serving host is chosen by the Hub or mirror.
- `--proxy` accepts an HTTP(S) proxy without credentials; credentials in the URL are rejected. Proxy environment variables (and the Windows registry proxy) are honoured when `--proxy` is not set.
- Only HTTPS origins are accepted, plus loopback HTTP for testing.
- File paths are validated for Windows (reserved device names, trailing dots/spaces, and illegal characters are rejected).
- Only one process can handle a given job at a time (`.hf.lock`).
- Downloads are single-connection. For multiple shards, run multiple processes (they write separate files).
- The scheduled task triggers at user logon, not at boot; it is not a system service.

## Comparison

| Tool | Strengths | Trade-offs |
| --- | --- | --- |
| `hf download` / `huggingface_hub` | Auth, caches, Xet, whole-repo selection | Resume behaviour depends on the client version and transport path |
| `aria2` | Mature resume, `.aria2` control files, speed limits, checksums | You still supply pinned URLs and verify hashes yourself |
| `hfd` | Repo listing/filtering around aria2 or wget (Bash) | Needs Bash tooling on Windows |
| This tool | Minimal Python, pinned commit + checksum, byte-exact resume, Windows Task Scheduler helper | Public single-file downloads only; no Xet chunk protocol |

## Validation

- Interruptions from a dropped connection, a range-ignoring `200`, a wrong `206`, a stalled body, an expired signed URL, and a checksum mismatch were injected against a controlled local source: the script kept the valid partial data each time and never published an unverified file.
- A real public GGUF pair (24.7 GB + 11.5 GB) was downloaded across several network changes (proxy drop, phone hotspot, Wi-Fi switch). Each interruption resumed from the exact stored byte count and both files passed their pinned SHA-256 before being published.
- The scheduled-task registration, manual start, status, and removal paths were exercised on Windows.

The original Chinese workflow notes, including the detailed fault-injection and cross-source results, are in [docs/zh-CN.md](docs/zh-CN.md).

## License

MIT — see [LICENSE](LICENSE).
