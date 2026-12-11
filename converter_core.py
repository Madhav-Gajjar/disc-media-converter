#!/usr/bin/env python3
"""Core conversion engine for DiscVault (CD/DVD & legacy media converter).

Converts DVD-Video (VIDEO_TS), VCD/SVCD (.dat/.mpg), loose legacy video files,
and legacy photos into modern MP4 (H.264 or H.265 + AAC) and JPEG/PNG files,
with corrupt-data detection, raw-VOB tail recovery, and parallel workers.
"""

from __future__ import annotations

import concurrent.futures
import datetime as dt
import json
import os
import re
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

VIDEO_EXTENSIONS = {
    ".avi", ".dat", ".divx", ".flv", ".m2ts", ".m4v", ".mkv", ".mov",
    ".mp4", ".mpeg", ".mpg", ".mts", ".ts", ".vob", ".wmv", ".3gp",
}
PHOTO_COPY_EXTENSIONS = {".jpg", ".jpeg", ".png", ".gif", ".webp"}
PHOTO_CONVERT_EXTENSIONS = {".bmp", ".tif", ".tiff", ".tga", ".pcx"}
IGNORED_EXTENSIONS = {".bup", ".ifo", ".dwz", ".ini", ".db", ".txt", ".nfo", ".cue", ".bin"}
IGNORED_TOP_DIRS = {"Converted", "__pycache__", ".git", ".venv", "venv"}
VCD_METADATA_DIRS = {"EXT", "VCD", "CDI"}

HARMLESS_LOG_PREFIXES = (
    "libdvdread:",
    "libdvdnav:",
    "[dvdvideo @",
    "Last message repeated",
)


@dataclass
class ConversionConfig:
    root_dir: Path
    out_dir: Path | None = None
    codec: str = "h264"               # "h264" or "hevc"
    crf: int = 18
    preset: str = "medium"
    deinterlace: str = "double"       # "double" (50/60fps), "single" (25/30fps), "off"
    jobs: int = 3
    min_age_seconds: float = 30.0


@dataclass
class WorkItem:
    item_id: str
    kind: str                         # "video" or "photo"
    cd_name: str
    label: str
    input_args: list[str]
    output_path: Path
    src_path: Path | None = None
    dvd_vts_dir: Path | None = None
    dvd_title: int | None = None
    estimated_duration: float = 0.0


@dataclass
class DiscScanSummary:
    cd_name: str
    busy: bool
    busy_reason: str = ""
    dvd_titles: int = 0
    loose_videos: int = 0
    photos: int = 0
    zero_byte_files: list[str] = field(default_factory=list)


@dataclass
class ScanResult:
    discs: list[DiscScanSummary]
    items: list[WorkItem]
    findings: list["TaskResult"]


@dataclass
class TaskResult:
    cd_name: str
    item: str
    status: str                       # "OK", "SKIP", "WARN", "ERROR", "CANCELED"
    detail: str = ""
    warnings: list[str] = field(default_factory=list)
    output_path: Path | None = None


@dataclass
class ProgressEvent:
    item_id: str
    cd_name: str
    label: str
    output_name: str
    state: str                        # "queued", "running", "done", "skip", "warn", "error", "canceled"
    fraction: float = 0.0             # 0.0 .. 1.0
    speed: str = ""
    detail: str = ""


EventCallback = Callable[[ProgressEvent], None]
LogCallback = Callable[[str], None]


def _creation_flags() -> int:
    return getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


def find_tool(name: str) -> str:
    found = shutil.which(name)
    if found:
        return found
    if os.name == "nt":
        winget_glob = Path.home() / "AppData/Local/Microsoft/WinGet/Packages"
        if winget_glob.is_dir():
            for match in winget_glob.rglob(f"{name}.exe"):
                return str(match)
    raise RuntimeError(f"Required tool '{name}' was not found on PATH.")


def check_tools() -> tuple[bool, str]:
    try:
        ffmpeg = find_tool("ffmpeg")
        ffprobe = find_tool("ffprobe")
        res = run_cmd([ffmpeg, "-version"])
        first_line = res.stdout.splitlines()[0] if res.stdout else ffmpeg
        return True, f"{first_line} | ffprobe ready"
    except Exception as exc:
        return False, str(exc)


def run_cmd(cmd: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=_creation_flags(),
    )


def ffprobe_json(ffprobe: str, input_args: list[str]) -> dict | None:
    cmd = [
        ffprobe, "-v", "error",
        *input_args,
        "-show_entries",
        "format=duration,size:stream=index,codec_type,codec_name,width,height,"
        "sample_aspect_ratio,display_aspect_ratio,field_order,r_frame_rate,avg_frame_rate,channels",
        "-of", "json",
    ]
    res = run_cmd(cmd)
    if res.returncode != 0 or not res.stdout.strip():
        return None
    cleaned_lines = [
        line for line in res.stdout.splitlines()
        if not line.lstrip().startswith(("libdvdread:", "libdvdnav:"))
    ]
    cleaned = "\n".join(cleaned_lines)
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start == -1 or end == -1 or end <= start:
        return None
    try:
        return json.loads(cleaned[start:end + 1])
    except json.JSONDecodeError:
        return None


