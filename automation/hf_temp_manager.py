#!/usr/bin/env python3
"""
Hugging Face Sync, Alphabetical WAV-Paired Queue & 3-Tier Temp Storage Manager
=============================================================================

Features:
1. Strict Alphabetical Eligibility Queue:
   - Scans `source_repo` for all `.mid` / `.midi` files (excluding `rendered_wavs/`, `mp4/`, `temp/`, `logs/`).
   - Verifies a matching WAV (`rendered_wavs/<same_stem>.wav`, >= 4 KB) exists before queueing.
   - Skips any song whose final `mp4/<same_stem>.mp4` (>= 8 KB) already exists.
   - Returns items sorted strictly alphabetically, keeping the exact original stem/filename.
2. Resilient Hybrid HF File Downloader:
   - Uses pooled HTTP `/raw/` first for Git-blob files (avoids CloudFront /api/resolve-cache 429s).
   - Automatically detects Git-LFS pointers and seamlessly uses `/resolve/` + `hf_hub_download`.
3. 3-Tier `temp` Checkpoint Storage Resolution:
   - Searches existing `<user>/temp` or `<owner>/temp` dataset repo (private or public).
   - If none found, attempts creating private `<user>/temp`.
   - If private/repo creation fails, cleanly falls back to `temp/` inside `source_repo`.
4. Atomic Checkpoint/Chunk Upload, Verification, and Post-Success Cleanup.
"""
from __future__ import annotations

import hashlib
import json
import os
import posixpath
import shutil
import sys
import tempfile
import threading
import time
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import quote

import requests
from huggingface_hub import CommitOperationAdd, CommitOperationDelete, HfApi, hf_hub_download
from huggingface_hub.errors import HfHubHTTPError
from requests.adapters import HTTPAdapter

MIN_VALID_WAV_BYTES = 4096
MIN_VALID_MP4_BYTES = 8192


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def song_checkpoint_id(source_midi_path: str) -> str:
    return hashlib.sha1(source_midi_path.encode("utf-8")).hexdigest()[:16]


def is_midi_file(path: str) -> bool:
    low = path.lower()
    return low.endswith(".mid") or low.endswith(".midi")


def map_midi_to_wav_candidates(midi_path: str, wav_folder: str = "rendered_wavs") -> list[str]:
    """Return exact-stem candidate paths inside `rendered_wavs/`."""
    wf = wav_folder.strip().strip("/")
    no_ext = posixpath.splitext(midi_path.lstrip("/"))[0]
    base_no_ext = posixpath.basename(no_ext)
    cands = [f"{wf}/{no_ext}.wav"]
    flat = f"{wf}/{base_no_ext}.wav"
    if flat not in cands:
        cands.append(flat)
    return cands


def map_midi_to_mp4_path(midi_path: str, mp4_folder: str = "mp4") -> str:
    """Map MIDI path to `mp4/<exact same filename with .mp4 extension>`."""
    mf = mp4_folder.strip().strip("/")
    no_ext = posixpath.splitext(midi_path.lstrip("/"))[0]
    return f"{mf}/{no_ext}.mp4"


