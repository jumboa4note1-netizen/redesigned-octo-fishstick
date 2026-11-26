#!/usr/bin/env python3
"""
Single-Worker Daily MIDI-to-MP4 Video Pipeline (Checkpointed + Precision AV Sync)
================================================================================

Designed for long-term multi-year reliability on GitHub Actions without triggering
compute-abuse bans:
  - Runs strictly ONE worker at a time (no 20x parallel matrix).
  - Processes ONLY MIDIs that already have a matching `.wav` in `rendered_wavs/`,
    strictly in alphabetical order, skipping songs that already have `mp4/<name>.mp4`.
  - Limits output to `max_videos_per_day` (default 2 videos/day), scheduled nightly
    at 1:00 AM IST (`30 19 * * *` UTC).
  - Splits rendering into frame-exact CFR (`-bf 0`) slices (default 15 s = 900 frames).
  - If a long piece approaches `--max-runtime-seconds` (default 18000 s = 5h 00m,
    safely before GitHub's ~5h 30m limit), checkpoints all rendered chunks + state
    to `<user>/temp` HF repo (private if possible, else `<source_repo>/temp/`),
    triggers a 1-hour cooldown, and resumes from the exact next frame with 0 us drift.
  - Synchronizes rendered WAV using `automation/av_sync.py` (acoustic attack
    backtrack + multi-note phrase cross-correlation + visual keystroke check +
    single-sample muxing at 48 kHz + clean idle outro extension + post-mux check).
  - Uploads final video to `mp4/<exact_same_filename>.mp4`, waits 2 hours before
    Video #2, and shuts down cleanly after Video #2 completes.
"""
from __future__ import annotations

import argparse
import json
import os
import posixpath
import shutil
import signal
import sys
import tempfile
import time
import traceback
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))

from hf_temp_manager import (  # noqa: E402
    ResilientHfClient,
    TempLocation,
    ensure_free_disk_bytes,
    sha256_file,
    song_checkpoint_id,
    utc_now,
)

DEFAULT_SOURCE_REPO = "RdxradiTor/pianocore-subset-a-unique"
IST_TZ = timezone(timedelta(hours=5, minutes=30))


def ist_today_str() -> str:
    return datetime.now(IST_TZ).strftime("%Y-%m-%d")


def set_github_outputs(pairs: dict[str, Any]) -> None:
    gh_out = os.environ.get("GITHUB_OUTPUT")
    if not gh_out:
        return
    with open(gh_out, "a", encoding="utf-8") as fh:
        for k, v in pairs.items():
            clean_v = str(v).replace("\r", " ").replace("\n", " ")
            fh.write(f"{k}={clean_v}\n")