def parse_ratio(ratio_str: str | None) -> float | None:
    if not ratio_str or ratio_str in ("0:1", "0/0", "N/A"):
        return None
    sep = ":" if ":" in ratio_str else "/" if "/" in ratio_str else None
    if not sep:
        return None
    try:
        num, den = ratio_str.split(sep, 1)
        n, d = float(num), float(den)
        if n > 0 and d > 0:
            return n / d
    except ValueError:
        return None
    return None


def make_even(value: int) -> int:
    return value + (value % 2)


def compute_square_dimensions(video_stream: dict) -> tuple[int, int] | None:
    w = int(video_stream.get("width") or 0)
    h = int(video_stream.get("height") or 0)
    if w <= 0 or h <= 0:
        return None

    sar = parse_ratio(video_stream.get("sample_aspect_ratio"))
    dar = parse_ratio(video_stream.get("display_aspect_ratio"))

    target_w, target_h = w, h
    if sar and abs(sar - 1.0) > 0.01:
        target_w = make_even(round(w * sar))
    elif dar and abs((w / h) - dar) > 0.02:
        target_w = make_even(round(h * dar))

    target_w = make_even(target_w)
    target_h = make_even(target_h)
    if target_w == w and target_h == h and (not sar or abs(sar - 1.0) <= 0.01):
        return None
    return target_w, target_h


def detect_interlaced(ffmpeg: str, input_args: list[str], video_stream: dict, duration: float) -> bool:
    field_order = (video_stream.get("field_order") or "").lower()
    if field_order in {"tt", "bb", "tb", "bt"}:
        return True

    seek_sec = min(15.0, max(0.0, duration * 0.1)) if duration > 5 else 0.0
    cmd = [
        ffmpeg, "-hide_banner", "-nostats",
        *input_args,
        "-ss", f"{seek_sec:.2f}",
        "-t", "4",
        "-vf", "idet",
        "-an", "-f", "null", "-",
    ]
    res = run_cmd(cmd)
    output = (res.stdout or "") + "\n" + (res.stderr or "")
    m = re.findall(r"Multi frame detection:\s*TFF:\s*(\d+)\s*BFF:\s*(\d+)\s*Progressive:\s*(\d+)", output)
    if m:
        tff, bff, prog = (int(x) for x in m[-1])
        return (tff + bff) > prog
    return False


def build_video_filter(
    interlaced: bool,
    deinterlace: str,
    square_dims: tuple[int, int] | None,
    force_fps: str | None = None,
) -> str:
    filters: list[str] = []
    if interlaced and deinterlace != "off":
        mode = "send_field" if deinterlace == "double" else "send_frame"
        filters.append(f"bwdif=mode={mode}:parity=auto:deint=all")
    elif force_fps:
        filters.append(f"fps={force_fps}")
    if square_dims:
        tw, th = square_dims
        filters.append(f"scale={tw}:{th}:flags=lanczos,setsar=1")
    else:
        filters.append("setsar=1")
    return ",".join(filters)


def find_first_mpeg_pack(path: Path) -> int | None:
    """Scan a binary/MPEG file for the first MPEG-PS pack header (00 00 01 ba)."""
    with open(path, "rb") as f:
        offset = 0
        overlap = b""
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                return None
            buf = overlap + chunk
            idx = buf.find(b"\x00\x00\x01\xba")
            if idx != -1:
                return max(0, offset - len(overlap) + idx)
            offset += len(chunk)
            overlap = buf[-3:]


def get_mp4_duration(ffprobe: str, path: Path) -> float | None:
    if not path.is_file() or path.stat().st_size < 1024:
        return None
    info = ffprobe_json(ffprobe, ["-i", str(path)])
    if not info:
        return None
    streams = info.get("streams", [])
    if not any(s.get("codec_type") == "video" for s in streams):
        return None
    return float(info.get("format", {}).get("duration") or 0.0)


def filter_ffmpeg_warnings(stderr_text: str) -> list[str]:
    warnings: list[str] = []
    seen: set[str] = set()
    for raw in stderr_text.splitlines():
        line = raw.strip()
        if not line or line.startswith(HARMLESS_LOG_PREFIXES):
            continue
        if line not in seen:
            seen.add(line)
            warnings.append(line)
    return warnings


def folder_is_busy(folder: Path, min_age_seconds: float) -> tuple[bool, str]:
    now = time.time()
    for root, _, files in os.walk(folder):
        for fname in files:
            fpath = Path(root) / fname
            try:
                st = fpath.stat()
            except OSError as exc:
                return True, f"inaccessible file ({fpath.name}: {exc})"
            age = now - st.st_mtime
            if age < min_age_seconds:
                return True, f"{fpath.name} modified {age:.0f}s ago"
            try:
                with open(fpath, "rb"):
                    pass
            except OSError as exc:
                return True, f"{fpath.name} is locked ({exc})"
    return False, ""


def enumerate_dvd_titles(ffprobe: str, video_ts_dir: Path) -> list[tuple[int, float]]:
    titles: list[tuple[int, float]] = []
    for t in range(1, 100):
        info = ffprobe_json(ffprobe, ["-f", "dvdvideo", "-title", str(t), "-i", str(video_ts_dir)])
        if not info or not any(s.get("codec_type") == "video" for s in info.get("streams", [])):
            break
        dur = float(info.get("format", {}).get("duration") or 0.0)
        titles.append((t, dur))
    return titles


