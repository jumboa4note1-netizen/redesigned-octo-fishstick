#!/usr/bin/env python3
"""Comprehensive offline + real-ffmpeg E2E tests for the checkpointed synced video pipeline."""
from __future__ import annotations

import json as _json
import math
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import wave
from pathlib import Path
from unittest.mock import MagicMock

import mido
from huggingface_hub.errors import HfHubHTTPError
from PIL import Image, ImageDraw

sys.path.insert(0, str(Path(__file__).resolve().parent))

import av_sync as avs  # noqa: E402
import daily_runner as dr  # noqa: E402
import fahh_midi as fm_mod  # noqa: E402
from fahh_midi import FahhMidi, _PipeServer, concat_mp4_chunks, verify_mp4  # noqa: E402
from hf_temp_manager import (  # noqa: E402
    ResilientHfClient,
    ensure_free_disk_bytes,
    map_midi_to_mp4_path,
    map_midi_to_wav_candidates,
)


def _create_test_midi(path: Path, note_times: list[float], dur_last: float = 0.4) -> Path:
    mid = mido.MidiFile(ticks_per_beat=480)
    tr = mido.MidiTrack()
    mid.tracks.append(tr)
    tr.append(mido.MetaMessage("set_tempo", tempo=500000, time=0))  # 120 bpm -> 960 ticks/s
    events: list[tuple[int, str, int, int]] = []
    for i, t in enumerate(note_times):
        t0 = int(round(t * 960))
        t1 = int(round((t + dur_last) * 960))
        pitch = 60 + (i % 7) * 2
        events.append((t0, "note_on", pitch, 100))
        events.append((t1, "note_off", pitch, 0))
    events.sort(key=lambda e: (e[0], 0 if e[1] == "note_off" else 1))
    last_tick = 0
    for tick, typ, note, vel in events:
        tr.append(mido.Message(typ, note=note, velocity=vel, time=max(0, tick - last_tick)))
        last_tick = tick
    tr.append(mido.MetaMessage("end_of_track", time=96))
    mid.save(str(path))
    return path


def _create_piano_like_wav(path: Path, onset_times_s: list[float], total_dur_s: float, sr: int = 48000) -> Path:
    n_samples = int(round(total_dur_s * sr))
    buf = [0.0] * n_samples
    # Subtle -72 dBFS background floor before first note
    for i in range(n_samples):
        buf[i] = 0.00018 * math.sin(2 * math.pi * 60.0 * i / sr)
    for k, t_on in enumerate(onset_times_s):
        start_idx = int(round(t_on * sr))
        freq = 261.63 * (2 ** ((k % 7) / 12.0))
        note_len = int(0.8 * sr)
        for j in range(note_len):
            idx = start_idx + j
            if idx >= n_samples:
                break
            t = j / float(sr)
            # Sharp piano attack (~2ms) + harmonic exponential decay
            env = (1.0 - math.exp(-t / 0.002)) * math.exp(-t / 0.22)
            sig = 0.45 * env * (
                math.sin(2 * math.pi * freq * t)
                + 0.45 * math.sin(2 * math.pi * 2.0 * freq * t)
                + 0.2 * math.sin(2 * math.pi * 3.0 * freq * t)
            )
            buf[idx] += sig
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        frames = bytearray()
        for s in buf:
            v = max(-32767, min(32767, int(round(s * 32767.0))))
            frames.extend(struct.pack("<hh", v, v))
        wf.writeframes(bytes(frames))
    return path


def _encode_synthetic_piano_chunk(
    frames_range: range,
    out_mp4: Path,
    *,
    width: int = 640,
    height: int = 360,
    fps: int = 30,
    strike_frame: int = 60,
) -> Path:
    ffmpeg = shutil.which("ffmpeg")
    assert ffmpeg is not None
    cmd = [
        ffmpeg,
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "rawvideo",
        "-pix_fmt",
        "rgb24",
        "-s",
        f"{width}x{height}",
        "-r",
        str(fps),
        "-i",
        "pipe:0",
        "-an",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-crf",
        "12",
        "-bf",
        "0",
        "-force_key_frames",
        "expr:eq(n,0)",
        "-fps_mode",
        "cfr",
        "-r",
        str(fps),
        "-video_track_timescale",
        "60000",
        "-pix_fmt",
        "yuv420p",
        str(out_mp4),
    ]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE)
    assert proc.stdin is not None
    y_rail = int(height * 0.79)
    y_key0, y_key1 = int(height * 0.82), int(height * 0.91)
    for f in frames_range:
        im = Image.new("RGB", (width, height), (14, 10, 8))
        draw = ImageDraw.Draw(im)
        # Falling note bar smoothly descending toward strike line y_rail
        y_bot = int(y_rail - (strike_frame - f) * 5)
        y_top = y_bot - 45
        if y_bot > 0 and y_top < y_rail:
            draw.rectangle([225, max(0, y_top), 285, min(y_rail, y_bot)], fill=(232, 179, 76))
        # Idle white keyboard strip
        draw.rectangle([20, y_key0, width - 20, y_key1], fill=(240, 232, 214))
        # At strike_frame and for 24 frames after, light up key + damper strike flash!
        if f >= strike_frame and (f - strike_frame) < 25:
            draw.rectangle([0, y_rail - 4, width, y_rail + 4], fill=(255, 220, 120))
            draw.rectangle([220, y_key0 + 2, 290, y_key1 - 2], fill=(255, 175, 45))
        proc.stdin.write(im.tobytes())
    proc.stdin.close()
    err = proc.stderr.read() if proc.stderr else b""
    if proc.stderr:
        proc.stderr.close()
    rc = proc.wait()
    if rc != 0:
        raise RuntimeError(f"Synthetic chunk encode failed: {err.decode(errors='replace')}")
    return out_mp4