def sha256_file(path: str | Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            blk = f.read(1024 * 1024)
            if not blk:
                break
            h.update(blk)
    return h.hexdigest()


def ensure_free_disk_bytes(path: str | Path, min_bytes: int, *, label: str = "workdir") -> int:
    """Verify sufficient local disk headroom before long render or concat operations."""
    p = Path(path).resolve()
    while not p.exists() and p.parent != p:
        p = p.parent
    usage = shutil.disk_usage(str(p))
    if usage.free < min_bytes:
        free_gb = usage.free / (1024 ** 3)
        req_gb = min_bytes / (1024 ** 3)
        raise RuntimeError(f"Insufficient disk space for {label}: {free_gb:.2f} GB free < {req_gb:.2f} GB required")
    return int(usage.free)


def with_retries(
    fn: Callable[[], Any],
    *,
    attempts: int = 6,
    base_sleep: float = 3.0,
    max_sleep: float = 120.0,
    label: str = "op",
) -> Any:
    last_exc: Optional[Exception] = None
    for i in range(attempts):
        try:
            return fn()
        except Exception as exc:
            last_exc = exc
            if i + 1 >= attempts:
                break
            wait = min(max_sleep, base_sleep * (2 ** i))
            if "429" in str(exc) or "Too Many Requests" in str(exc):
                wait = max(wait, 15.0)
            print(
                f"[retry] {label} attempt {i + 1}/{attempts} failed ({exc}); sleeping {wait:.1f}s",
                file=sys.stderr,
                flush=True,
            )
            time.sleep(wait)
    assert last_exc is not None
    raise last_exc


@dataclass
class TempLocation:
    repo_id: str
    root_prefix: str  # "" or "fahh_checkpoints" inside dedicated temp repo; "temp/fahh_checkpoints" inside main repo
    is_dedicated_repo: bool
    is_private: Optional[bool]
    note: str

    def song_prefix(self, source_midi_path: str) -> str:
        sid = song_checkpoint_id(source_midi_path)
        return f"{self.root_prefix}/{sid}".strip("/")


@dataclass
class EligibleSongItem:
    source_midi_path: str
    source_wav_path: str
    target_mp4_path: str
    midi_size_bytes: int
    wav_size_bytes: int


class ResilientHfClient:
    """Handles HF Hub listing, rate-limit-resilient downloads, atomic uploads, and 3-tier temp lookup."""

    def __init__(self, token: Optional[str]):
        self.token = token.strip() if token else None
        self.api = HfApi(token=self.token)
        self._http = requests.Session()
        adapter = HTTPAdapter(pool_connections=12, pool_maxsize=12)
        self._http.mount("https://", adapter)
        self._http.mount("http://", adapter)
        self._http.headers.update({"User-Agent": "piano-video-studio/2.0"})
        if self.token:
            self._http.headers["Authorization"] = f"Bearer {self.token}"

    def close(self) -> None:
        try:
            self._http.close()
        except Exception:
            pass

    def __enter__(self) -> "ResilientHfClient":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def whoami_username(self) -> str:
        if not self.token:
            return ""
        who = with_retries(lambda: self.api.whoami(token=self.token), label="hf-whoami")
        return str(who.get("name") or "").strip()

    def list_dataset_files(self, repo_id: str, *, revision: str = "main", prefix: Optional[str] = None) -> dict[str, int]:
        """Return `{repo_path: size_bytes}` for files in a dataset repo."""
        entries = with_retries(
            lambda: list(
                self.api.list_repo_tree(
                    repo_id=repo_id,
                    repo_type="dataset",
                    path_in_repo=prefix,
                    recursive=True,
                    revision=revision,
                    token=self.token,
                )
            ),
            label=f"list-tree:{repo_id}:{prefix or '*'}",
        )
        out: dict[str, int] = {}
        for ent in entries:
            p = getattr(ent, "path", None)
            sz = getattr(ent, "size", None)
            if p and sz is not None:
                out[str(p)] = int(sz)
        return out

    def scan_eligible_alphabetical(
        self,
        source_repo: str,
        *,
        wav_folder: str = "rendered_wavs",
        mp4_folder: str = "mp4",
        min_wav_bytes: int = MIN_VALID_WAV_BYTES,
        min_mp4_bytes: int = MIN_VALID_MP4_BYTES,
    ) -> tuple[list[EligibleSongItem], dict[str, Any]]:
        """
        Return strictly alphabetically ordered MIDIs that:
          1) Have a matching valid `.wav` inside `rendered_wavs/`, AND
          2) Do NOT yet have a valid `.mp4` inside `mp4/`.
        """
        tree = self.list_dataset_files(source_repo)
        # Support Unicode NFC/NFD normalization lookup while keeping exact original paths for HF requests
        nfc_lookup: dict[str, tuple[str, int]] = {}
        for orig_p, sz in tree.items():
            nfc_lookup.setdefault(unicodedata.normalize("NFC", orig_p), (orig_p, sz))

        wf_pre = wav_folder.strip().strip("/") + "/"
        mf_pre = mp4_folder.strip().strip("/") + "/"
        ignore_prefixes = (wf_pre, mf_pre, "temp/", "logs/")

        midi_paths = sorted(
            (p for p in tree if is_midi_file(p) and not p.startswith(ignore_prefixes)),
            key=lambda s: (s.lower(), s),
        )

        eligible: list[EligibleSongItem] = []
        completed_count = 0
        missing_wav_count = 0

        for mpath in midi_paths:
            mp4_dst = map_midi_to_mp4_path(mpath, mp4_folder=mp4_folder)
            mp4_sz = tree.get(mp4_dst, 0)
            if mp4_sz < min_mp4_bytes:
                mp4_nfc = nfc_lookup.get(unicodedata.normalize("NFC", mp4_dst))
                if mp4_nfc:
                    mp4_sz = mp4_nfc[1]
            if mp4_sz >= min_mp4_bytes:
                completed_count += 1
                continue

            matched_wav: Optional[str] = None
            matched_wav_sz = 0
            for wcand in map_midi_to_wav_candidates(mpath, wav_folder=wav_folder):
                wsz = tree.get(wcand, 0)
                if wsz >= min_wav_bytes:
                    matched_wav = wcand
                    matched_wav_sz = wsz
                    break
                w_nfc = nfc_lookup.get(unicodedata.normalize("NFC", wcand))
                if w_nfc and w_nfc[1] >= min_wav_bytes:
                    matched_wav = w_nfc[0]
                    matched_wav_sz = w_nfc[1]
                    break
            if not matched_wav:
                missing_wav_count += 1
                continue

            eligible.append(
                EligibleSongItem(
                    source_midi_path=mpath,
                    source_wav_path=matched_wav,
                    target_mp4_path=mp4_dst,
                    midi_size_bytes=tree.get(mpath, 0),
                    wav_size_bytes=matched_wav_sz,
                )
            )

        stats = {
            "total_midis": len(midi_paths),
            "already_has_mp4": completed_count,
            "waiting_for_wav": missing_wav_count,
            "eligible_ready": len(eligible),
        }
        return eligible, stats

    def _is_repo_writable(self, repo_id: str) -> Optional[bool]:
        """Check if dataset repo exists and token can commit to it. Returns private flag or None if missing/unwritable."""
        try:
            info = self.api.repo_info(repo_id=repo_id, repo_type="dataset", token=self.token)
            # Check empty commit dry check? Lightweight metadata check:
            # Verify write capability cleanly with empty commit no-op (only touches zero files, HF returns quickly)
            self.api.create_commit(
                repo_id=repo_id,
                repo_type="dataset",
                operations=[],
                commit_message="Verify temp storage access",
                token=self.token,
            )
            return bool(getattr(info, "private", False))
        except HfHubHTTPError as exc:
            if exc.response is not None and exc.response.status_code == 404:
                return None
            return None
        except Exception:
            return None

    def resolve_temp_storage(
        self,
        *,
        source_repo: str,
        explicit_temp_repo: str = "",
        allow_create_repo: bool = True,
    ) -> TempLocation:
        """
        3-tier temporary checkpoint storage resolution:
          1) Search existing `<user>/temp` (or `explicit_temp_repo`, or `<source_owner>/temp`) — private or public.
          2) If missing & allowed, attempt creating private `<user>/temp`.
          3) If still unavailable/unwritable, fall back to `temp/` folder inside `source_repo`.
        """
        username = self.whoami_username()
        source_owner = source_repo.split("/")[0] if "/" in source_repo else username

        candidates: list[str] = []
        if explicit_temp_repo.strip():
            candidates.append(explicit_temp_repo.strip())
        if username:
            candidates.append(f"{username}/temp")
        if source_owner and f"{source_owner}/temp" not in candidates:
            candidates.append(f"{source_owner}/temp")

        # Tier 1: Look for an already existing writable `temp` repo (private or public)
        for cand in candidates:
            try:
                info = self.api.repo_info(repo_id=cand, repo_type="dataset", token=self.token)
                # Verify write permission
                try:
                    self.api.create_commit(
                        repo_id=cand,
                        repo_type="dataset",
                        operations=[],
                        commit_message="Verify temp checkpoint write access",
                        token=self.token,
                    )
                    priv = bool(getattr(info, "private", False))
                    return TempLocation(
                        repo_id=cand,
                        root_prefix="checkpoints",
                        is_dedicated_repo=True,
                        is_private=priv,
                        note=f"Found existing temp repo '{cand}' (private={priv})",
                    )
                except Exception as w_err:
                    print(f"[hf-temp] Repo '{cand}' exists but not writable ({w_err})", file=sys.stderr, flush=True)
            except HfHubHTTPError as exc:
                if exc.response is not None and exc.response.status_code == 404:
                    continue
            except Exception:
                continue

        # Tier 2: Try creating a private `<username>/temp` dataset repo
        create_target = explicit_temp_repo.strip() or (f"{username}/temp" if username else "")
        if allow_create_repo and create_target:
            try:
                self.api.create_repo(
                    repo_id=create_target,
                    repo_type="dataset",
                    private=True,
                    exist_ok=True,
                    token=self.token,
                )
                return TempLocation(
                    repo_id=create_target,
                    root_prefix="checkpoints",
                    is_dedicated_repo=True,
                    is_private=True,
                    note=f"Created private temp repo '{create_target}'",
                )
            except Exception as c_err:
                print(
                    f"[hf-temp] Could not create private temp repo '{create_target}' ({c_err}); falling back to '{source_repo}/temp/'.",
                    file=sys.stderr,
                    flush=True,
                )

        # Tier 3: Fall back cleanly to `temp/` subfolder inside main `source_repo`
        return TempLocation(
            repo_id=source_repo,
            root_prefix="temp/checkpoints",
            is_dedicated_repo=False,
            is_private=False,
            note=f"Using '{source_repo}/temp/checkpoints/' folder fallback",
        )

    @staticmethod
    def _is_lfs_or_html(path: Path) -> bool:
        try:
            with open(path, "rb") as f:
                head = f.read(64)
            low = head.lstrip().lower()
            return head.startswith(b"version https://git-lfs.github.com/spec/v1") or low.startswith((b"<!doctype", b"<html"))
        except Exception:
            return True

    def download_file(
        self,
        repo_id: str,
        repo_path: str,
        dest_path: str | Path,
        *,
        revision: str = "main",
        prefer_raw: bool = True,
        expected_min_bytes: int = 1,
        expected_sha256: Optional[str] = None,
    ) -> Path:
        """
        Resilient downloader avoiding CloudFront /resolve-cache 429s:
        Tries `/raw/` first for Git blobs, switches automatically on LFS pointer to `/resolve/` / `hf_hub_download`,
        and optionally verifies SHA-256 inside the retry loop.
        """
        out = Path(dest_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        q_rev = quote(revision, safe="")
        q_path = quote(repo_path.lstrip("/"), safe="/")
        raw_url = f"https://huggingface.co/datasets/{repo_id}/raw/{q_rev}/{q_path}"
        resolve_url = f"https://huggingface.co/datasets/{repo_id}/resolve/{q_rev}/{q_path}"
        tmp = out.with_suffix(out.suffix + f".part_{os.getpid()}_{threading.get_ident()}")

        def _fetch_http(url: str) -> None:
            with self._http.get(url, timeout=180, stream=True) as r:
                if r.status_code == 429:
                    raise RuntimeError(f"HTTP 429 Too Many Requests for {url}")
                r.raise_for_status()
                ctype = (r.headers.get("Content-Type") or "").lower()
                if "text/html" in ctype:
                    raise RuntimeError(f"Unexpected HTML error page ({ctype})")
                with open(tmp, "wb") as f:
                    for ch in r.iter_content(chunk_size=131072):
                        if ch:
                            f.write(ch)

        def _attempt_once() -> Path:
            try:
                got = False
                if prefer_raw:
                    try:
                        _fetch_http(raw_url)
                        if not self._is_lfs_or_html(tmp):
                            got = True
                        else:
                            tmp.unlink(missing_ok=True)
                    except Exception:
                        tmp.unlink(missing_ok=True)
                if not got:
                    try:
                        _fetch_http(resolve_url)
                        if self._is_lfs_or_html(tmp):
                            raise RuntimeError("LFS/HTML returned instead of payload")
                        got = True
                    except Exception:
                        tmp.unlink(missing_ok=True)
                        # Fallback to hf_hub_download into temp cache
                        with tempfile.TemporaryDirectory(prefix="hf_dl_") as td:
                            dl = Path(
                                hf_hub_download(
                                    repo_id=repo_id,
                                    repo_type="dataset",
                                    filename=repo_path.lstrip("/"),
                                    revision=revision,
                                    local_dir=td,
                                    token=self.token,
                                )
                            )
                            if self._is_lfs_or_html(dl):
                                raise RuntimeError("hf_hub_download returned invalid LFS/HTML")
                            dl.replace(tmp)
                if not tmp.exists() or tmp.stat().st_size < expected_min_bytes:
                    sz = tmp.stat().st_size if tmp.exists() else 0
                    raise RuntimeError(f"Downloaded file '{repo_path}' too small ({sz} < {expected_min_bytes})")
                if expected_sha256:
                    actual_sha = sha256_file(tmp)
                    if actual_sha.lower() != expected_sha256.lower():
                        raise RuntimeError(
                            f"SHA-256 mismatch for '{repo_path}': got {actual_sha[:12]} != expected {expected_sha256[:12]}"
                        )
                tmp.replace(out)
                return out
            except Exception:
                tmp.unlink(missing_ok=True)
                raise

        return with_retries(_attempt_once, attempts=6, base_sleep=4.0, label=f"dl:{posixpath.basename(repo_path)}")

    def read_json_with_status(self, repo_id: str, repo_path: str) -> tuple[Any, str]:
        """
        Read a JSON document from HF dataset distinguishing missing (404), corrupt JSON, and transient failures.
        Returns `(data, status)` where status is `'ok'`, `'missing'`, or `'corrupt'`.
        """
        try:
            with tempfile.TemporaryDirectory(prefix="hf_json_") as td:
                p = self.download_file(repo_id, repo_path, Path(td) / "doc.json", prefer_raw=True, expected_min_bytes=2)
                try:
                    return json.loads(p.read_text(encoding="utf-8")), "ok"
                except json.JSONDecodeError as je:
                    print(f"[hf-json] Corrupt JSON at '{repo_id}/{repo_path}': {je}", file=sys.stderr, flush=True)
                    return None, "corrupt"
        except Exception as exc:
            msg = str(exc)
            if "404" in msg or "Not Found" in msg or "EntryNotFound" in type(exc).__name__:
                return None, "missing"
            print(f"[hf-json] Could not read '{repo_id}/{repo_path}' ({exc})", file=sys.stderr, flush=True)
            return None, "error"

    def read_json_if_exists(self, repo_id: str, repo_path: str) -> Any:
        doc, _ = self.read_json_with_status(repo_id, repo_path)
        return doc

    def commit_files(
        self,
        repo_id: str,
        files: list[tuple[str | Path, str]],
        commit_message: str,
        *,
        verify_first_path: bool = True,
    ) -> str:
        """Atomic multi-file upload with exponential retries and optional remote verification."""
        if not files:
            return ""
        ops = [
            CommitOperationAdd(path_in_repo=dst.lstrip("/"), path_or_fileobj=str(local))
            for local, dst in files
        ]
        cinfo = with_retries(
            lambda: self.api.create_commit(
                repo_id=repo_id,
                repo_type="dataset",
                operations=ops,
                commit_message=commit_message,
                token=self.token,
            ),
            attempts=7,
            base_sleep=5.0,
            label=f"commit:{repo_id}:{len(files)}f",
        )
        if verify_first_path:
            check_path = files[-1][1].lstrip("/")
            ok = with_retries(
                lambda: self.api.file_exists(repo_id=repo_id, filename=check_path, repo_type="dataset", token=self.token),
                attempts=4,
                base_sleep=3.0,
                label=f"verify:{check_path}",
            )
            if not ok:
                raise RuntimeError(f"Remote verification failed: '{check_path}' missing in {repo_id}")
        return str(getattr(cinfo, "commit_url", "") or getattr(cinfo, "oid", "") or "committed")

    def delete_folder_prefix(self, repo_id: str, folder_prefix: str, commit_message: str) -> int:
        """Delete all files under `folder_prefix` cleanly once checkpoint is no longer needed."""
        pre = folder_prefix.strip("/")
        try:
            tree = self.list_dataset_files(repo_id, prefix=pre)
        except Exception:
            return 0
        paths = sorted(p for p in tree if p == pre or p.startswith(pre + "/"))
        if not paths:
            return 0
        ops = [CommitOperationDelete(path_in_repo=p) for p in paths]
        with_retries(
            lambda: self.api.create_commit(
                repo_id=repo_id,
                repo_type="dataset",
                operations=ops,
                commit_message=commit_message,
                token=self.token,
            ),
            attempts=5,
            base_sleep=4.0,
            label=f"cleanup:{pre}",
        )
        return len(paths)