def find_pack_aligned_offset(vob_path: Path, raw_offset: int) -> int:
    search_start = max(0, raw_offset - 65536)
    with open(vob_path, "rb") as f:
        f.seek(search_start)
        buf = f.read(raw_offset - search_start + 16)
    idx = buf.rfind(b"\x00\x00\x01\xba")
    if idx != -1:
        return search_start + idx
    return max(0, (raw_offset // 2048) * 2048)


def build_vob_subfile_input(vob_files: list[Path], start_global: int, end_global: int | None) -> str:
    parts: list[str] = []
    cursor = 0
    for vob in vob_files:
        size = vob.stat().st_size
        v_start = cursor
        v_end = cursor + size
        cursor = v_end

        if v_end <= start_global:
            continue
        if end_global is not None and v_start >= end_global:
            break

        local_start = max(0, start_global - v_start)
        if local_start > 0:
            local_start = find_pack_aligned_offset(vob, local_start)
        local_end = min(size, end_global - v_start) if end_global is not None else size

        if local_start == 0 and local_end == size:
            parts.append(str(vob))
        else:
            parts.append(f"subfile,,start,{local_start},end,{local_end},,{':'}{vob}")

    if len(parts) == 1:
        return parts[0]
    return "concat:" + "|".join(parts)


def scan_vob_segments(ffprobe: str, vob_files: list[Path]) -> list[tuple[int, int, float, float]]:
    concat_spec = "concat:" + "|".join(str(v) for v in vob_files)
    res = run_cmd([
        ffprobe, "-v", "error",
        "-show_entries", "packet=pts_time,pos",
        "-select_streams", "v:0",
        "-of", "compact=p=0",
        concat_spec,
    ])
    if res.returncode != 0 or not res.stdout.strip():
        return []

    total_bytes = sum(v.stat().st_size for v in vob_files)
    segments: list[tuple[int, int, float, float]] = []
    seg_start_byte = 0
    seg_start_pts: float | None = None
    prev_pts: float | None = None
    prev_pos = 0

    for line in res.stdout.splitlines():
        d = dict(kv.split("=", 1) for kv in line.split("|") if "=" in kv)
        pts_s = d.get("pts_time", "N/A")
        if pts_s == "N/A":
            continue
        pts = float(pts_s)
        pos_s = d.get("pos", "N/A")
        pos = int(pos_s) if pos_s != "N/A" else prev_pos

        if seg_start_pts is None:
            seg_start_pts = pts
            seg_start_byte = max(0, pos - 14)
        elif prev_pts is not None and abs(pts - prev_pts) > 2.0:
            segments.append((seg_start_byte, max(seg_start_byte, pos - 14), seg_start_pts, prev_pts))
            seg_start_pts = pts
            seg_start_byte = max(0, pos - 14)

        prev_pts = pts
        prev_pos = pos

    if seg_start_pts is not None and prev_pts is not None:
        segments.append((seg_start_byte, total_bytes, seg_start_pts, prev_pts))
    return segments


def scan_workspace(
    config: ConversionConfig,
    log_cb: LogCallback | None = None,
) -> ScanResult:
    ffprobe = find_tool("ffprobe")
    root = config.root_dir.resolve()
    out_root = (config.out_dir or (root / "Converted")).resolve()

    if not root.is_dir():
        raise FileNotFoundError(f"Source folder not found: {root}")

    cd_dirs = sorted(
        [p for p in root.iterdir() if p.is_dir() and p.name not in IGNORED_TOP_DIRS and not p.name.startswith(".")],
        key=lambda p: p.name.lower(),
    )

    discs: list[DiscScanSummary] = []
    all_items: list[WorkItem] = []
    findings: list[TaskResult] = []
    item_counter = 0

    def next_id() -> str:
        nonlocal item_counter
        item_counter += 1
        return f"task-{item_counter}"

    for cd_dir in cd_dirs:
        if log_cb:
            log_cb(f"Scanning {cd_dir.name}...")
        busy, reason = folder_is_busy(cd_dir, config.min_age_seconds)
        if busy:
            summary = DiscScanSummary(cd_name=cd_dir.name, busy=True, busy_reason=reason)
            discs.append(summary)
            findings.append(TaskResult(cd_dir.name, cd_dir.name, "SKIP", f"copy in progress: {reason}"))
            if log_cb:
                log_cb(f"  [SKIP] {cd_dir.name} still copying ({reason})")
            continue

        summary = DiscScanSummary(cd_name=cd_dir.name, busy=False)
        handled_video_ts_dirs: set[Path] = set()

        for r_dir, _, files in os.walk(cd_dir):
            for fname in files:
                fpath = Path(r_dir) / fname
                if fpath.suffix.lower() not in IGNORED_EXTENSIONS and fpath.stat().st_size == 0:
                    rel_p = str(fpath.relative_to(cd_dir))
                    summary.zero_byte_files.append(rel_p)
                    findings.append(TaskResult(cd_dir.name, rel_p, "WARN", "0-byte source file"))

        video_ts_dirs = sorted(
            {p for p in cd_dir.rglob("VIDEO_TS") if p.is_dir() and any(p.glob("*.IFO"))}
        )
        if not video_ts_dirs and any(cd_dir.glob("*.IFO")) and any(cd_dir.glob("*.VOB")):
            video_ts_dirs = [cd_dir]

        for vts_dir in video_ts_dirs:
            handled_video_ts_dirs.add(vts_dir.resolve())
            rel = vts_dir.parent.relative_to(cd_dir) if vts_dir != cd_dir else Path(".")
            base_out_dir = out_root / cd_dir.name / rel
            prefix = cd_dir.name if rel == Path(".") else f"{cd_dir.name}_{'_'.join(rel.parts)}"

            titles = enumerate_dvd_titles(ffprobe, vts_dir)
            valid_titles = [(t, dur) for t, dur in titles if dur >= 1.0]
            if not valid_titles:
                findings.append(TaskResult(cd_dir.name, str(vts_dir.relative_to(cd_dir)), "ERROR", "no readable DVD titles"))
                continue

            for idx, (t, dur) in enumerate(valid_titles, start=1):
                suffix = f"_part{idx}" if len(valid_titles) > 1 else ""
                out_file = base_out_dir / f"{prefix}{suffix}.mp4"
                summary.dvd_titles += 1
                all_items.append(
                    WorkItem(
                        item_id=next_id(),
                        kind="video",
                        cd_name=cd_dir.name,
                        label=f"{cd_dir.name} title {t}",
                        input_args=["-f", "dvdvideo", "-title", str(t), "-i", str(vts_dir)],
                        output_path=out_file,
                        dvd_vts_dir=vts_dir,
                        dvd_title=t,
                        estimated_duration=dur,
                    )
                )

        for r_dir, _, files in os.walk(cd_dir):
            root_path = Path(r_dir)
            in_handled_vts = root_path.resolve() in handled_video_ts_dirs
            for fname in sorted(files):
                src = root_path / fname
                ext = src.suffix.lower()
                if ext in IGNORED_EXTENSIONS:
                    continue
                if in_handled_vts and ext == ".vob":
                    continue

                rel_parent = root_path.relative_to(cd_dir)
                parent_parts_upper = {part.upper() for part in rel_parent.parts}
                if ext in VIDEO_EXTENSIONS:
                    if ext == ".dat" and (
                        parent_parts_upper & VCD_METADATA_DIRS
                        or fname.upper() == "SCANDATA.DAT"
                        or ("SEGMENT" in parent_parts_upper and src.stat().st_size < 1024 * 1024)
                    ):
                        continue
                    if rel_parent.name.upper() == "MPEGAV":
                        out_dir = out_root / cd_dir.name / rel_parent.parent
                    else:
                        out_dir = out_root / cd_dir.name / rel_parent
                    out_file = out_dir / f"{src.stem}.mp4"
                    summary.loose_videos += 1
                    input_args = (
                        ["-fflags", "+genpts+discardcorrupt", "-i", str(src)]
                        if ext in {".dat", ".mpg", ".mpeg", ".vob"}
                        else ["-i", str(src)]
                    )
                    all_items.append(
                        WorkItem(
                            item_id=next_id(),
                            kind="video",
                            cd_name=cd_dir.name,
                            label=str(src.relative_to(cd_dir)),
                            input_args=input_args,
                            output_path=out_file,
                            src_path=src,
                        )
                    )
                elif ext in PHOTO_COPY_EXTENSIONS or ext in PHOTO_CONVERT_EXTENSIONS:
                    if rel_parent.parts and rel_parent.parts[0].lower() == "photos":
                        out_file = out_root / cd_dir.name / rel_parent / src.name
                    else:
                        out_file = out_root / cd_dir.name / "Photos" / rel_parent / src.name
                    summary.photos += 1
                    all_items.append(
                        WorkItem(
                            item_id=next_id(),
                            kind="photo",
                            cd_name=cd_dir.name,
                            label=str(src.relative_to(cd_dir)),
                            input_args=[],
                            output_path=out_file,
                            src_path=src,
                        )
                    )

        discs.append(summary)

    return ScanResult(discs=discs, items=all_items, findings=findings)


def _run_ffmpeg_with_progress(
    cmd: list[str],
    src_duration: float,
    cancel_event: threading.Event,
    on_progress: Callable[[float, str], None],
) -> tuple[int, str]:
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=_creation_flags(),
    )

    stderr_lines: list[str] = []

    def drain_stderr() -> None:
        assert proc.stderr is not None
        for line in proc.stderr:
            stderr_lines.append(line)

    err_thread = threading.Thread(target=drain_stderr, daemon=True)
    err_thread.start()

    speed_str = ""
    last_emit = 0.0
    assert proc.stdout is not None
    try:
        for raw in proc.stdout:
            if cancel_event.is_set():
                proc.terminate()
                break
            line = raw.strip()
            if "=" not in line:
                continue
            key, val = line.split("=", 1)
            if key == "speed":
                speed_str = val.strip()
            elif key == "out_time_us" and src_duration > 0:
                try:
                    sec = int(val) / 1_000_000.0
                    frac = max(0.0, min(0.99, sec / src_duration))
                    now = time.monotonic()
                    if now - last_emit >= 0.25:
                        on_progress(frac, speed_str)
                        last_emit = now
                except ValueError:
                    pass
            elif key == "progress" and val == "end":
                on_progress(1.0, speed_str)
    finally:
        if cancel_event.is_set() and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
        else:
            proc.wait()
        err_thread.join(timeout=2)

    return proc.returncode or 0, "".join(stderr_lines)


def _recover_dvd_tail(
    ffmpeg: str,
    ffprobe: str,
    item: WorkItem,
    partial_dur: float,
    src_duration: float,
    config: ConversionConfig,
    threads_per_job: int,
    cancel_event: threading.Event,
    log_cb: LogCallback | None,
    event_cb: EventCallback | None,
) -> list[TaskResult]:
    assert item.dvd_vts_dir is not None
    rec_base = item.output_path.with_name(f"{item.output_path.stem}_recovered.mp4")
    existing_rec = sorted(item.output_path.parent.glob(f"{item.output_path.stem}_recovered*.mp4"))
    valid_existing = [p for p in existing_rec if (get_mp4_duration(ffprobe, p) or 0.0) >= 0.5]
    if valid_existing:
        out: list[TaskResult] = []
        for p in valid_existing:
            d = get_mp4_duration(ffprobe, p) or 0.0
            if log_cb:
                log_cb(f"  [SKIP] Already recovered: {p.name} ({d/60:.1f} min)")
            out.append(TaskResult(item.cd_name, p.name, "SKIP", f"already recovered ({d:.1f}s)", output_path=p))
        return out

    vts_groups: dict[str, list[Path]] = {}
    for p in sorted(item.dvd_vts_dir.glob("VTS_*_[1-9].VOB")):
        if p.is_file() and p.stat().st_size > 0:
            vts_groups.setdefault(p.name[:6], []).append(p)
    if not vts_groups:
        return []

    if log_cb:
        log_cb(f"  [RECOVER] Scanning raw VOBs for remaining footage after {partial_dur:.1f}s in {item.label}...")
    vob_files: list[Path] = []
    segments: list[tuple[int, int, float, float]] = []
    match_idx = None
    for _key, group_vobs in sorted(vts_groups.items()):
        cand_segs = scan_vob_segments(ffprobe, group_vobs)
        for idx, (_sb, _eb, s_pts, e_pts) in enumerate(cand_segs):
            seg_dur = e_pts - s_pts
            if abs(seg_dur - partial_dur) <= max(10.0, partial_dur * 0.03):
                vob_files = group_vobs
                segments = cand_segs
                match_idx = idx
                break
        if match_idx is not None:
            break

    if match_idx is None:
        return []

    tail_segments: list[tuple[int, int, float, float]] = []
    prev_end_pts = segments[match_idx][3]
    recovered_dur = 0.0
    for sb, eb, s_pts, e_pts in segments[match_idx + 1:]:
        seg_dur = e_pts - s_pts
        if seg_dur < 2.0:
            continue
        if s_pts < prev_end_pts - 2.0 and s_pts < 5.0:
            break
        tail_segments.append((sb, eb, s_pts, e_pts))
        prev_end_pts = e_pts
        recovered_dur += seg_dur
        if partial_dur + recovered_dur >= src_duration - 5.0:
            break

    if not tail_segments:
        return []

    results: list[TaskResult] = []
    for idx, (sb, eb, s_pts, e_pts) in enumerate(tail_segments, start=1):
        if cancel_event.is_set():
            break
        out_path = rec_base if len(tail_segments) == 1 else item.output_path.with_name(f"{item.output_path.stem}_recovered{idx}.mp4")
        concat_input = build_vob_subfile_input(vob_files, sb, eb)
        rec_item = WorkItem(
            item_id=f"{item.item_id}-rec{idx}",
            kind="video",
            cd_name=item.cd_name,
            label=f"{item.label} (raw VOB recovery {idx})",
            input_args=["-fflags", "+genpts", "-i", concat_input],
            output_path=out_path,
            estimated_duration=max(0.0, e_pts - s_pts),
        )
        results.extend(
            process_video_item(ffmpeg, ffprobe, rec_item, config, threads_per_job, cancel_event, log_cb, event_cb)
        )
    return results


def process_video_item(
    ffmpeg: str,
    ffprobe: str,
    item: WorkItem,
    config: ConversionConfig,
    threads_per_job: int,
    cancel_event: threading.Event,
    log_cb: LogCallback | None,
    event_cb: EventCallback | None,
) -> list[TaskResult]:
    def emit(state: str, frac: float = 0.0, speed: str = "", detail: str = "") -> None:
        if event_cb:
            event_cb(ProgressEvent(item.item_id, item.cd_name, item.label, item.output_path.name, state, frac, speed, detail))

    if cancel_event.is_set():
        emit("canceled", 0.0, detail="Canceled")
        return [TaskResult(item.cd_name, item.output_path.name, "CANCELED", "canceled before start")]

    existing_dur = get_mp4_duration(ffprobe, item.output_path)
    if existing_dur is not None and existing_dur >= 0.5:
        if log_cb:
            log_cb(f"  [SKIP] Already converted: {item.output_path.name} ({existing_dur/60:.1f} min)")
        emit("skip", 1.0, detail=f"Already exists ({existing_dur/60:.1f} min)")
        results = [TaskResult(item.cd_name, item.output_path.name, "SKIP", f"already exists ({existing_dur:.1f}s)", output_path=item.output_path)]
        if item.dvd_vts_dir is not None:
            info = ffprobe_json(ffprobe, item.input_args)
            src_dur = float((info or {}).get("format", {}).get("duration") or 0.0)
            if src_dur > 0 and existing_dur < src_dur - max(3.0, src_dur * 0.02):
                results.extend(_recover_dvd_tail(ffmpeg, ffprobe, item, existing_dur, src_dur, config, threads_per_job, cancel_event, log_cb, event_cb))
        return results

    extra_warnings: list[str] = []
    active_input_args = list(item.input_args)
    info = ffprobe_json(ffprobe, active_input_args)
    if not info and item.src_path is not None and item.src_path.suffix.lower() in {".dat", ".mpg", ".mpeg", ".vob"}:
        if item.src_path.stat().st_size >= 65536:
            first_pack = find_first_mpeg_pack(item.src_path)
            if first_pack is None:
                msg = "corrupt/empty file (0 valid MPEG packs found)"
                if log_cb:
                    log_cb(f"  [ERROR] {item.label}: {msg}")
                emit("error", 0.0, detail="Empty/zeroed file")
                return [TaskResult(item.cd_name, item.label, "ERROR", msg)]
            if first_pack > 0:
                skipped_mb = first_pack / (1024 * 1024)
                active_input_args = [
                    "-fflags", "+genpts+discardcorrupt",
                    "-f", "mpeg",
                    "-i", f"subfile,,start,{first_pack},,{':'}{item.src_path}",
                ]
                info = ffprobe_json(ffprobe, active_input_args)
                if info:
                    msg = f"skipped {skipped_mb:.1f} MB damaged/zeroed prefix"
                    extra_warnings.append(msg)
                    if log_cb:
                        log_cb(f"  [RECOVER] {item.label}: {msg}")

    if not info:
        if log_cb:
            log_cb(f"  [ERROR] Unreadable or corrupt video source: {item.label}")
        emit("error", 0.0, detail="Unreadable source")
        return [TaskResult(item.cd_name, item.label, "ERROR", "ffprobe failed on source")]

    streams = info.get("streams", [])
    video_streams = [s for s in streams if s.get("codec_type") == "video"]
    audio_streams = [s for s in streams if s.get("codec_type") == "audio"]
    if not video_streams:
        if log_cb:
            log_cb(f"  [ERROR] No video stream in {item.label}")
        emit("error", 0.0, detail="No video stream")
        return [TaskResult(item.cd_name, item.label, "ERROR", "no video stream")]

    vstream = video_streams[0]
    src_duration = float(info.get("format", {}).get("duration") or 0.0)
    src_size = item.src_path.stat().st_size if (item.src_path and item.src_path.is_file()) else 0
    if (0.0 < src_duration < 1.0) or (src_duration == 0.0 and item.src_path is not None and src_size < 1024 * 1024):
        if log_cb:
            log_cb(f"  [SKIP] Ignoring tiny/menu clip ({src_duration:.1f}s): {item.label}")
        emit("skip", 1.0, detail="Short menu clip")
        return [TaskResult(item.cd_name, item.label, "SKIP", f"short clip {src_duration:.1f}s")]

    interlaced = detect_interlaced(ffmpeg, active_input_args, vstream, src_duration)
    square_dims = compute_square_dimensions(vstream)
    force_fps = None
    if not interlaced and vstream.get("codec_name") == "mpeg1video":
        r_fps = parse_ratio(vstream.get("r_frame_rate"))
        a_fps = parse_ratio(vstream.get("avg_frame_rate"))
        if r_fps and a_fps and r_fps > 40.0 and 23.0 <= a_fps <= 31.0:
            force_fps = "25" if abs(a_fps - 25.0) < 1.0 else "30000/1001"
    vf = build_video_filter(interlaced, config.deinterlace, square_dims, force_fps=force_fps)

    item.output_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = item.output_path.with_suffix(".tmp.mp4")
    if tmp_path.exists():
        tmp_path.unlink()

    vcodec = "libx265" if config.codec == "hevc" else "libx264"
    filter_threads = max(2, min(4, threads_per_job))
    cmd = [
        ffmpeg, "-y", "-hide_banner", "-loglevel", "warning",
        "-progress", "pipe:1", "-nostats",
        "-threads", str(threads_per_job),
        *active_input_args,
        "-map", "0:v:0",
    ]
    if audio_streams:
        cmd += ["-map", "0:a:0"]
    cmd += [
        "-filter_threads", str(filter_threads),
        "-vf", vf,
        "-c:v", vcodec,
        "-preset", config.preset,
        "-crf", str(config.crf),
        "-pix_fmt", "yuv420p",
        "-threads", str(threads_per_job),
    ]
    if vcodec == "libx264":
        cmd += ["-profile:v", "high", "-level", "4.1"]
    if audio_streams:
        cmd += ["-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2"]
    else:
        cmd += ["-an"]

    cmd += ["-movflags", "+faststart", str(tmp_path)]

    mode_desc = f"{'50/60fps' if config.deinterlace == 'double' else '25/30fps'} deinterlaced" if (interlaced and config.deinterlace != "off") else "progressive"
    res_desc = f"{square_dims[0]}x{square_dims[1]}" if square_dims else f"{vstream.get('width')}x{vstream.get('height')}"
    if log_cb:
        log_cb(f"  [START] {item.label} -> {item.output_path.name} ({src_duration/60:.1f} min, {res_desc}, {mode_desc})")
    emit("running", 0.0, detail=f"{src_duration/60:.1f} min • {res_desc}")

    t0 = time.time()
    rc, stderr_out = _run_ffmpeg_with_progress(
        cmd,
        src_duration,
        cancel_event,
        lambda frac, spd: emit("running", frac, spd, f"{frac*100:.0f}% ({spd or '...'})"),
    )
    elapsed = time.time() - t0
    warnings = extra_warnings + filter_ffmpeg_warnings(stderr_out)

    if cancel_event.is_set():
        if tmp_path.exists():
            tmp_path.unlink()
        if log_cb:
            log_cb(f"  [CANCELED] {item.output_path.name}")
        emit("canceled", 0.0, detail="Canceled")
        return [TaskResult(item.cd_name, item.output_path.name, "CANCELED", "canceled by user")]

    out_dur = get_mp4_duration(ffprobe, tmp_path)
    if rc != 0 or out_dur is None or out_dur < 0.5:
        if log_cb:
            log_cb(f"  [ERROR] Failed converting {item.label} (exit {rc}).")
        if tmp_path.exists():
            tmp_path.unlink()
        emit("error", 0.0, detail=f"Failed (exit {rc})")
        return [TaskResult(item.cd_name, item.output_path.name, "ERROR", f"ffmpeg exit {rc}", warnings)]

    tmp_path.replace(item.output_path)
    size_mb = item.output_path.stat().st_size / (1024 * 1024)
    if src_duration > 0.0:
        dur_diff = abs(out_dur - src_duration)
        dur_tol = max(3.0, src_duration * 0.02)

        if dur_diff > dur_tol:
            msg = f"duration mismatch: source={src_duration:.1f}s vs output={out_dur:.1f}s"
            warnings.insert(0, msg)
            if log_cb:
                log_cb(f"  [WARN] {item.output_path.name} ({size_mb:.1f} MB in {elapsed:.1f}s) - {msg}")
            emit("warn", 1.0, detail=f"{size_mb:.1f} MB • Duration mismatch")
            results = [TaskResult(item.cd_name, item.output_path.name, "WARN", f"{size_mb:.1f} MB, {out_dur:.1f}s", warnings, output_path=item.output_path)]
            if item.dvd_vts_dir is not None and out_dur < src_duration - dur_tol:
                results.extend(_recover_dvd_tail(ffmpeg, ffprobe, item, out_dur, src_duration, config, threads_per_job, cancel_event, log_cb, event_cb))
            return results

    if warnings:
        if log_cb:
            log_cb(f"  [WARN] {item.output_path.name} ({size_mb:.1f} MB in {elapsed:.1f}s) - {len(warnings)} warning(s)")
        emit("warn", 1.0, detail=f"{size_mb:.1f} MB • {len(warnings)} warning(s)")
        return [TaskResult(item.cd_name, item.output_path.name, "WARN", f"{size_mb:.1f} MB, {out_dur:.1f}s", warnings, output_path=item.output_path)]

    speed = src_duration / elapsed if elapsed > 0 else 0.0
    if log_cb:
        log_cb(f"  [DONE] {item.output_path.name} ({size_mb:.1f} MB, {out_dur/60:.1f} min in {elapsed:.1f}s, {speed:.1f}x)")
    emit("done", 1.0, f"{speed:.1f}x", f"{size_mb:.1f} MB • {out_dur/60:.1f} min")
    return [TaskResult(item.cd_name, item.output_path.name, "OK", f"{size_mb:.1f} MB, {out_dur:.1f}s", output_path=item.output_path)]


def verify_image_decode(ffmpeg: str, img_path: Path) -> list[str]:
    if img_path.stat().st_size == 0:
        return ["0-byte image file"]
    res = run_cmd([ffmpeg, "-v", "error", "-i", str(img_path), "-f", "null", "-"])
    errs = filter_ffmpeg_warnings(res.stderr or "")
    if res.returncode != 0 and not errs:
        errs.append(f"image decode failed (exit {res.returncode})")
    return errs


def process_photo_item(
    ffmpeg: str,
    item: WorkItem,
    cancel_event: threading.Event,
    log_cb: LogCallback | None,
    event_cb: EventCallback | None,
) -> TaskResult:
    assert item.src_path is not None
    src = item.src_path
    ext = src.suffix.lower()

    def emit(state: str, frac: float = 0.0, detail: str = "") -> None:
        if event_cb:
            event_cb(ProgressEvent(item.item_id, item.cd_name, item.label, item.output_path.name, state, frac, detail=detail))

    if cancel_event.is_set():
        emit("canceled", 0.0, "Canceled")
        return TaskResult(item.cd_name, item.output_path.name, "CANCELED", "canceled before start")

    if ext in PHOTO_COPY_EXTENSIONS:
        dst = item.output_path
        dst.parent.mkdir(parents=True, exist_ok=True)
        if dst.exists() and dst.stat().st_size == src.stat().st_size and src.stat().st_size > 0:
            emit("skip", 1.0, "Already exists")
            return TaskResult(item.cd_name, dst.name, "SKIP", "already exists", output_path=dst)
        if src.stat().st_size == 0:
            if log_cb:
                log_cb(f"  [ERROR] Corrupt 0-byte photo: {item.label}")
            emit("error", 0.0, "0-byte file")
            return TaskResult(item.cd_name, item.label, "ERROR", "0-byte file", ["0-byte image file"])
        errs = verify_image_decode(ffmpeg, src)
        shutil.copy2(src, dst)
        if errs:
            if log_cb:
                log_cb(f"  [WARN] Photo copied with decode warnings: {dst.name}")
            emit("warn", 1.0, "Decode warnings")
            return TaskResult(item.cd_name, dst.name, "WARN", "copied with warnings", errs, output_path=dst)
        if log_cb:
            log_cb(f"  [PHOTO] Copied {src.name} -> {dst.name}")
        emit("done", 1.0, "Copied")
        return TaskResult(item.cd_name, dst.name, "OK", "copied", output_path=dst)

    if ext in PHOTO_CONVERT_EXTENSIONS:
        jpg_dst = item.output_path.with_suffix(".jpg")
        if jpg_dst.exists() and jpg_dst.stat().st_size > 0:
            emit("skip", 1.0, "Already exists")
            return TaskResult(item.cd_name, jpg_dst.name, "SKIP", "already exists", output_path=jpg_dst)
        if src.stat().st_size == 0:
            if log_cb:
                log_cb(f"  [ERROR] Corrupt 0-byte photo: {item.label}")
            emit("error", 0.0, "0-byte file")
            return TaskResult(item.cd_name, item.label, "ERROR", "0-byte file")
        jpg_dst.parent.mkdir(parents=True, exist_ok=True)
        tmp_jpg = jpg_dst.with_suffix(".tmp.jpg")
        res = run_cmd([ffmpeg, "-y", "-hide_banner", "-loglevel", "warning", "-i", str(src), "-frames:v", "1", "-update", "1", "-q:v", "2", str(tmp_jpg)])
        warnings = filter_ffmpeg_warnings(res.stderr or "")
        if res.returncode == 0 and tmp_jpg.is_file() and tmp_jpg.stat().st_size > 0:
            tmp_jpg.replace(jpg_dst)
            st = src.stat()
            os.utime(jpg_dst, (st.st_atime, st.st_mtime))
            status = "WARN" if warnings else "OK"
            if log_cb:
                log_cb(f"  [PHOTO] Converted {src.name} -> {jpg_dst.name}")
            emit("warn" if warnings else "done", 1.0, "Converted to JPG")
            return TaskResult(item.cd_name, jpg_dst.name, status, "converted to jpg", warnings, output_path=jpg_dst)
        if tmp_jpg.exists():
            tmp_jpg.unlink()
        if log_cb:
            log_cb(f"  [ERROR] Failed converting photo {item.label}")
        emit("error", 0.0, "Conversion failed")
        return TaskResult(item.cd_name, item.label, "ERROR", "image conversion failed", warnings)

    return TaskResult(item.cd_name, item.label, "SKIP", "unsupported")


def write_report(out_root: Path, results: list[TaskResult]) -> Path:
    out_root.mkdir(parents=True, exist_ok=True)
    report_path = out_root / "conversion_report.txt"
    lines = [
        f"DiscVault Conversion Report - {dt.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        "=" * 72,
    ]
    for r in results:
        lines.append(f"[{r.status}] {r.cd_name} | {r.item} | {r.detail}")
        for w in r.warnings[:20]:
            lines.append(f"    ! {w}")
        if len(r.warnings) > 20:
            lines.append(f"    ! ... and {len(r.warnings) - 20} more warning(s)")
    report_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return report_path


def run_conversion(
    config: ConversionConfig,
    scan: ScanResult | None = None,
    cancel_event: threading.Event | None = None,
    log_cb: LogCallback | None = None,
    event_cb: EventCallback | None = None,
) -> tuple[list[TaskResult], Path]:
    ffmpeg = find_tool("ffmpeg")
    ffprobe = find_tool("ffprobe")
    cancel = cancel_event or threading.Event()
    root = config.root_dir.resolve()
    out_root = (config.out_dir or (root / "Converted")).resolve()

    if scan is None:
        scan = scan_workspace(config, log_cb=log_cb)

    all_items = scan.items
    results = list(scan.findings)

    for item in all_items:
        if event_cb:
            event_cb(ProgressEvent(item.item_id, item.cd_name, item.label, item.output_path.name, "queued", 0.0, detail="Queued"))

    jobs = max(1, config.jobs)
    cpu_count = os.cpu_count() or 8
    threads_per_job = max(2, cpu_count // jobs)
    if log_cb:
        log_cb(f"\nRunning {len(all_items)} task(s) across {jobs} worker(s) ({threads_per_job} threads/job)...")

    def run_item(item: WorkItem) -> list[TaskResult]:
        if item.kind == "video":
            return process_video_item(ffmpeg, ffprobe, item, config, threads_per_job, cancel, log_cb, event_cb)
        return [process_photo_item(ffmpeg, item, cancel, log_cb, event_cb)]

    with concurrent.futures.ThreadPoolExecutor(max_workers=jobs) as pool:
        futures = [pool.submit(run_item, item) for item in all_items]
        for fut in concurrent.futures.as_completed(futures):
            results.extend(fut.result())

    results.sort(key=lambda r: (r.cd_name.lower(), r.item.lower()))
    report_path = write_report(out_root, results)
    return results, report_path