def append_step_summary(lines: list[str]) -> None:
    sfile = os.environ.get("GITHUB_STEP_SUMMARY")
    if not sfile:
        return
    with open(sfile, "a", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")


class _TeeLogger:
    def __init__(self, log_path: Path):
        self.log_path = log_path
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        self._fh = open(self.log_path, "a", encoding="utf-8")

    def log(self, msg: str, err: bool = False) -> None:
        line = f"[{utc_now()}] {msg}"
        stream = sys.stderr if err else sys.stdout
        print(line, file=stream, flush=True)
        try:
            self._fh.write(line + "\n")
            self._fh.flush()
        except Exception:
            pass

    def close(self) -> None:
        try:
            self._fh.flush()
            self._fh.close()
        except Exception:
            pass


def build_frame_chunks(total_frames: int, chunk_frames: int) -> list[dict[str, int]]:
    """Deterministically partition `[0, total_frames)` into contiguous `[start_frame, end_frame)` chunks."""
    cf = max(1, int(chunk_frames))
    chunks: list[dict[str, int]] = []
    idx = 0
    for start in range(0, total_frames, cf):
        end = min(total_frames, start + cf)
        chunks.append({"index": idx, "start_frame": start, "end_frame": end})
        idx += 1
    return chunks


# ---------------------------------------------------------------------- Mode: prepare
def cmd_prepare(args: argparse.Namespace) -> int:
    token = os.environ.get("HF_TOKEN")
    if not token:
        raise SystemExit("HF_TOKEN environment variable is required.")

    client = ResilientHfClient(token)
    try:
        ist_date = ist_today_str()
        daily_state, state_status = client.read_json_with_status(args.source_repo, "logs/video_daily_state.json")
        if not isinstance(daily_state, dict):
            if state_status == "corrupt":
                print("[prepare] Warning: corrupted logs/video_daily_state.json ignored cleanly.", file=sys.stderr, flush=True)
            daily_state = {}

        cycle_id = args.cycle_id.strip() or f"cycle_{datetime.now(IST_TZ).strftime('%Y%m%d_%H%M%S')}"
        videos_done_today = max(0, int(args.videos_done_today))
        active_resume_song = args.continuation_song.strip()

        # Check persistent daily quota if starting a fresh cycle (cron / unlinked dispatch)
        if not args.cycle_id.strip() and not args.force_run_today:
            if daily_state.get("ist_date") == ist_date:
                remote_done = int(daily_state.get("videos_completed_today", 0) or 0)
                videos_done_today = max(videos_done_today, remote_done)
            if not active_resume_song and daily_state.get("in_progress_song"):
                active_resume_song = str(daily_state["in_progress_song"])

        if not args.force_run_today and videos_done_today >= args.max_videos_per_day:
            print(
                f"[prepare] Daily quota already reached ({videos_done_today}/{args.max_videos_per_day} for IST {ist_date}). Shutting down.",
                flush=True,
            )
            set_github_outputs(
                {
                    "should_run": "false",
                    "action": "DAILY_COMPLETE",
                    "cycle_id": cycle_id,
                    "videos_done_today": videos_done_today,
                    "reason": "daily_quota_complete",
                }
            )
            return 0

        eligible, stats = client.scan_eligible_alphabetical(
            args.source_repo,
            wav_folder=args.wav_folder,
            mp4_folder=args.mp4_folder,
        )
        print(
            f"[prepare] HF scan '{args.source_repo}': total_midis={stats['total_midis']} | "
            f"done_mp4={stats['already_has_mp4']} | waiting_for_wav={stats['waiting_for_wav']} | "
            f"eligible_ready={stats['eligible_ready']}",
            flush=True,
        )

        if not eligible:
            print("[prepare] No alphabetical MIDI found with matching WAV and missing MP4.", flush=True)
            set_github_outputs(
                {
                    "should_run": "false",
                    "action": "NO_WORK",
                    "cycle_id": cycle_id,
                    "videos_done_today": videos_done_today,
                    "reason": "no_eligible_midi_with_wav",
                }
            )
            return 0

        chosen = eligible[0]
        if active_resume_song:
            for it in eligible:
                if it.source_midi_path == active_resume_song:
                    chosen = it
                    break

        temp_loc = client.resolve_temp_storage(
            source_repo=args.source_repo,
            explicit_temp_repo=args.temp_repo,
            allow_create_repo=not args.no_create_temp_repo,
        )
        print(
            f"[prepare] Selected (#{videos_done_today + 1}/{args.max_videos_per_day}): "
            f"MIDI='{chosen.source_midi_path}' + WAV='{chosen.source_wav_path}' -> '{chosen.target_mp4_path}'",
            flush=True,
        )
        print(f"[prepare] Temp storage: {temp_loc.note}", flush=True)

        plan = {
            "generated_at_utc": utc_now(),
            "ist_date": ist_date,
            "cycle_id": cycle_id,
            "videos_done_today": videos_done_today,
            "max_videos_per_day": args.max_videos_per_day,
            "source_repo": args.source_repo,
            "wav_folder": args.wav_folder,
            "mp4_folder": args.mp4_folder,
            "chosen": asdict(chosen),
            "temp_location": asdict(temp_loc),
            "scan_stats": stats,
        }
        plan_path = Path(args.plan)
        plan_path.parent.mkdir(parents=True, exist_ok=True)
        plan_path.write_text(json.dumps(plan, indent=2), encoding="utf-8")

        set_github_outputs(
            {
                "should_run": "true",
                "action": "READY",
                "cycle_id": cycle_id,
                "videos_done_today": videos_done_today,
                "chosen_midi": chosen.source_midi_path,
                "chosen_wav": chosen.source_wav_path,
                "target_mp4": chosen.target_mp4_path,
                "temp_repo": temp_loc.repo_id,
                "temp_prefix": temp_loc.root_prefix,
            }
        )
        return 0
    finally:
        client.close()


# ---------------------------------------------------------------------- Mode: render
def cmd_render(args: argparse.Namespace) -> int:
    import av_sync as _av_sync
    import fahh_midi as _fahh_midi

    mux_verified_av = globals().get("mux_verified_av", _av_sync.mux_verified_av)
    FahhMidi = globals().get("FahhMidi", _fahh_midi.FahhMidi)
    concat_mp4_chunks = globals().get("concat_mp4_chunks", _fahh_midi.concat_mp4_chunks)
    verify_mp4 = globals().get("verify_mp4", _fahh_midi.verify_mp4)

    token = os.environ.get("HF_TOKEN")
    if not token:
        raise SystemExit("HF_TOKEN environment variable is required.")

    plan = json.loads(Path(args.plan).read_text(encoding="utf-8"))
    chosen = plan["chosen"]
    tloc_d = plan["temp_location"]
    temp_loc = TempLocation(
        repo_id=tloc_d["repo_id"],
        root_prefix=tloc_d["root_prefix"],
        is_dedicated_repo=bool(tloc_d["is_dedicated_repo"]),
        is_private=tloc_d.get("is_private"),
        note=tloc_d.get("note", ""),
    )

    source_repo: str = plan["source_repo"]
    midi_repo_path: str = chosen["source_midi_path"]
    wav_repo_path: str = chosen["source_wav_path"]
    target_mp4_path: str = chosen["target_mp4_path"]
    cycle_id: str = plan["cycle_id"]
    ist_date: str = plan["ist_date"]
    videos_done_today = int(plan["videos_done_today"])
    max_videos_per_day = int(plan["max_videos_per_day"])

    client = ResilientHfClient(token)
    song_prefix = temp_loc.song_prefix(midi_repo_path)
    remote_ckpt_path = f"{song_prefix}/checkpoint.json"
    remote_log_path = f"{song_prefix}/worker_render.log"

    work_dir = Path(tempfile.mkdtemp(prefix=f"fahh_daily_{song_checkpoint_id(midi_repo_path)}_"))
    log_file = work_dir / "worker_render.log"
    log = _TeeLogger(log_file)
    artifact_log_copy = Path(args.report_dir) / "worker_render.log"
    artifact_audit_copy = Path(args.report_dir) / "render_audit.json"
    Path(args.report_dir).mkdir(parents=True, exist_ok=True)

    stop_requested = False

    def _sig_handler(signum: int, _frame: Any) -> None:
        nonlocal stop_requested
        stop_requested = True
        log.log(f"Signal {signum} caught — wrapping up current chunk & checkpointing cleanly!", err=True)

    signal.signal(signal.SIGTERM, _sig_handler)
    signal.signal(signal.SIGINT, _sig_handler)

    t_start = time.monotonic()
    # Hard checkpoint stop deadline (default 18000s = 5h00m; safety margin keeps ~30m before GitHub's ~5h30m limit)
    deadline_mono = t_start + max(120, int(args.max_runtime_seconds))
    chunk_safety_sec = max(60.0, float(args.runtime_safety_margin))

    fm: Optional[FahhMidi] = None
    action = "FAILED"
    next_cooldown_s = 0
    videos_done_after = videos_done_today
    next_resume_song = midi_repo_path
    completed_map_ref: dict[int, dict[str, Any]] = {}
    staged_uploads_ref: list[tuple[str | Path, str]] = []
    num_chunks_ref = 0
    _save_checkpoint_fn: Optional[Callable[[str], None]] = None
    browser_channel = args.channel.strip() or None if hasattr(args, "channel") else None
    stall_timeout_s = float(getattr(args, "stall_timeout_sec", 180.0))
    min_disk_bytes = int(max(0.2, float(getattr(args, "min_free_disk_gb", 2.5))) * (1024 ** 3))

    try:
        free_b = ensure_free_disk_bytes(work_dir, min_disk_bytes, label="render workdir")
        log.log("=" * 72)
        log.log(f"PIANO VIDEO PIPELINE START | Cycle={cycle_id} | Video #{videos_done_today + 1}/{max_videos_per_day}")
        log.log(f"MIDI: {midi_repo_path}")
        log.log(f"WAV : {wav_repo_path}")
        log.log(f"OUT : {target_mp4_path}")
        log.log(f"TMP : {temp_loc.repo_id}/{song_prefix} ({temp_loc.note})")
        log.log(f"DISK: {free_b / (1024 ** 3):.2f} GB free | StallWatchdog={stall_timeout_s:.0f}s")
        log.log("=" * 72)

        # 1. Download source MIDI locally
        local_midi = work_dir / Path(midi_repo_path).name
        log.log("Downloading MIDI file from HF...")
        client.download_file(source_repo, midi_repo_path, local_midi, prefer_raw=True, expected_min_bytes=32)

        # 2. Boot deterministic headless Chromium + compute exact total frames & manifest
        fm = FahhMidi(timeout_s=180, channel=browser_channel, viewport=(args.width, args.height), stall_timeout_s=stall_timeout_s)
        fm.start()
        if args.settings and Path(args.settings).exists():
            fm.load_settings(args.settings)
        if args.preset:
            fm.apply_preset(args.preset)
        fm.update({"video.width": args.width, "video.height": args.height, "video.fps": args.fps})
        song_info = fm.load_midi(local_midi)
        manifest = fm.api("getSyncManifest")

        total_frames = int(manifest["video"]["totalFrames"])
        fps = int(manifest["video"]["fps"])
        width = int(manifest["video"]["width"])
        height = int(manifest["video"]["height"])
        chunk_frames = max(fps, int(args.chunk_seconds) * fps)
        all_chunks = build_frame_chunks(total_frames, chunk_frames)
        num_chunks = len(all_chunks)
        num_chunks_ref = num_chunks

        log.log(
            f"MIDI loaded: {song_info.get('displayTitle')} | Notes={song_info.get('noteCount')} | "
            f"Dur={song_info.get('durationSeconds'):.2f}s | Video={width}x{height}@{fps}fps | "
            f"TotalFrames={total_frames} | Chunks={num_chunks} ({chunk_frames} frames/chunk)"
        )

        # 3. Restore remote checkpoint from temp storage if compatible
        ckpt, ckpt_status = client.read_json_with_status(temp_loc.repo_id, remote_ckpt_path)
        completed_map = completed_map_ref
        if ckpt_status == "corrupt":
            log.log("Remote checkpoint.json was corrupted; starting clean chunk schedule.", err=True)
        elif (
            isinstance(ckpt, dict)
            and ckpt.get("source_midi_path") == midi_repo_path
            and int(ckpt.get("total_frames", -1)) == total_frames
            and int(ckpt.get("width", -1)) == width
            and int(ckpt.get("height", -1)) == height
            and int(ckpt.get("fps", -1)) == fps
            and int(ckpt.get("chunk_frames", -1)) == chunk_frames
        ):
            for rec in ckpt.get("completed_chunks", []):
                cidx = int(rec["index"])
                completed_map[cidx] = rec
            log.log(
                f"CHECKPOINT RESUME: Restored {len(completed_map)}/{num_chunks} completed chunks "
                f"({len(completed_map) * 100.0 / max(1, num_chunks):.1f}%) from {temp_loc.repo_id}/{song_prefix}."
            )
        elif ckpt is not None:
            log.log("Existing checkpoint metadata differed (width/fps/frames); starting clean chunk schedule.", err=True)

        chunks_dir = work_dir / "chunks"
        chunks_dir.mkdir(parents=True, exist_ok=True)
        staged_uploads = staged_uploads_ref
        chunk_times: list[float] = []
        avg_chunk_time = 0.0

        def _save_checkpoint_to_hf(reason: str) -> None:
            ckpt_doc = {
                "updated_at_utc": utc_now(),
                "cycle_id": cycle_id,
                "reason": reason,
                "source_repo": source_repo,
                "source_midi_path": midi_repo_path,
                "source_wav_path": wav_repo_path,
                "target_mp4_path": target_mp4_path,
                "width": width,
                "height": height,
                "fps": fps,
                "crf": args.crf,
                "preset": args.preset_x264,
                "total_frames": total_frames,
                "chunk_frames": chunk_frames,
                "num_chunks": num_chunks,
                "manifest": manifest,
                "completed_chunks": [completed_map[k] for k in sorted(completed_map)],
            }
            local_ckpt = work_dir / "checkpoint.json"
            local_ckpt.write_text(json.dumps(ckpt_doc, indent=2), encoding="utf-8")
            uploads = list(staged_uploads)
            uploads.append((log_file, remote_log_path))
            uploads.append((local_ckpt, remote_ckpt_path))
            log.log(
                f"Committing checkpoint ({len(completed_map)}/{num_chunks} chunks, {len(staged_uploads)} new file(s), reason={reason}) "
                f"-> {temp_loc.repo_id}/{song_prefix}"
            )
            client.commit_files(
                temp_loc.repo_id,
                uploads,
                f"Checkpoint {len(completed_map)}/{num_chunks} chunks for {Path(midi_repo_path).name} ({reason})",
                verify_first_path=True,
            )
            staged_uploads.clear()

        _save_checkpoint_fn = _save_checkpoint_to_hf

        def _update_daily_status(status: str, progress_pct: float, extra: Optional[dict[str, Any]] = None) -> None:
            doc = client.read_json_if_exists(source_repo, "logs/video_daily_state.json") or {}
            if not isinstance(doc, dict):
                doc = {}
            if doc.get("cycle_id") != cycle_id and doc.get("ist_date") != ist_date:
                doc["ist_date"] = ist_date
                doc["videos_completed_today"] = 0
                doc["completed_videos"] = []
            doc["cycle_id"] = cycle_id
            doc["ist_date"] = doc.get("ist_date") or ist_date
            doc["status"] = status
            doc["in_progress_song"] = midi_repo_path if status == "CHECKPOINT_PAUSED" else ""
            doc["progress_pct"] = round(progress_pct, 2)
            doc["updated_at_utc"] = utc_now()
            if extra:
                doc.update(extra)
            st_file = work_dir / "video_daily_state.json"
            st_file.write_text(json.dumps(doc, indent=2), encoding="utf-8")
            client.commit_files(
                source_repo,
                [(st_file, "logs/video_daily_state.json")],
                f"Update video pipeline state: {status} ({Path(midi_repo_path).name})",
                verify_first_path=False,
            )

        # 4. Render remaining chunks until done or 5-hour deadline reached
        paused_for_deadline = False
        for ch in all_chunks:
            cidx = ch["index"]
            if cidx in completed_map:
                continue

            now = time.monotonic()
            rem_s = deadline_mono - now
            needed_budget = chunk_safety_sec + (avg_chunk_time * 1.10 if avg_chunk_time > 0 else 0.0)
            if stop_requested or rem_s <= needed_budget:
                paused_for_deadline = True
                log.log(
                    f"Reached 5-hour safety checkpoint boundary ({now - t_start:.0f}s elapsed, "
                    f"{rem_s:.0f}s remaining, completed {len(completed_map)}/{num_chunks} chunks). Saving cleanly!"
                )
                break

            sf = ch["start_frame"]
            ef = ch["end_frame"]
            exp_n = ef - sf
            cname = f"chunk_{cidx:05d}_{sf:07d}_{ef:07d}.mp4"
            local_chunk = chunks_dir / cname
            remote_chunk = f"{song_prefix}/chunks/{cname}"

            t_c0 = time.monotonic()
            log.log(f"[chunk {cidx + 1}/{num_chunks}] Rendering frames [{sf}..{ef}) ({exp_n} frames)...")

            # Auto-retry up to 2 times inside chunk if Chromium has a transient hiccup
            chunk_ok = False
            for c_try in range(1, 3):
                try:
                    res = fm.render_mp4_lossless(
                        local_chunk,
                        fps=fps,
                        width=width,
                        height=height,
                        crf=args.crf,
                        preset=args.preset_x264,
                        start_frame=sf,
                        end_frame=ef,
                        write_manifest=False,
                        log_interval_s=args.log_interval,
                        log_label=f"chunk {cidx + 1}/{num_chunks} [{sf}..{ef})",
                    )
                    probe = verify_mp4(local_chunk, width, height, min_frames=exp_n, exact_frames=exp_n)
                    chunk_ok = True
                    break
                except Exception as ce:
                    log.log(f"[chunk {cidx + 1}] Attempt {c_try}/2 failed: {ce}; resetting browser cleanly...", err=True)
                    try:
                        fm.close()
                    except Exception:
                        pass
                    fm = FahhMidi(timeout_s=180, channel=browser_channel, viewport=(width, height), stall_timeout_s=stall_timeout_s)
                    fm.start()
                    if args.settings and Path(args.settings).exists():
                        fm.load_settings(args.settings)
                    if args.preset:
                        fm.apply_preset(args.preset)
                    fm.update({"video.width": width, "video.height": height, "video.fps": fps})
                    fm.load_midi(local_midi)

            if not chunk_ok:
                raise RuntimeError(f"Chunk {cidx} [{sf}..{ef}) failed after retries")

            cdt = time.monotonic() - t_c0
            chunk_times.append(cdt)
            avg_chunk_time = sum(chunk_times) / len(chunk_times)
            csha = sha256_file(local_chunk)

            rec = {
                "index": cidx,
                "start_frame": sf,
                "end_frame": ef,
                "frame_count": exp_n,
                "duration_s": round(probe["duration"], 6),
                "size_bytes": probe["size_bytes"],
                "sha256": csha,
                "remote_path": remote_chunk,
                "render_seconds": round(cdt, 2),
                "completed_at_utc": utc_now(),
            }
            completed_map[cidx] = rec
            staged_uploads.append((local_chunk, remote_chunk))
            log.log(
                f"[chunk {cidx + 1}/{num_chunks}] VERIFIED {exp_n}f ({probe['size_bytes']/(1024*1024):.2f} MB) "
                f"in {cdt:.1f}s ({exp_n / max(0.1, cdt):.2f} fps)"
            )

            # Periodically flush staged chunks to HF temp so work is durable
            if len(staged_uploads) >= max(1, int(args.checkpoint_commit_interval)):
                _save_checkpoint_to_hf(reason="periodic_batch")

        # Close Chromium before assembly/muxing or exit to reclaim RAM
        try:
            fm.close()
        except Exception:
            pass
        fm = None

        # 5. Did we pause at 5h, OR complete all chunks?
        if paused_for_deadline or len(completed_map) < num_chunks:
            if staged_uploads or len(completed_map) > 0:
                _save_checkpoint_to_hf(reason="five_hour_checkpoint" if not stop_requested else "signal_checkpoint")
            pct = 100.0 * len(completed_map) / max(1, num_chunks)
            _update_daily_status(
                "CHECKPOINT_PAUSED",
                pct,
                extra={"completed_chunks": len(completed_map), "total_chunks": num_chunks, "temp_repo": temp_loc.repo_id},
            )
            action = "CONTINUE_SAME_VIDEO"
            next_cooldown_s = int(args.cooldown_checkpoint_sec)
            videos_done_after = videos_done_today
            next_resume_song = midi_repo_path
            append_step_summary([
                f"### Checkpointed at 5h Limit ({pct:.1f}%)",
                f"- **Song:** `{midi_repo_path}`",
                f"- **Progress:** {len(completed_map)} / {num_chunks} chunks saved cleanly to `{temp_loc.repo_id}/{song_prefix}`",
                f"- **Next step:** Sleep {next_cooldown_s}s (1 hour), then resume from exact frame boundary with 0 drift.",
            ])
            log.log(f"Paused cleanly at {pct:.1f}%. Scheduling continuation after {next_cooldown_s}s (1h).")
            return 0

        # 6. ALL CHUNKS COMPLETE -> Download any prior-run chunks, verify SHA256 + frames, and concatenate cleanly
        log.log(f"All {num_chunks}/{num_chunks} chunks completed! Verifying & assembling {total_frames} frames...")
        ordered_chunk_paths: list[Path] = []
        for ch in all_chunks:
            cidx = ch["index"]
            rec = completed_map[cidx]
            sf_c = ch["start_frame"]
            ef_c = ch["end_frame"]
            exp_n = ef_c - sf_c
            cname = f"chunk_{cidx:05d}_{sf_c:07d}_{ef_c:07d}.mp4"
            lp = chunks_dir / cname
            need_dl = not lp.exists() or lp.stat().st_size != int(rec["size_bytes"]) or sha256_file(lp) != rec["sha256"]
            if need_dl:
                log.log(f"Downloading prior chunk {cidx + 1}/{num_chunks} from {temp_loc.repo_id}/{rec['remote_path']}...")
                try:
                    client.download_file(
                        temp_loc.repo_id,
                        rec["remote_path"],
                        lp,
                        prefer_raw=False,
                        expected_min_bytes=512,
                        expected_sha256=rec.get("sha256"),
                    )
                    verify_mp4(lp, width, height, min_frames=exp_n, exact_frames=exp_n)
                except Exception as dl_err:
                    log.log(f"Self-healing chunk {cidx + 1}/{num_chunks} ({dl_err}); re-rendering locally...", err=True)
                    lp.unlink(missing_ok=True)
                    with FahhMidi(timeout_s=180, channel=browser_channel, viewport=(width, height), stall_timeout_s=stall_timeout_s) as heal_fm:
                        if args.settings and Path(args.settings).exists():
                            heal_fm.load_settings(args.settings)
                        if args.preset:
                            heal_fm.apply_preset(args.preset)
                        heal_fm.update({"video.width": width, "video.height": height, "video.fps": fps})
                        heal_fm.load_midi(local_midi)
                        heal_fm.render_mp4_lossless(
                            lp,
                            fps=fps,
                            width=width,
                            height=height,
                            crf=args.crf,
                            preset=args.preset_x264,
                            start_frame=sf_c,
                            end_frame=ef_c,
                            write_manifest=False,
                            log_interval_s=args.log_interval,
                            log_label=f"self-heal chunk {cidx + 1}",
                        )
                    verify_mp4(lp, width, height, min_frames=exp_n, exact_frames=exp_n)
            ordered_chunk_paths.append(lp)

        assembled_silent = work_dir / "assembled_silent.mp4"
        concat_probe = concat_mp4_chunks(
            ordered_chunk_paths,
            assembled_silent,
            expected_width=width,
            expected_height=height,
            expected_fps=fps,
            expected_total_frames=total_frames,
        )
        log.log(
            f"Assembled silent video VERIFIED: {concat_probe['nb_frames']}/{total_frames} frames | "
            f"dur={concat_probe['duration']:.6f}s | drift={concat_probe.get('drift_ms', 0.0):.3f}ms"
        )

        # Free chunk files before audio download + muxing to maximize disk headroom
        shutil.rmtree(chunks_dir, ignore_errors=True)

        # 7. Download exact matching rendered WAV & run multi-technology onset + keystroke sync
        local_wav = work_dir / Path(wav_repo_path).name
        log.log(f"Downloading rendered WAV audio '{wav_repo_path}'...")
        client.download_file(source_repo, wav_repo_path, local_wav, prefer_raw=False, expected_min_bytes=4096)

        final_mp4 = work_dir / Path(target_mp4_path).name
        sync_report = mux_verified_av(
            video_path=assembled_silent,
            audio_path=local_wav,
            midi_path=local_midi,
            output_path=final_mp4,
            manifest=manifest,
            expected_preroll_hint_s=float(args.preroll_hint),
            outro_padding_sec=float(args.outro_padding),
            audio_codec=str(args.audio_codec),
            audio_bitrate=args.audio_bitrate,
            crf_tail=args.crf,
            preset_tail=args.preset_x264,
            log_fn=lambda m: log.log(m),
        )
        final_probe = verify_mp4(final_mp4, width, height, min_frames=total_frames, require_audio=True)
        assembled_silent.unlink(missing_ok=True)
        local_wav.unlink(missing_ok=True)

        # 8. Upload final synced MP4 -> `mp4/<exact_same_filename>.mp4` + audit logs
        videos_done_after = videos_done_today + 1
        render_meta = {
            "completed_at_utc": utc_now(),
            "cycle_id": cycle_id,
            "ist_date": ist_date,
            "source_midi_path": midi_repo_path,
            "source_wav_path": wav_repo_path,
            "target_mp4_path": target_mp4_path,
            "video_probe": final_probe,
            "sync_audit": asdict(sync_report),
            "chunks_count": num_chunks,
            "elapsed_final_run_s": round(time.monotonic() - t_start, 2),
        }
        meta_json = work_dir / "render_audit.json"
        meta_json.write_text(json.dumps(render_meta, indent=2), encoding="utf-8")
        artifact_audit_copy.write_text(json.dumps(render_meta, indent=2), encoding="utf-8")

        daily_doc = client.read_json_if_exists(source_repo, "logs/video_daily_state.json") or {}
        if not isinstance(daily_doc, dict) or (daily_doc.get("cycle_id") != cycle_id and daily_doc.get("ist_date") != ist_date):
            daily_doc = {"ist_date": ist_date, "cycle_id": cycle_id, "completed_videos": [], "videos_completed_today": 0}
        completed_list = list(daily_doc.get("completed_videos", []))
        completed_list.append({"midi": midi_repo_path, "mp4": target_mp4_path, "completed_at_utc": utc_now()})
        daily_doc.update({
            "ist_date": daily_doc.get("ist_date") or ist_date,
            "cycle_id": cycle_id,
            "videos_completed_today": videos_done_after,
            "completed_videos": completed_list[-50:],
            "in_progress_song": "",
            "status": "VIDEO_UPLOADED",
            "updated_at_utc": utc_now(),
        })
        daily_file = work_dir / "video_daily_state.json"
        daily_file.write_text(json.dumps(daily_doc, indent=2), encoding="utf-8")

        song_id = song_checkpoint_id(midi_repo_path)
        audit_remote = f"logs/mp4_audits/{song_id}.json"
        final_log_remote = f"logs/mp4_logs/{song_id}.log"
        log.log(f"Uploading final synchronized MP4 ({final_probe['size_bytes'] / (1024*1024):.2f} MB) -> {source_repo}/{target_mp4_path}")
        commit_url = client.commit_files(
            source_repo,
            [
                (meta_json, audit_remote),
                (daily_file, "logs/video_daily_state.json"),
                (final_mp4, target_mp4_path),
                (log_file, final_log_remote),
            ],
            f"Upload synced MP4 ({videos_done_after}/{max_videos_per_day}): {Path(target_mp4_path).name}",
            verify_first_path=True,
        )
        log.log(f"FINAL UPLOAD VERIFIED! -> {commit_url}")

        # 9. Clean up temporary chunks from HF temp storage
        deleted_n = client.delete_folder_prefix(
            temp_loc.repo_id,
            song_prefix,
            f"Cleanup temp checkpoints after verified upload of {Path(target_mp4_path).name}",
        )
        log.log(f"Cleaned up {deleted_n} temporary checkpoint file(s) from {temp_loc.repo_id}/{song_prefix}.")

        # 10. Determine whether to wait 2h for Video #2 OR finish for the day
        more_eligible, _ = client.scan_eligible_alphabetical(
            source_repo,
            wav_folder=args.wav_folder,
            mp4_folder=args.mp4_folder,
        )
        if videos_done_after < max_videos_per_day and len(more_eligible) > 0:
            action = "WAIT_NEXT_VIDEO"
            next_cooldown_s = int(args.cooldown_between_videos_sec)
            next_resume_song = ""
            log.log(
                f"Video {videos_done_after}/{max_videos_per_day} complete! "
                f"Stopping worker session cleanly and scheduling 2-hour cooldown ({next_cooldown_s}s) before next video."
            )
        else:
            action = "DAILY_COMPLETE"
            next_cooldown_s = 0
            next_resume_song = ""
            log.log(
                f"DAILY TARGET COMPLETE ({videos_done_after}/{max_videos_per_day})! Shutting down cleanly until next 1:00 AM IST cycle."
            )

        append_step_summary([
            f"## Rendered & Synced Video #{videos_done_after}/{max_videos_per_day}",
            f"- **MIDI:** `{midi_repo_path}`",
            f"- **WAV :** `{wav_repo_path}`",
            f"- **MP4 :** `{source_repo}/{target_mp4_path}` ({final_probe['size_bytes'] / (1024*1024):.2f} MB, {final_probe['duration']:.2f}s)",
            f"- **Audio:** `{sync_report.audio_codec}` @ `{sync_report.audio_sample_rate}Hz/{sync_report.audio_bits_per_sample}-bit` (lossless zero-video-reencode `{sync_report.applied_audio_delay_s:+.4f}s` / `{sync_report.applied_delay_samples:+d}` samples)",
            f"- **Sync:** xcorr r=`{sync_report.xcorr_confidence}` | pre=`{sync_report.post_mux_pre_strike_db}dB`, post=`{sync_report.post_mux_post_strike_db}dB` | verdict=`{sync_report.audit_verdict}`",
            f"- **Next Action:** `{action}` (cooldown `{next_cooldown_s}s`)",
        ])
        return 0

    except Exception as exc:
        err_tb = traceback.format_exc()
        log.log(f"FATAL PIPELINE ERROR: {type(exc).__name__}: {exc}\n{err_tb}", err=True)
        saved_ckpt = False
        if _save_checkpoint_fn is not None and (staged_uploads_ref or completed_map_ref):
            try:
                _save_checkpoint_fn("crash_recovery")
                saved_ckpt = True
            except Exception as ck_err:
                log.log(f"Emergency checkpoint flush failed: {ck_err}", err=True)
        try:
            song_id = song_checkpoint_id(midi_repo_path)
            err_doc = {
                "failed_at_utc": utc_now(),
                "cycle_id": cycle_id,
                "ist_date": ist_date,
                "source_midi_path": midi_repo_path,
                "source_wav_path": wav_repo_path,
                "target_mp4_path": target_mp4_path,
                "error_type": type(exc).__name__,
                "error": str(exc),
                "traceback": err_tb,
                "checkpoint_saved": saved_ckpt,
                "completed_chunks": len(completed_map_ref),
                "total_chunks": num_chunks_ref,
            }
            err_file = work_dir / "error_report.json"
            err_file.write_text(json.dumps(err_doc, indent=2), encoding="utf-8")
            (Path(args.report_dir) / "error_report.json").write_text(json.dumps(err_doc, indent=2), encoding="utf-8")

            daily_err: dict[str, Any] = {
                "ist_date": ist_date,
                "cycle_id": cycle_id,
                "status": "FAILED_CHECKPOINTED" if saved_ckpt else "FAILED",
                "in_progress_song": midi_repo_path if saved_ckpt else "",
                "last_error": f"{type(exc).__name__}: {exc}"[:400],
                "updated_at_utc": utc_now(),
            }
            prev_daily = client.read_json_if_exists(source_repo, "logs/video_daily_state.json")
            if isinstance(prev_daily, dict) and (prev_daily.get("cycle_id") == cycle_id or prev_daily.get("ist_date") == ist_date):
                prev_daily.update(daily_err)
                daily_err = prev_daily
            st_err = work_dir / "video_daily_state_err.json"
            st_err.write_text(json.dumps(daily_err, indent=2), encoding="utf-8")

            client.commit_files(
                source_repo,
                [
                    (err_file, f"logs/mp4_errors/{song_id}.json"),
                    (log_file, f"logs/mp4_logs/{song_id}_error.log"),
                    (st_err, "logs/video_daily_state.json"),
                ],
                f"Record failure telemetry for {Path(midi_repo_path).name}",
                verify_first_path=False,
            )
        except Exception as rep_err:
            log.log(f"Could not upload failure telemetry to HF: {rep_err}", err=True)

        append_step_summary([
            f"## Pipeline Failure: `{Path(midi_repo_path).name}`",
            f"- **Error:** `{type(exc).__name__}: {exc}`",
            f"- **Checkpoint Preserved:** `{saved_ckpt}` ({len(completed_map_ref)}/{num_chunks_ref} chunks)",
        ])
        action = "FAILED"
        next_cooldown_s = 0
        videos_done_after = videos_done_today
        raise

    finally:
        if fm:
            try:
                fm.close()
            except Exception:
                pass
        client.close()
        log.close()
        try:
            if log_file.exists():
                shutil.copy2(str(log_file), str(artifact_log_copy))
        except Exception:
            pass
        set_github_outputs(
            {
                "action": action,
                "cooldown_seconds": next_cooldown_s,
                "videos_done_today": videos_done_after,
                "continuation_song": next_resume_song,
                "cycle_id": cycle_id,
            }
        )
        shutil.rmtree(work_dir, ignore_errors=True)


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Daily 1-worker checkpointed MIDI-to-MP4 synced pipeline")
    ap.add_argument("--mode", required=True, choices=("prepare", "render"))
    ap.add_argument("--source-repo", default=DEFAULT_SOURCE_REPO)
    ap.add_argument("--temp-repo", default="")
    ap.add_argument("--wav-folder", default="rendered_wavs")
    ap.add_argument("--mp4-folder", default="mp4")
    ap.add_argument("--plan", default="batch_state/daily_plan.json")
    ap.add_argument("--report-dir", default="batch_state/reports")
    ap.add_argument("--max-videos-per-day", type=int, default=2)
    ap.add_argument("--videos-done-today", type=int, default=0)
    ap.add_argument("--cycle-id", default="")
    ap.add_argument("--continuation-song", default="")
    ap.add_argument("--force-run-today", action="store_true")
    ap.add_argument("--no-create-temp-repo", action="store_true")

    # Render & checkpoint options
    ap.add_argument("--max-runtime-seconds", type=int, default=18000, help="5h00m stop threshold before 5h30m GH limit")
    ap.add_argument("--runtime-safety-margin", type=float, default=240.0, help="Margin before deadline for final chunk check")
    ap.add_argument("--chunk-seconds", type=int, default=15, help="Exact frame chunk length in seconds (15s = 900 frames @ 60fps)")
    ap.add_argument("--checkpoint-commit-interval", type=int, default=4, help="Upload chunks to HF temp every N chunks")
    ap.add_argument("--cooldown-checkpoint-sec", type=int, default=3600, help="Wait 1h before resuming unfinished video")
    ap.add_argument("--cooldown-between-videos-sec", type=int, default=7200, help="Wait 2h between video #1 and video #2")

    # Video & Audio mux options
    ap.add_argument("--width", type=int, default=1920)
    ap.add_argument("--height", type=int, default=1200)
    ap.add_argument("--fps", type=int, default=60)
    ap.add_argument("--crf", type=int, default=10)
    ap.add_argument("--preset-x264", default="slow")
    ap.add_argument("--audio-codec", default="flac", choices=("flac", "alac", "copy", "aac"), help="Lossless native audio codec in MP4/MKV (default: flac)")
    ap.add_argument("--audio-bitrate", default="320k")
    ap.add_argument("--preroll-hint", type=float, default=0.25)
    ap.add_argument("--outro-padding", type=float, default=0.25)
    ap.add_argument("--settings", default="")
    ap.add_argument("--preset", default="")
    ap.add_argument("--channel", default="", help="Optional Playwright browser channel (chrome / msedge)")
    ap.add_argument("--stall-timeout-sec", type=float, default=float(os.environ.get("FAHH_STALL_TIMEOUT_S", "180")))
    ap.add_argument("--min-free-disk-gb", type=float, default=2.5, help="Minimum local disk headroom before rendering")
    ap.add_argument("--log-interval", type=float, default=float(os.environ.get("FAHH_LOG_INTERVAL_S", "300")))

    args = ap.parse_args(argv)
    if args.mode == "prepare":
        return cmd_prepare(args)
    return cmd_render(args)


if __name__ == "__main__":
    raise SystemExit(main())