class VideoPipelineUnitAndE2ETests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="pvs_test_"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_01_alphabetical_wav_prerequisite_and_exact_filenames(self) -> None:
        client = ResilientHfClient(token=None)
        fake_tree = {
            "Z_Piece.mid": 2000,
            "rendered_wavs/Z_Piece.wav": 500000,
            "A_NoWav.mid": 2000,  # NO wav -> MUST BE SKIPPED!
            "B_Done.mid": 2000,
            "rendered_wavs/B_Done.wav": 500000,
            "mp4/B_Done.mp4": 900000,  # already done -> SKIPPED!
            "C_FirstReady.H.1 - 1. (Op.3).mid": 2500,
            "rendered_wavs/C_FirstReady.H.1 - 1. (Op.3).wav": 600000,
            "D_TinyWav.mid": 2500,
            "rendered_wavs/D_TinyWav.wav": 100,  # too tiny/corrupt -> SKIPPED!
        }
        client.list_dataset_files = lambda repo_id, **kw: fake_tree  # type: ignore
        eligible, stats = client.scan_eligible_alphabetical("RdxradiTor/pianocore-subset-a-unique")
        self.assertEqual(stats["total_midis"], 5)
        self.assertEqual(stats["already_has_mp4"], 1)
        self.assertEqual(stats["waiting_for_wav"], 2)
        self.assertEqual([e.source_midi_path for e in eligible], [
            "C_FirstReady.H.1 - 1. (Op.3).mid",
            "Z_Piece.mid",
        ])
        self.assertEqual(
            eligible[0].target_mp4_path,
            "mp4/C_FirstReady.H.1 - 1. (Op.3).mp4",
        )
        self.assertEqual(map_midi_to_mp4_path("Albéniz, I. - España.midi"), "mp4/Albéniz, I. - España.mp4")
        self.assertIn("rendered_wavs/sub/a.wav", map_midi_to_wav_candidates("sub/a.mid"))

    def test_02_temp_storage_3tier_resolution(self) -> None:
        client = ResilientHfClient(token="hf_dummy")
        client.whoami_username = lambda: "RdxradiTor"  # type: ignore

        # Tier 1: Existing private `<user>/temp` found & writable
        client.api = MagicMock()
        info = MagicMock()
        info.private = True
        client.api.repo_info.return_value = info
        t1 = client.resolve_temp_storage(source_repo="RdxradiTor/pianocore-subset-a-unique")
        self.assertEqual(t1.repo_id, "RdxradiTor/temp")
        self.assertTrue(t1.is_dedicated_repo)
        self.assertTrue(t1.is_private)

        # Tier 2 -> Tier 3 fallback: `temp` repo 404 + create blocked -> uses main repo `temp/` folder
        resp_404 = MagicMock()
        resp_404.status_code = 404
        client.api.repo_info.side_effect = HfHubHTTPError("Not found", response=resp_404)
        client.api.create_repo.side_effect = RuntimeError("Repo creation forbidden")
        t3 = client.resolve_temp_storage(source_repo="RdxradiTor/pianocore-subset-a-unique")
        self.assertEqual(t3.repo_id, "RdxradiTor/pianocore-subset-a-unique")
        self.assertFalse(t3.is_dedicated_repo)
        self.assertEqual(t3.root_prefix, "temp/checkpoints")

    def test_03_chunk_partition_and_zero_drift_concat_plus_av_onset_sync(self) -> None:
        if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
            self.skipTest("ffmpeg/ffprobe not installed")

        # 1. Build MIDI with first note at 0.300s + subsequent notes for xcorr locking
        midi_onsets = [0.300, 0.700, 1.050, 1.400, 1.850, 2.200, 2.650, 3.000]
        midi_p = _create_test_midi(self.tmp / "piece.mid", midi_onsets, dur_last=0.25)

        # 2. Build WAV simulating 0.250s REAPER preroll -> acoustic note 1 occurs at 0.300 + 0.250 = 0.550s!
        preroll = 0.250
        wav_onsets = [t + preroll for t in midi_onsets]
        wav_p = _create_piano_like_wav(self.tmp / "piece.wav", wav_onsets, total_dur_s=4.5)

        # 3. Synthesize 3 separate CFR video chunks (total 150 frames @ 30fps = 5.000s, leadIn=2.000s)
        # First note visual strike frame = (2.000 + 0.300) * 30 = frame 69 (t = 2.300s)!
        fps = 30
        total_f = 150
        strike_f = 69
        chunks_plan = dr.build_frame_chunks(total_f, 50)
        self.assertEqual(len(chunks_plan), 3)

        chunk_paths = []
        for ch in chunks_plan:
            cp = self.tmp / f"chunk_{ch['index']}.mp4"
            _encode_synthetic_piano_chunk(
                range(ch["start_frame"], ch["end_frame"]),
                cp,
                width=640,
                height=360,
                fps=fps,
                strike_frame=strike_f,
            )
            p_chk = verify_mp4(cp, 640, 360, min_frames=50, exact_frames=50)
            self.assertEqual(p_chk["nb_frames"], 50)
            chunk_paths.append(cp)

        assembled = self.tmp / "assembled_silent.mp4"
        concat_meta = concat_mp4_chunks(
            chunk_paths,
            assembled,
            expected_width=640,
            expected_height=360,
            expected_fps=fps,
            expected_total_frames=total_f,
        )
        self.assertEqual(concat_meta["nb_frames"], total_f)
        self.assertLessEqual(concat_meta["drift_ms"], 5.0)

        # 4. Run full Precision AV Onset + Phrase XCorr + Visual Strike Check + Sample-Accurate Mux!
        manifest = {
            "synchronization": {
                "leadInSeconds": 2.0,
                "firstNoteMidiTimeSeconds": 0.300,
                "firstNoteVideoTimeSeconds": 2.300,
                "firstNoteVideoFrame": strike_f,
            },
            "video": {"width": 640, "height": 360, "fps": fps, "totalFrames": total_f},
        }
        out_mp4 = self.tmp / "final_synced.mp4"
        report = avs.mux_verified_av(
            video_path=assembled,
            audio_path=wav_p,
            midi_path=midi_p,
            output_path=out_mp4,
            manifest=manifest,
            expected_preroll_hint_s=0.25,
            outro_padding_sec=2.0,
            preset_tail="ultrafast",
        )
        # Expected shift: visual(2.300s) - audio_onset(0.550s) = +1.750s (+84000 samples @ 48kHz)!
        self.assertTrue(report.sync_verified)
        self.assertIn("Pixel strike verified", report.notes)
        self.assertAlmostEqual(report.applied_audio_delay_s, 1.750, delta=0.025)
        self.assertGreater(report.xcorr_confidence, 0.25)
        self.assertIsNotNone(report.post_mux_post_strike_db)
        self.assertGreater(report.post_mux_post_strike_db or -99, -35.0)
        if report.post_mux_pre_strike_db is not None:
            self.assertLess(report.post_mux_pre_strike_db, -45.0)
        # Final muxed duration should extend seamlessly to accommodate 1.75s + 4.5s + 2.0s = ~8.25s
        self.assertGreater(report.final_duration_s, 7.5)
        self.assertGreater(report.video_extended_s, 2.5)
        final_probe = verify_mp4(out_mp4, 640, 360, min_frames=total_f, require_audio=True)
        self.assertEqual(final_probe["audio_streams"], 1)

    def test_04_daily_cycle_state_transitions_and_5h_resume(self) -> None:
        chunks = dr.build_frame_chunks(14400, 900)  # 240s @ 60fps in 15s chunks -> 16 exact chunks
        self.assertEqual(len(chunks), 16)
        self.assertEqual(chunks[0], {"index": 0, "start_frame": 0, "end_frame": 900})
        self.assertEqual(chunks[-1], {"index": 15, "start_frame": 13500, "end_frame": 14400})
        # Check zero gaps/overlaps
        for a, b in zip(chunks, chunks[1:]):
            self.assertEqual(a["end_frame"], b["start_frame"])

    def test_05_mock_e2e_5h_checkpoint_pause_resume_and_daily_cap(self) -> None:
        if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
            self.skipTest("ffmpeg/ffprobe not installed")

        import json as _json

        store: dict[str, dict[str, bytes]] = {
            "RdxradiTor/pianocore-subset-a-unique": {},
            "RdxradiTor/temp": {},
        }
        onsets = [0.25, 0.65, 1.05, 1.45, 1.85]
        for nm in ("A_Song.mid", "B_Song.mid", "C_Song.mid"):
            mp = _create_test_midi(self.tmp / nm, onsets)
            wp = _create_piano_like_wav(self.tmp / nm.replace(".mid", ".wav"), [t + 0.25 for t in onsets], 3.2)
            store["RdxradiTor/pianocore-subset-a-unique"][nm] = mp.read_bytes()
            store["RdxradiTor/pianocore-subset-a-unique"][f"rendered_wavs/{nm.replace('.mid', '.wav')}"] = wp.read_bytes()

        render_calls: list[tuple[str, int, int]] = []
        simulate_timeout_after_first = [False]
        clock = [1000.0]

        class FakeClient:
            def __init__(self, token: str | None = None):
                self.token = token

            def list_dataset_files(self, repo_id: str, *, revision: str = "main", prefix: str | None = None):
                d = store.get(repo_id, {})
                return {k: len(v) for k, v in d.items() if not prefix or k.startswith(prefix.strip("/"))}

            def scan_eligible_alphabetical(self, source_repo: str, **kw):
                c = ResilientHfClient(token=None)
                c.list_dataset_files = self.list_dataset_files  # type: ignore
                return c.scan_eligible_alphabetical(source_repo, **kw)

            def resolve_temp_storage(self, *, source_repo: str, explicit_temp_repo: str = "", allow_create_repo: bool = True):
                return dr.TempLocation("RdxradiTor/temp", "checkpoints", True, True, "Fake temp repo")

            def download_file(self, repo_id: str, repo_path: str, dest_path: str | Path, **kw):
                data = store[repo_id][repo_path.lstrip("/")]
                p = Path(dest_path)
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(data)
                return p

            def read_json_with_status(self, repo_id: str, repo_path: str):
                raw = store.get(repo_id, {}).get(repo_path.lstrip("/"))
                if raw is None:
                    return None, "missing"
                return _json.loads(raw.decode("utf-8")), "ok"

            def read_json_if_exists(self, repo_id: str, repo_path: str):
                raw = store.get(repo_id, {}).get(repo_path.lstrip("/"))
                return _json.loads(raw.decode("utf-8")) if raw else None

            def close(self) -> None:
                pass

            def commit_files(self, repo_id: str, files, commit_message: str, **kw):
                for loc, dst in files:
                    store[repo_id][dst.lstrip("/")] = Path(loc).read_bytes()
                return f"mock://commit/{repo_id}"

            def delete_folder_prefix(self, repo_id: str, folder_prefix: str, commit_message: str):
                pre = folder_prefix.strip("/")
                keys = [k for k in list(store[repo_id]) if k == pre or k.startswith(pre + "/")]
                for k in keys:
                    del store[repo_id][k]
                return len(keys)

        class FakeFahhMidi:
            def __init__(self, **kw):
                self.loaded = ""

            def __enter__(self):
                return self

            def __exit__(self, *a):
                pass

            def start(self):
                return self

            def close(self):
                pass

            def update(self, *a):
                pass

            def load_midi(self, p):
                self.loaded = Path(p).name
                return {"displayTitle": Path(p).stem, "noteCount": 5, "durationSeconds": 2.25}

            def api(self, m, *a):
                if m == "getSyncManifest":
                    return {
                        "synchronization": {
                            "leadInSeconds": 2.0,
                            "firstNoteMidiTimeSeconds": 0.25,
                            "firstNoteVideoTimeSeconds": 2.25,
                            "firstNoteVideoFrame": 68,
                        },
                        "video": {"width": 320, "height": 240, "fps": 30, "totalFrames": 120},
                    }
                return {}

            def render_mp4_lossless(self, out_p, *, start_frame=0, end_frame=120, fps=30, width=320, height=240, **kw):
                render_calls.append((self.loaded, start_frame, end_frame))
                _encode_synthetic_piano_chunk(
                    range(start_frame, end_frame),
                    Path(out_p),
                    width=width,
                    height=height,
                    fps=fps,
                    strike_frame=68,
                )
                if simulate_timeout_after_first[0] and start_frame == 0:
                    clock[0] += 18000.0  # Jump clock past 5h deadline cleanly after chunk 0!
                return {"probe": verify_mp4(out_p, width, height, exact_frames=(end_frame - start_frame))}

        def _read_gh_out(path: Path) -> dict[str, str]:
            out = {}
            for ln in path.read_text(encoding="utf-8").splitlines():
                if "=" in ln:
                    k, v = ln.split("=", 1)
                    out[k] = v
            return out

        orig_client = dr.ResilientHfClient
        orig_fm = fm_mod.FahhMidi
        orig_mono = dr.time.monotonic
        try:
            dr.ResilientHfClient = FakeClient  # type: ignore
            fm_mod.FahhMidi = FakeFahhMidi  # type: ignore
            dr.time.monotonic = lambda: clock[0]  # type: ignore
            os.environ["HF_TOKEN"] = "hf_test_dummy"

            plan_f = self.tmp / "plan.json"
            rep_dir = self.tmp / "reports"
            gh_out = self.tmp / "gh_out.txt"
            os.environ["GITHUB_OUTPUT"] = str(gh_out)

            # ── RUN 1: A_Song.mid renders chunk 0 [0..60), hits simulated 5h deadline -> CONTINUE_SAME_VIDEO (1h)
            simulate_timeout_after_first[0] = True
            clock[0] = 1000.0
            gh_out.write_text("", encoding="utf-8")
            dr.main(["--mode", "prepare", "--plan", str(plan_f)])
            o1_prep = _read_gh_out(gh_out)
            self.assertEqual(o1_prep["should_run"], "true")
            self.assertEqual(o1_prep["chosen_midi"], "A_Song.mid")

            gh_out.write_text("", encoding="utf-8")
            dr.main([
                "--mode", "render", "--plan", str(plan_f), "--report-dir", str(rep_dir),
                "--max-runtime-seconds", "600", "--runtime-safety-margin", "60",
                "--chunk-seconds", "2", "--fps", "30", "--width", "320", "--height", "240",
                "--preset-x264", "ultrafast", "--preset", "", "--log-interval", "999",
            ])
            o1 = _read_gh_out(gh_out)
            self.assertEqual(o1["action"], "CONTINUE_SAME_VIDEO")
            self.assertEqual(o1["cooldown_seconds"], "3600")
            self.assertEqual(o1["videos_done_today"], "0")
            self.assertEqual(o1["continuation_song"], "A_Song.mid")
            self.assertTrue(any(k.endswith("checkpoint.json") for k in store["RdxradiTor/temp"]))

            # ── RUN 2 (1h later): Resumes A_Song.mid from chunk 1 [60..120), finishes & uploads -> WAIT_NEXT_VIDEO (2h)
            simulate_timeout_after_first[0] = False
            clock[0] = 1000.0
            gh_out.write_text("", encoding="utf-8")
            dr.main([
                "--mode", "prepare", "--plan", str(plan_f),
                "--videos-done-today", o1["videos_done_today"],
                "--cycle-id", o1["cycle_id"],
                "--continuation-song", o1["continuation_song"],
            ])
            gh_out.write_text("", encoding="utf-8")
            dr.main([
                "--mode", "render", "--plan", str(plan_f), "--report-dir", str(rep_dir),
                "--max-runtime-seconds", "600", "--runtime-safety-margin", "60",
                "--chunk-seconds", "2", "--fps", "30", "--width", "320", "--height", "240",
                "--preset-x264", "ultrafast", "--preset", "", "--log-interval", "999",
            ])
            o2 = _read_gh_out(gh_out)
            self.assertEqual(o2["action"], "WAIT_NEXT_VIDEO")
            self.assertEqual(o2["cooldown_seconds"], "7200")
            self.assertEqual(o2["videos_done_today"], "1")
            self.assertIn("mp4/A_Song.mp4", store["RdxradiTor/pianocore-subset-a-unique"])
            # Verify temp checkpoint cleaned up after upload
            self.assertEqual(len(store["RdxradiTor/temp"]), 0)
            # Chunk 0 was NOT re-rendered in Run 2!
            a_calls = [c for c in render_calls if c[0] == "A_Song.mid"]
            self.assertEqual(a_calls, [("A_Song.mid", 0, 60), ("A_Song.mid", 60, 120)])

            # ── RUN 3 (2h later): Renders Video #2 (B_Song.mid) -> DAILY_COMPLETE (shut down!)
            gh_out.write_text("", encoding="utf-8")
            dr.main([
                "--mode", "prepare", "--plan", str(plan_f),
                "--videos-done-today", o2["videos_done_today"],
                "--cycle-id", o2["cycle_id"],
            ])
            o3_prep = _read_gh_out(gh_out)
            self.assertEqual(o3_prep["chosen_midi"], "B_Song.mid")

            gh_out.write_text("", encoding="utf-8")
            dr.main([
                "--mode", "render", "--plan", str(plan_f), "--report-dir", str(rep_dir),
                "--max-runtime-seconds", "600", "--runtime-safety-margin", "60",
                "--chunk-seconds", "2", "--fps", "30", "--width", "320", "--height", "240",
                "--preset-x264", "ultrafast", "--preset", "", "--log-interval", "999",
            ])
            o3 = _read_gh_out(gh_out)
            self.assertEqual(o3["action"], "DAILY_COMPLETE")
            self.assertEqual(o3["cooldown_seconds"], "0")
            self.assertEqual(o3["videos_done_today"], "2")
            self.assertIn("mp4/B_Song.mp4", store["RdxradiTor/pianocore-subset-a-unique"])

            # ── RUN 4: Prepare with 2/2 done today refuses to touch C_Song.mid until tomorrow!
            gh_out.write_text("", encoding="utf-8")
            dr.main(["--mode", "prepare", "--plan", str(plan_f), "--videos-done-today", "2", "--cycle-id", o3["cycle_id"]])
            o4 = _read_gh_out(gh_out)
            self.assertEqual(o4["should_run"], "false")
            self.assertEqual(o4["action"], "DAILY_COMPLETE")
            self.assertNotIn("mp4/C_Song.mp4", store["RdxradiTor/pianocore-subset-a-unique"])
        finally:
            dr.ResilientHfClient = orig_client  # type: ignore
            fm_mod.FahhMidi = orig_fm  # type: ignore
            dr.time.monotonic = orig_mono  # type: ignore
            os.environ.pop("GITHUB_OUTPUT", None)

    def test_06_crash_recovery_saves_staged_chunks_and_error_report(self) -> None:
        if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
            self.skipTest("ffmpeg/ffprobe required for crash recovery test")

        midi_bytes = _create_test_midi(self.tmp / "Crash_Test.mid", [0.25, 0.75, 1.25, 1.75]).read_bytes()
        wav_bytes = _create_piano_like_wav(self.tmp / "Crash_Test.wav", [0.5, 1.0, 1.5, 2.0], total_dur_s=4.0).read_bytes()

        store: dict[str, dict[str, bytes]] = {
            "RdxradiTor/pianocore-subset-a-unique": {
                "Crash_Test.mid": midi_bytes,
                "rendered_wavs/Crash_Test.wav": wav_bytes,
            },
            "RdxradiTor/temp": {},
        }

        class FakeCrashClient:
            def __init__(self, token=None):
                pass

            def list_dataset_files(self, repo_id: str, *, revision: str = "main", prefix: str | None = None):
                d = store.get(repo_id, {})
                return {k: len(v) for k, v in d.items() if not prefix or k.startswith(prefix.strip("/"))}

            def scan_eligible_alphabetical(self, source_repo: str, **kw):
                with ResilientHfClient(token=None) as c:
                    c.list_dataset_files = self.list_dataset_files  # type: ignore
                    return c.scan_eligible_alphabetical(source_repo, **kw)

            def resolve_temp_storage(self, *, source_repo: str, explicit_temp_repo: str = "", allow_create_repo: bool = True):
                return dr.TempLocation("RdxradiTor/temp", "checkpoints", True, True, "Fake temp repo")

            def download_file(self, repo_id: str, repo_path: str, dest_path: str | Path, **kw):
                p = Path(dest_path)
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(store[repo_id][repo_path.lstrip("/")])
                return p

            def read_json_with_status(self, repo_id: str, repo_path: str):
                raw = store.get(repo_id, {}).get(repo_path.lstrip("/"))
                return (_json.loads(raw.decode("utf-8")), "ok") if raw else (None, "missing")

            def read_json_if_exists(self, repo_id: str, repo_path: str):
                raw = store.get(repo_id, {}).get(repo_path.lstrip("/"))
                return _json.loads(raw.decode("utf-8")) if raw else None

            def commit_files(self, repo_id: str, files, commit_message: str, **kw):
                for loc, dst in files:
                    store[repo_id][dst.lstrip("/")] = Path(loc).read_bytes()
                return f"mock://commit/{repo_id}"

            def delete_folder_prefix(self, repo_id: str, folder_prefix: str, commit_message: str):
                return 0

            def close(self) -> None:
                pass

        class CrashOnChunk2FahhMidi:
            def __init__(self, **kw):
                pass

            def start(self):
                return self

            def close(self):
                pass

            def update(self, *a):
                pass

            def load_midi(self, p):
                return {"displayTitle": "Crash_Test", "noteCount": 4, "durationSeconds": 2.15}

            def api(self, m, *a):
                if m == "getSyncManifest":
                    return {
                        "synchronization": {"leadInSeconds": 2.0, "firstNoteMidiTimeSeconds": 0.25, "firstNoteVideoTimeSeconds": 2.25, "firstNoteVideoFrame": 68},
                        "video": {"width": 320, "height": 240, "fps": 30, "totalFrames": 120},
                    }
                return {}

            def render_mp4_lossless(self, out_p, *, start_frame=0, end_frame=120, fps=30, width=320, height=240, **kw):
                if start_frame > 0:
                    raise RuntimeError("Simulated Chromium tab OOM crash on chunk 2")
                _encode_synthetic_piano_chunk(range(start_frame, end_frame), Path(out_p), width=width, height=height, fps=fps, strike_frame=68)
                return {"probe": verify_mp4(out_p, width, height, exact_frames=(end_frame - start_frame))}

        orig_client = dr.ResilientHfClient
        orig_fm = fm_mod.FahhMidi
        try:
            dr.ResilientHfClient = FakeCrashClient  # type: ignore
            fm_mod.FahhMidi = CrashOnChunk2FahhMidi  # type: ignore
            os.environ["HF_TOKEN"] = "hf_test_dummy"
            plan_f = self.tmp / "crash_plan.json"
            rep_dir = self.tmp / "crash_reports"
            dr.main(["--mode", "prepare", "--plan", str(plan_f)])
            with self.assertRaises(RuntimeError):
                dr.main([
                    "--mode", "render", "--plan", str(plan_f), "--report-dir", str(rep_dir),
                    "--chunk-seconds", "2", "--checkpoint-commit-interval", "10",  # Force unstaged chunk 0 before crash!
                    "--fps", "30", "--width", "320", "--height", "240",
                    "--preset-x264", "ultrafast", "--preset", "", "--log-interval", "999",
                ])

            # Chunk 0 + checkpoint.json MUST have been emergency-flushed to temp!
            temp_keys = list(store["RdxradiTor/temp"].keys())
            self.assertTrue(any(k.endswith("checkpoint.json") for k in temp_keys))
            self.assertTrue(any(k.endswith("chunk_00000_0000000_0000060.mp4") for k in temp_keys))

            # Daily state + structured error report MUST be persisted in source_repo logs/!
            main_store = store["RdxradiTor/pianocore-subset-a-unique"]
            self.assertIn("logs/video_daily_state.json", main_store)
            daily_doc = _json.loads(main_store["logs/video_daily_state.json"].decode("utf-8"))
            self.assertEqual(daily_doc["status"], "FAILED_CHECKPOINTED")
            self.assertEqual(daily_doc["in_progress_song"], "Crash_Test.mid")
            self.assertTrue(any(k.startswith("logs/mp4_errors/") and k.endswith(".json") for k in main_store))
            self.assertTrue((rep_dir / "error_report.json").exists())
            self.assertGreater(ensure_free_disk_bytes(self.tmp, 1024, label="tmp"), 1024)
        finally:
            dr.ResilientHfClient = orig_client  # type: ignore
            fm_mod.FahhMidi = orig_fm  # type: ignore

    def test_07_stall_watchdog_aborts_hung_stream(self) -> None:
        srv = _PipeServer(dist_dir=None)
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(20)"], stdin=subprocess.PIPE)
        stop_evt = threading.Event()
        try:
            srv.begin_pipe(proc, 320, 240)
            fm = FahhMidi(timeout_s=5, stall_timeout_s=0.35)
            fm._pipe_server = srv
            mon = threading.Thread(
                target=fm._monitor,
                args=(stop_evt, proc, 5.0, "stall-test", 30, 320, 240, 0.35, 60),
                daemon=True,
            )
            mon.start()
            mon.join(timeout=3.0)
            self.assertFalse(mon.is_alive(), "Stall monitor thread did not trigger in time")
            self.assertIsNotNone(srv._pipe_error)
            self.assertIn("Render stalled", str(srv._pipe_error))
            proc.wait(timeout=3.0)
            self.assertIsNotNone(proc.poll())
        finally:
            stop_evt.set()
            if proc.poll() is None:
                proc.kill()
                proc.wait()
            srv.close()

    def test_08_real_headless_browser_chrome_canvas_to_av_synced_mp4_e2e(self) -> None:
        if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
            self.skipTest("ffmpeg/ffprobe required for real browser E2E test")
        dist_index = Path(__file__).resolve().parent.parent / "dist" / "index.html"
        if not dist_index.exists():
            self.skipTest("Built dist/index.html missing; run npm run build first")

        midi_path = _create_test_midi(self.tmp / "Real_E2E_Piece.mid", [0.30, 0.80, 1.30, 1.80, 2.30], dur_last=0.4)
        # Render realistic WAV with 0.45s VST preroll delay -> acoustic onset at 0.75s
        wav_path = _create_piano_like_wav(self.tmp / "Real_E2E_Piece.wav", [0.75, 1.25, 1.75, 2.25, 2.75], total_dur_s=5.0)

        try:
            fm = FahhMidi(viewport=(640, 400), timeout_s=60, stall_timeout_s=30)
            fm.start()
        except Exception as exc:
            self.skipTest(f"No headless Chromium/Chrome/Edge available locally: {exc}")

        try:
            fm.update({"video.width": 640, "video.height": 400, "video.fps": 30, "video.leadInSeconds": 2.0, "video.tailOutSeconds": 3.0})
            song_info = fm.load_midi(midi_path)
            self.assertEqual(song_info["noteCount"], 5)
            manifest = fm.api("getSyncManifest")
            total_frames = int(manifest["video"]["totalFrames"])
            mid_frame = total_frames // 2

            c0 = self.tmp / "real_chunk_0.mp4"
            c1 = self.tmp / "real_chunk_1.mp4"
            r0 = fm.render_mp4_lossless(
                c0, fps=30, width=640, height=400, crf=18, preset="ultrafast",
                start_frame=0, end_frame=mid_frame, write_manifest=False, log_interval_s=60, log_label="e2e-c0",
            )
            r1 = fm.render_mp4_lossless(
                c1, fps=30, width=640, height=400, crf=18, preset="ultrafast",
                start_frame=mid_frame, end_frame=total_frames, write_manifest=False, log_interval_s=60, log_label="e2e-c1",
            )
            self.assertEqual(r0["framesWritten"], mid_frame)
            self.assertEqual(r1["framesWritten"], total_frames - mid_frame)

            # Verify 3s outro kinematics directly on real rendered Chromium pixels (2s coast -> 1s complete stop)
            fm.update({"render.post.grain": 0, "render.ambientDust": False})
            song_end = float(song_info["durationSeconds"])
            f_c1 = fm.render_frame(self.tmp / "outro_c1.png", time=song_end + 0.5, width=640, height=400).read_bytes()
            f_c2 = fm.render_frame(self.tmp / "outro_c2.png", time=song_end + 1.4, width=640, height=400).read_bytes()
            f_s1 = fm.render_frame(self.tmp / "outro_s1.png", time=song_end + 2.2, width=640, height=400).read_bytes()
            f_s2 = fm.render_frame(self.tmp / "outro_s2.png", time=song_end + 2.8, width=640, height=400).read_bytes()
            self.assertNotEqual(f_c1, f_c2, "Expected blank outro lines to glide smoothly downward during 0..2s coast")
            self.assertEqual(f_s1, f_s2, "Expected complete stationary hold during final 1s of 3s outro")
        finally:
            fm.close()

        assembled = self.tmp / "real_assembled_silent.mp4"
        concat_info = concat_mp4_chunks(
            [c0, c1], assembled,
            expected_width=640, expected_height=400, expected_fps=30, expected_total_frames=total_frames,
        )
        self.assertEqual(concat_info["nb_frames"], total_frames)
        self.assertLess(concat_info["drift_ms"], 5.0)

        final_mp4 = self.tmp / "Real_E2E_Piece.mp4"
        report = avs.mux_verified_av(
            video_path=assembled, audio_path=wav_path, midi_path=midi_path,
            output_path=final_mp4, manifest=manifest, expected_preroll_hint_s=0.45,
            outro_padding_sec=0.25, audio_codec="flac", crf_tail=18, preset_tail="ultrafast",
        )
        # Visual strike at 2.30s; audio onset at 0.75s -> expected audio shift ~ +1.55s
        self.assertTrue(report.sync_verified)
        self.assertEqual(report.audit_verdict, "VERIFIED")
        self.assertEqual(report.audio_codec, "flac")
        self.assertEqual(report.video_extended_s, 0.0)
        self.assertAlmostEqual(report.applied_audio_delay_s, 1.55, delta=0.04)
        self.assertIsNotNone(report.post_mux_pre_strike_db)
        self.assertIsNotNone(report.post_mux_post_strike_db)
        self.assertLess(report.post_mux_pre_strike_db, -45.0)
        self.assertGreater(report.post_mux_post_strike_db, -25.0)

        final_probe = verify_mp4(final_mp4, 640, 400, min_frames=total_frames, require_audio=True)
        self.assertEqual(final_probe["audio_streams"], 1)

    def test_09_lossless_96khz_24bit_and_zero_reencode_copy_mux(self) -> None:
        if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
            self.skipTest("ffmpeg/ffprobe required")
        midi_path = _create_test_midi(self.tmp / "HiRes_96k.mid", [0.30, 0.80, 1.30, 1.80])
        sr = 96000
        dur_s = 3.5
        n_samples = int(round(dur_s * sr))
        buf = bytearray()
        onsets = [0.50, 1.00, 1.50, 2.00]
        for i in range(n_samples):
            t = i / float(sr)
            val = 0.00012 * math.sin(2 * math.pi * 60.0 * t)
            for k, ton in enumerate(onsets):
                dt = t - ton
                if 0.0 <= dt < 0.6:
                    freq = 329.63 * (2 ** ((k % 5) / 12.0))
                    env = (1.0 - math.exp(-dt / 0.002)) * math.exp(-dt / 0.2)
                    val += 0.45 * env * math.sin(2 * math.pi * freq * dt)
            s24 = max(-8388607, min(8388607, int(round(val * 8388607.0))))
            b = s24.to_bytes(3, "little", signed=True)
            buf.extend(b + b)
        wav96 = self.tmp / "HiRes_96k.wav"
        with wave.open(str(wav96), "wb") as wf:
            wf.setnchannels(2)
            wf.setsampwidth(3)
            wf.setframerate(sr)
            wf.writeframes(bytes(buf))

        vid = self.tmp / "hires_vid.mp4"
        _encode_synthetic_piano_chunk(range(0, 240), vid, width=320, height=240, fps=30, strike_frame=69)
        manifest = {
            "synchronization": {"firstNoteVideoTimeSeconds": 2.30, "firstNoteVideoFrame": 69},
            "video": {"fps": 30},
        }

        out_mp4 = self.tmp / "HiRes_flac.mp4"
        rep_flac = avs.mux_verified_av(
            video_path=vid, audio_path=wav96, midi_path=midi_path,
            output_path=out_mp4, manifest=manifest, expected_preroll_hint_s=0.20,
            outro_padding_sec=0.25, audio_codec="flac", crf_tail=23, preset_tail="ultrafast",
        )
        self.assertTrue(rep_flac.sync_verified)
        self.assertEqual(rep_flac.audio_codec, "flac")
        self.assertEqual(rep_flac.audio_sample_rate, 96000)
        self.assertEqual(rep_flac.audio_bits_per_sample, 24)
        p_flac = avs.probe_media_info(out_mp4)
        self.assertEqual(int(p_flac["audio"]["sample_rate"]), 96000)
        self.assertEqual(int(p_flac["audio"]["bits_per_raw_sample"]), 24)

        out_mkv = self.tmp / "HiRes_copy.mkv"
        rep_copy = avs.mux_verified_av(
            video_path=vid, audio_path=wav96, midi_path=midi_path,
            output_path=out_mkv, manifest=manifest, expected_preroll_hint_s=0.20,
            outro_padding_sec=0.25, audio_codec="copy", crf_tail=23, preset_tail="ultrafast",
        )
        self.assertTrue(rep_copy.sync_verified)
        self.assertEqual(rep_copy.audio_codec, "pcm_s24le")
        self.assertEqual(rep_copy.audio_sample_rate, 96000)
        self.assertEqual(rep_copy.audio_bits_per_sample, 24)

    def test_10_prepare_without_playwright_and_unicode_singlequote_safety(self) -> None:
        # 1) Reproduce CI `prepare` job environment where `playwright` is NOT installed at all
        script_dir = str(Path(__file__).resolve().parent)
        probe_code = (
            "import sys; sys.path.insert(0, %r); "
            "sys.modules['playwright'] = None; sys.modules['playwright.sync_api'] = None; "
            "import daily_runner as dr; "
            "gh_out = %r; import os; os.environ['GITHUB_OUTPUT'] = gh_out; "
            "dr.set_github_outputs({'chosen_midi': 'Chopin\\nLine.mid'}); "
            "print('PREPARE_IMPORT_OK')" % (script_dir, str(self.tmp / "gh_newline.txt"))
        )
        res = subprocess.run([sys.executable, "-c", probe_code], capture_output=True, text=True, timeout=15)
        self.assertEqual(res.returncode, 0, f"daily_runner failed without playwright: {res.stderr}")
        self.assertIn("PREPARE_IMPORT_OK", res.stdout)
        self.assertEqual((self.tmp / "gh_newline.txt").read_text(encoding="utf-8").strip(), "chosen_midi=Chopin Line.mid")

        # 2) Verify NFC/NFD Unicode MIDI<->WAV pairing (macOS NFD vs HF NFC)
        fake_tree = {
            "Chopin,_Fre\u0301de\u0301ric - Waltz.mid": 4096,
            "rendered_wavs/Chopin,_Fr\u00e9d\u00e9ric - Waltz.wav": 81920,
        }
        with ResilientHfClient(token=None) as client:
            client.list_dataset_files = lambda repo_id, **kw: fake_tree  # type: ignore
            eligible, stats = client.scan_eligible_alphabetical("dummy/repo")
            self.assertEqual(stats["eligible_ready"], 1)
            self.assertEqual(eligible[0].source_midi_path, "Chopin,_Fre\u0301de\u0301ric - Waltz.mid")
            self.assertEqual(eligible[0].source_wav_path, "rendered_wavs/Chopin,_Fr\u00e9d\u00e9ric - Waltz.wav")

        # 3) Verify apostrophes in video filename don't break FFmpeg tail-extension concat.txt
        if shutil.which("ffmpeg") and shutil.which("ffprobe"):
            midi_q = _create_test_midi(self.tmp / "L'Orage.mid", [0.30, 0.80, 1.30])
            wav_q = _create_piano_like_wav(self.tmp / "L'Orage.wav", [0.50, 1.00, 1.50], total_dur_s=6.0)
            vid_q = self.tmp / "L'Orage_silent.mp4"
            _encode_synthetic_piano_chunk(range(0, 90), vid_q, width=320, height=240, fps=30, strike_frame=69)
            out_q = self.tmp / "L'Orage_out.mp4"
            rep_q = avs.mux_verified_av(
                video_path=vid_q, audio_path=wav_q, midi_path=midi_q,
                output_path=out_q,
                manifest={"synchronization": {"firstNoteVideoTimeSeconds": 2.30, "firstNoteVideoFrame": 69}, "video": {"fps": 30}},
                outro_padding_sec=0.5, audio_codec="flac", crf_tail=23, preset_tail="ultrafast",
            )
            self.assertTrue(rep_q.sync_verified)
            self.assertGreater(rep_q.video_extended_s, 0.0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
