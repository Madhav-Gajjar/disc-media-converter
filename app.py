#!/usr/bin/env python3
"""DiscVault Desktop UI — Modern GUI for converting old CD/DVD/VCD backups & photos."""

from __future__ import annotations

import os
import queue
import subprocess
import sys
import threading
from pathlib import Path
from tkinter import filedialog, messagebox

import customtkinter as ctk

from converter_core import (
    ConversionConfig,
    ProgressEvent,
    ScanResult,
    TaskResult,
    check_tools,
    run_conversion,
    scan_workspace,
)

STATUS_COLORS = {
    "queued": ("#64748B", "#475569"),
    "running": ("#2563EB", "#3B82F6"),
    "done": ("#16A34A", "#22C55E"),
    "skip": ("#0D9488", "#14B8A6"),
    "warn": ("#D97706", "#F59E0B"),
    "error": ("#DC2626", "#EF4444"),
    "canceled": ("#6B7280", "#9CA3AF"),
}


class TaskRow(ctk.CTkFrame):
    """Card representing a single conversion task with live progress bar and status."""

    def __init__(self, master, cd_name: str, label: str, output_name: str) -> None:
        super().__init__(master, corner_radius=8, border_width=1)
        self.grid_columnconfigure(0, weight=1)

        top = ctk.CTkFrame(self, fg_color="transparent")
        top.grid(row=0, column=0, sticky="ew", padx=12, pady=(8, 4))
        top.grid_columnconfigure(1, weight=1)

        self.cd_badge = ctk.CTkLabel(
            top,
            text=cd_name,
            font=ctk.CTkFont(size=11, weight="bold"),
            fg_color=("#E2E8F0", "#1E293B"),
            corner_radius=6,
            padx=8,
            pady=2,
        )
        self.cd_badge.grid(row=0, column=0, padx=(0, 8))

        self.title_lbl = ctk.CTkLabel(
            top,
            text=f"{label}  ->  {output_name}",
            font=ctk.CTkFont(size=12, weight="bold"),
            anchor="w",
        )
        self.title_lbl.grid(row=0, column=1, sticky="ew")

        self.status_badge = ctk.CTkLabel(
            top,
            text="QUEUED",
            font=ctk.CTkFont(size=11, weight="bold"),
            text_color="#FFFFFF",
            fg_color=STATUS_COLORS["queued"],
            corner_radius=6,
            padx=10,
            pady=2,
        )
        self.status_badge.grid(row=0, column=2, padx=(8, 0))

        bottom = ctk.CTkFrame(self, fg_color="transparent")
        bottom.grid(row=1, column=0, sticky="ew", padx=12, pady=(0, 8))
        bottom.grid_columnconfigure(0, weight=1)

        self.progress = ctk.CTkProgressBar(bottom, height=8)
        self.progress.grid(row=0, column=0, sticky="ew", padx=(0, 12))
        self.progress.set(0)

        self.detail_lbl = ctk.CTkLabel(
            bottom,
            text="Waiting...",
            font=ctk.CTkFont(size=11),
            text_color=("gray35", "gray70"),
            width=180,
            anchor="e",
        )
        self.detail_lbl.grid(row=0, column=1)

    def update_state(self, ev: ProgressEvent) -> None:
        self.status_badge.configure(
            text=ev.state.upper(),
            fg_color=STATUS_COLORS.get(ev.state, STATUS_COLORS["queued"]),
        )
        self.progress.set(max(0.0, min(1.0, ev.fraction)))
        if ev.detail:
            self.detail_lbl.configure(text=ev.detail)


class DiscVaultApp(ctk.CTk):
    def __init__(self, initial_dir: Path | None = None) -> None:
        super().__init__()
        ctk.set_appearance_mode("dark")
        ctk.set_default_color_theme("blue")

        self.title("DiscVault — Legacy CD / DVD & Photo Converter")
        self.geometry("1180x760")
        self.minsize(980, 640)

        self.ui_queue: queue.Queue[tuple[str, object]] = queue.Queue()
        self.cancel_event = threading.Event()
        self.is_running = False
        self.last_scan: ScanResult | None = None
        self.last_report_path: Path | None = None
        self.task_rows: dict[str, TaskRow] = {}
        self.task_states: dict[str, str] = {}

        default_src = str(initial_dir) if (initial_dir and initial_dir.is_dir()) else str(Path.home())
        self.src_var = ctk.StringVar(value=default_src)
        self.out_var = ctk.StringVar(value="")
        self.codec_var = ctk.StringVar(value="H.264 MP4 (Universal)")
        self.deint_var = ctk.StringVar(value="Smooth 50/60fps (bwdif)")
        self.preset_var = ctk.StringVar(value="medium")
        self.crf_var = ctk.IntVar(value=18)
        self.jobs_var = ctk.IntVar(value=3)
        self.age_var = ctk.StringVar(value="30s")

        self._build_layout()
        self._check_ffmpeg_badge()
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(100, self._poll_queue)

    def _build_layout(self) -> None:
        self.grid_columnconfigure(1, weight=1)
        self.grid_rowconfigure(1, weight=1)

        # Header
        header = ctk.CTkFrame(self, height=58, corner_radius=0)
        header.grid(row=0, column=0, columnspan=2, sticky="ew")
        header.grid_columnconfigure(1, weight=1)

        title_box = ctk.CTkFrame(header, fg_color="transparent")
        title_box.grid(row=0, column=0, padx=18, pady=10, sticky="w")
        ctk.CTkLabel(
            title_box,
            text="DiscVault",
            font=ctk.CTkFont(size=20, weight="bold"),
        ).pack(side="left")
        ctk.CTkLabel(
            title_box,
            text="  |  CD / DVD / VCD & Photo Modernizer",
            font=ctk.CTkFont(size=13),
            text_color=("gray35", "gray70"),
        ).pack(side="left", padx=(4, 0))

        right_hdr = ctk.CTkFrame(header, fg_color="transparent")
        right_hdr.grid(row=0, column=2, padx=18, pady=10, sticky="e")

        self.tool_badge = ctk.CTkLabel(
            right_hdr,
            text="Checking FFmpeg...",
            font=ctk.CTkFont(size=11, weight="bold"),
            corner_radius=6,
            padx=10,
            pady=4,
        )
        self.tool_badge.pack(side="left", padx=(0, 12))

        self.theme_menu = ctk.CTkOptionMenu(
            right_hdr,
            values=["Dark", "Light", "System"],
            width=100,
            command=lambda val: ctk.set_appearance_mode(val.lower()),
        )
        self.theme_menu.set("Dark")
        self.theme_menu.pack(side="left")

        # Left Sidebar
        sidebar = ctk.CTkScrollableFrame(self, width=320, corner_radius=0)
        sidebar.grid(row=1, column=0, sticky="nsew", padx=(0, 2))
        sidebar.grid_columnconfigure(0, weight=1)

        # Folders card
        fld_card = ctk.CTkFrame(sidebar, corner_radius=10)
        fld_card.grid(row=0, column=0, sticky="ew", padx=12, pady=(12, 8))
        fld_card.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(fld_card, text="Folders", font=ctk.CTkFont(size=14, weight="bold")).grid(
            row=0, column=0, sticky="w", padx=12, pady=(10, 6)
        )

        ctk.CTkLabel(fld_card, text="Source CD Backup Folder", font=ctk.CTkFont(size=12)).grid(
            row=1, column=0, sticky="w", padx=12
        )
        src_row = ctk.CTkFrame(fld_card, fg_color="transparent")
        src_row.grid(row=2, column=0, sticky="ew", padx=12, pady=(2, 8))
        src_row.grid_columnconfigure(0, weight=1)
        ctk.CTkEntry(src_row, textvariable=self.src_var).grid(row=0, column=0, sticky="ew", padx=(0, 6))
        ctk.CTkButton(src_row, text="Browse", width=70, command=self._browse_src).grid(row=0, column=1)

        ctk.CTkLabel(
            fld_card,
            text="Output Folder (blank = <Source>/Converted)",
            font=ctk.CTkFont(size=12),
        ).grid(row=3, column=0, sticky="w", padx=12)
        out_row = ctk.CTkFrame(fld_card, fg_color="transparent")
        out_row.grid(row=4, column=0, sticky="ew", padx=12, pady=(2, 12))
        out_row.grid_columnconfigure(0, weight=1)
        ctk.CTkEntry(out_row, textvariable=self.out_var, placeholder_text="Auto: <Source>/Converted").grid(
            row=0, column=0, sticky="ew", padx=(0, 6)
        )
        ctk.CTkButton(out_row, text="Browse", width=70, command=self._browse_out).grid(row=0, column=1)

        # Settings card
        cfg_card = ctk.CTkFrame(sidebar, corner_radius=10)
        cfg_card.grid(row=1, column=0, sticky="ew", padx=12, pady=8)
        cfg_card.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(cfg_card, text="Conversion Settings", font=ctk.CTkFont(size=14, weight="bold")).grid(
            row=0, column=0, sticky="w", padx=12, pady=(10, 6)
        )

        ctk.CTkLabel(cfg_card, text="Output Video Standard", font=ctk.CTkFont(size=12)).grid(
            row=1, column=0, sticky="w", padx=12
        )
        ctk.CTkOptionMenu(
            cfg_card,
            variable=self.codec_var,
            values=["H.264 MP4 (Universal)", "H.265/HEVC MP4 (Compact)"],
        ).grid(row=2, column=0, sticky="ew", padx=12, pady=(2, 8))

        ctk.CTkLabel(cfg_card, text="Deinterlacing", font=ctk.CTkFont(size=12)).grid(
            row=3, column=0, sticky="w", padx=12
        )
        ctk.CTkOptionMenu(
            cfg_card,
            variable=self.deint_var,
            values=["Smooth 50/60fps (bwdif)", "Standard 25/30fps", "Off (Progressive)"],
        ).grid(row=4, column=0, sticky="ew", padx=12, pady=(2, 8))

        self.crf_lbl = ctk.CTkLabel(cfg_card, text="Quality (CRF 18 • High Archival)", font=ctk.CTkFont(size=12))
        self.crf_lbl.grid(row=5, column=0, sticky="w", padx=12)
        ctk.CTkSlider(
            cfg_card,
            from_=14,
            to=26,
            number_of_steps=12,
            variable=self.crf_var,
            command=self._update_crf_label,
        ).grid(row=6, column=0, sticky="ew", padx=12, pady=(2, 8))

        row_two = ctk.CTkFrame(cfg_card, fg_color="transparent")
        row_two.grid(row=7, column=0, sticky="ew", padx=12, pady=(0, 8))
        row_two.grid_columnconfigure((0, 1), weight=1)

        ctk.CTkLabel(row_two, text="Encoder Preset", font=ctk.CTkFont(size=12)).grid(row=0, column=0, sticky="w")
        ctk.CTkLabel(row_two, text="Copy Guard Delay", font=ctk.CTkFont(size=12)).grid(row=0, column=1, sticky="w", padx=(8, 0))
        ctk.CTkOptionMenu(row_two, variable=self.preset_var, values=["fast", "medium", "slow"]).grid(
            row=1, column=0, sticky="ew", pady=(2, 0)
        )
        ctk.CTkOptionMenu(row_two, variable=self.age_var, values=["0s", "15s", "30s", "60s"]).grid(
            row=1, column=1, sticky="ew", padx=(8, 0), pady=(2, 0)
        )

        self.jobs_lbl = ctk.CTkLabel(cfg_card, text="Parallel Workers: 3", font=ctk.CTkFont(size=12))
        self.jobs_lbl.grid(row=8, column=0, sticky="w", padx=12)
        ctk.CTkSlider(
            cfg_card,
            from_=1,
            to=6,
            number_of_steps=5,
            variable=self.jobs_var,
            command=self._update_jobs_label,
        ).grid(row=9, column=0, sticky="ew", padx=12, pady=(2, 12))

        # Action buttons card
        act_card = ctk.CTkFrame(sidebar, corner_radius=10)
        act_card.grid(row=2, column=0, sticky="ew", padx=12, pady=(8, 12))
        act_card.grid_columnconfigure((0, 1), weight=1)

        self.scan_btn = ctk.CTkButton(act_card, text="Scan Folder", command=self._start_scan)
        self.scan_btn.grid(row=0, column=0, columnspan=2, sticky="ew", padx=12, pady=(12, 6))

        self.start_btn = ctk.CTkButton(
            act_card,
            text="Start Conversion",
            fg_color="#16A34A",
            hover_color="#15803D",
            font=ctk.CTkFont(size=13, weight="bold"),
            command=self._start_conversion,
        )
        self.start_btn.grid(row=1, column=0, sticky="ew", padx=(12, 4), pady=6)

        self.stop_btn = ctk.CTkButton(
            act_card,
            text="Stop",
            fg_color="#DC2626",
            hover_color="#B91C1C",
            state="disabled",
            command=self._stop_conversion,
        )
        self.stop_btn.grid(row=1, column=1, sticky="ew", padx=(4, 12), pady=6)

        self.open_out_btn = ctk.CTkButton(
            act_card,
            text="Open Output",
            fg_color=("gray75", "gray28"),
            text_color=("gray10", "gray95"),
            command=self._open_output_folder,
        )
        self.open_out_btn.grid(row=2, column=0, sticky="ew", padx=(12, 4), pady=(6, 12))

        self.open_rep_btn = ctk.CTkButton(
            act_card,
            text="Open Report",
            fg_color=("gray75", "gray28"),
            text_color=("gray10", "gray95"),
            command=self._open_report_file,
        )
        self.open_rep_btn.grid(row=2, column=1, sticky="ew", padx=(4, 12), pady=(6, 12))

        # Main workspace
        main = ctk.CTkFrame(self, fg_color="transparent")
        main.grid(row=1, column=1, sticky="nsew", padx=14, pady=12)
        main.grid_columnconfigure(0, weight=1)
        main.grid_rowconfigure(2, weight=1)

        # KPI Cards
        kpi_row = ctk.CTkFrame(main, fg_color="transparent")
        kpi_row.grid(row=0, column=0, sticky="ew", pady=(0, 10))
        kpi_row.grid_columnconfigure((0, 1, 2, 3), weight=1)

        self.kpi_discs = self._make_kpi(kpi_row, 0, "Disc Folders", "0")
        self.kpi_videos = self._make_kpi(kpi_row, 1, "Videos / DVD Titles", "0")
        self.kpi_photos = self._make_kpi(kpi_row, 2, "Photos", "0")
        self.kpi_issues = self._make_kpi(kpi_row, 3, "Warnings / Errors", "0")

        # Overall Progress
        prog_card = ctk.CTkFrame(main, corner_radius=10)
        prog_card.grid(row=1, column=0, sticky="ew", pady=(0, 10))
        prog_card.grid_columnconfigure(0, weight=1)

        self.overall_lbl = ctk.CTkLabel(
            prog_card,
            text="Select a source CD backup folder and click 'Scan Folder' or 'Start Conversion'.",
            font=ctk.CTkFont(size=12, weight="bold"),
            anchor="w",
        )
        self.overall_lbl.grid(row=0, column=0, sticky="ew", padx=14, pady=(10, 4))

        self.overall_bar = ctk.CTkProgressBar(prog_card, height=12)
        self.overall_bar.grid(row=1, column=0, sticky="ew", padx=14, pady=(0, 12))
        self.overall_bar.set(0)

        # Tabs
        self.tabs = ctk.CTkTabview(main, corner_radius=10)
        self.tabs.grid(row=2, column=0, sticky="nsew")
        self.tabs.add("Queue & Progress")
        self.tabs.add("Disc Overview")
        self.tabs.add("Logs & Report")

        q_tab = self.tabs.tab("Queue & Progress")
        q_tab.grid_columnconfigure(0, weight=1)
        q_tab.grid_rowconfigure(0, weight=1)
        self.queue_scroll = ctk.CTkScrollableFrame(q_tab, fg_color="transparent")
        self.queue_scroll.grid(row=0, column=0, sticky="nsew")
        self.queue_scroll.grid_columnconfigure(0, weight=1)

        d_tab = self.tabs.tab("Disc Overview")
        d_tab.grid_columnconfigure(0, weight=1)
        d_tab.grid_rowconfigure(0, weight=1)
        self.disc_box = ctk.CTkTextbox(d_tab, font=ctk.CTkFont(family="Consolas", size=12), wrap="word")
        self.disc_box.grid(row=0, column=0, sticky="nsew", padx=6, pady=6)
        self.disc_box.insert("1.0", "Run 'Scan Folder' to inspect disc folders, DVD titles, loose videos, and photos.\n")
        self.disc_box.configure(state="disabled")

        l_tab = self.tabs.tab("Logs & Report")
        l_tab.grid_columnconfigure(0, weight=1)
        l_tab.grid_rowconfigure(0, weight=1)
        self.log_box = ctk.CTkTextbox(l_tab, font=ctk.CTkFont(family="Consolas", size=12), wrap="word")
        self.log_box.grid(row=0, column=0, sticky="nsew", padx=6, pady=6)
        self.log_box.configure(state="disabled")

    def _make_kpi(self, parent, col: int, label: str, initial: str) -> ctk.CTkLabel:
        card = ctk.CTkFrame(parent, corner_radius=10)
        card.grid(row=0, column=col, sticky="ew", padx=(0 if col == 0 else 6, 0 if col == 3 else 6))
        ctk.CTkLabel(card, text=label, font=ctk.CTkFont(size=11), text_color=("gray35", "gray70")).pack(
            anchor="w", padx=12, pady=(8, 0)
        )
        val_lbl = ctk.CTkLabel(card, text=initial, font=ctk.CTkFont(size=22, weight="bold"))
        val_lbl.pack(anchor="w", padx=12, pady=(0, 8))
        return val_lbl

    def _check_ffmpeg_badge(self) -> None:
        ok, msg = check_tools()
        if ok:
            self.tool_badge.configure(text="FFmpeg Ready", fg_color="#16A34A", text_color="#FFFFFF")
            self._append_log(f"[INFO] {msg}")
        else:
            self.tool_badge.configure(text="FFmpeg Missing", fg_color="#DC2626", text_color="#FFFFFF")
            self._append_log(f"[ERROR] {msg}")

    def _update_crf_label(self, val: float) -> None:
        crf = int(round(val))
        desc = "Near-Lossless" if crf <= 16 else "High Archival" if crf <= 19 else "Balanced" if crf <= 22 else "Compact"
        self.crf_lbl.configure(text=f"Quality (CRF {crf} • {desc})")

    def _update_jobs_label(self, val: float) -> None:
        jobs = int(round(val))
        cpus = os.cpu_count() or 8
        threads = max(2, cpus // max(1, jobs))
        self.jobs_lbl.configure(text=f"Parallel Workers: {jobs} ({threads} threads/job)")

    def _browse_src(self) -> None:
        chosen = filedialog.askdirectory(initialdir=self.src_var.get() or str(Path.home()), title="Select CD Backup Folder")
        if chosen:
            self.src_var.set(chosen)

    def _browse_out(self) -> None:
        chosen = filedialog.askdirectory(initialdir=self.out_var.get() or self.src_var.get(), title="Select Output Folder")
        if chosen:
            self.out_var.set(chosen)

    def _build_config(self) -> ConversionConfig:
        src = Path(self.src_var.get().strip())
        out_txt = self.out_var.get().strip()
        out = Path(out_txt) if out_txt else None
        codec = "hevc" if "H.265" in self.codec_var.get() else "h264"
        deint_txt = self.deint_var.get()
        deint = "double" if "50/60" in deint_txt else "single" if "25/30" in deint_txt else "off"
        age = float(self.age_var.get().rstrip("s"))
        return ConversionConfig(
            root_dir=src,
            out_dir=out,
            codec=codec,
            crf=int(self.crf_var.get()),
            preset=self.preset_var.get(),
            deinterlace=deint,
            jobs=int(self.jobs_var.get()),
            min_age_seconds=age,
        )

    def _set_busy(self, busy: bool) -> None:
        self.is_running = busy
        state_idle = "disabled" if busy else "normal"
        self.scan_btn.configure(state=state_idle)
        self.start_btn.configure(state=state_idle)
        self.stop_btn.configure(state="normal" if busy else "disabled")

    def _populate_queue_from_scan(self, scan: ScanResult) -> None:
        for w in self.queue_scroll.winfo_children():
            w.destroy()
        self.task_rows.clear()
        self.task_states.clear()

        for idx, item in enumerate(scan.items):
            row = TaskRow(self.queue_scroll, item.cd_name, item.label, item.output_path.name)
            row.grid(row=idx, column=0, sticky="ew", padx=4, pady=4)
            self.task_rows[item.item_id] = row
            self.task_states[item.item_id] = "queued"

        videos = sum(d.dvd_titles + d.loose_videos for d in scan.discs)
        photos = sum(d.photos for d in scan.discs)
        issues = sum(1 for f in scan.findings if f.status in ("WARN", "ERROR"))
        self.kpi_discs.configure(text=str(len(scan.discs)))
        self.kpi_videos.configure(text=str(videos))
        self.kpi_photos.configure(text=str(photos))
        self.kpi_issues.configure(text=str(issues))

        lines: list[str] = []
        for d in scan.discs:
            if d.busy:
                lines.append(f"[BUSY / COPYING] {d.cd_name}: skipped ({d.busy_reason})")
            else:
                lines.append(
                    f"[READY] {d.cd_name}: {d.dvd_titles} DVD title(s), "
                    f"{d.loose_videos} loose video(s), {d.photos} photo(s)"
                )
                for zb in d.zero_byte_files:
                    lines.append(f"    ! 0-byte file warning: {zb}")
        if not lines:
            lines.append("No disc subfolders found in the selected folder.")
        self.disc_box.configure(state="normal")
        self.disc_box.delete("1.0", "end")
        self.disc_box.insert("1.0", "\n".join(lines) + "\n")
        self.disc_box.configure(state="disabled")

    def _start_scan(self) -> None:
        if self.is_running:
            return
        try:
            cfg = self._build_config()
            if not cfg.root_dir.is_dir():
                messagebox.showerror("Invalid Folder", f"Source folder does not exist:\n{cfg.root_dir}")
                return
        except Exception as exc:
            messagebox.showerror("Configuration Error", str(exc))
            return

        self._set_busy(True)
        self.overall_lbl.configure(text="Scanning subfolders and probing media streams...")
        self.overall_bar.set(0)

        def worker() -> None:
            try:
                scan = scan_workspace(cfg, log_cb=lambda m: self.ui_queue.put(("log", m)))
                self.ui_queue.put(("scan_done", scan))
            except Exception as exc:
                self.ui_queue.put(("fatal", str(exc)))

        threading.Thread(target=worker, daemon=True).start()

    def _start_conversion(self) -> None:
        if self.is_running:
            return
        try:
            cfg = self._build_config()
            if not cfg.root_dir.is_dir():
                messagebox.showerror("Invalid Folder", f"Source folder does not exist:\n{cfg.root_dir}")
                return
        except Exception as exc:
            messagebox.showerror("Configuration Error", str(exc))
            return

        self.cancel_event.clear()
        self._set_busy(True)
        self.overall_lbl.configure(text="Scanning and starting conversion...")
        self.overall_bar.set(0)
        self.tabs.set("Queue & Progress")

        def worker() -> None:
            try:
                scan = scan_workspace(cfg, log_cb=lambda m: self.ui_queue.put(("log", m)))
                self.ui_queue.put(("scan_done_keep_busy", scan))
                results, report_path = run_conversion(
                    cfg,
                    scan=scan,
                    cancel_event=self.cancel_event,
                    log_cb=lambda m: self.ui_queue.put(("log", m)),
                    event_cb=lambda ev: self.ui_queue.put(("event", ev)),
                )
                self.ui_queue.put(("convert_done", (results, report_path)))
            except Exception as exc:
                self.ui_queue.put(("fatal", str(exc)))

        threading.Thread(target=worker, daemon=True).start()

    def _stop_conversion(self) -> None:
        if self.is_running:
            self.cancel_event.set()
            self.overall_lbl.configure(text="Stopping active FFmpeg jobs...")
            self._append_log("[INFO] Stop requested — terminating active jobs and cleaning temporary files...")

    def _append_log(self, msg: str) -> None:
        self.log_box.configure(state="normal")
        self.log_box.insert("end", msg + "\n")
        self.log_box.see("end")
        self.log_box.configure(state="disabled")

    def _poll_queue(self) -> None:
        try:
            while True:
                kind, payload = self.ui_queue.get_nowait()
                if kind == "log":
                    self._append_log(str(payload))
                elif kind in ("scan_done", "scan_done_keep_busy"):
                    scan = payload
                    assert isinstance(scan, ScanResult)
                    self.last_scan = scan
                    self._populate_queue_from_scan(scan)
                    if kind == "scan_done":
                        self._set_busy(False)
                        self.overall_lbl.configure(
                            text=f"Scan complete: {len(scan.discs)} folder(s), {len(scan.items)} task(s) queued."
                        )
                elif kind == "event":
                    ev = payload
                    assert isinstance(ev, ProgressEvent)
                    if ev.item_id not in self.task_rows:
                        row = TaskRow(self.queue_scroll, ev.cd_name, ev.label, ev.output_name)
                        row.grid(row=len(self.task_rows), column=0, sticky="ew", padx=4, pady=4)
                        self.task_rows[ev.item_id] = row
                    self.task_rows[ev.item_id].update_state(ev)
                    self.task_states[ev.item_id] = ev.state
                    self._refresh_overall_progress()
                elif kind == "convert_done":
                    results, report_path = payload
                    assert isinstance(report_path, Path)
                    self.last_report_path = report_path
                    self._set_busy(False)
                    ok_n = sum(1 for r in results if r.status in ("OK", "SKIP"))
                    warn_n = sum(1 for r in results if r.status == "WARN")
                    err_n = sum(1 for r in results if r.status == "ERROR")
                    self.kpi_issues.configure(text=str(warn_n + err_n))
                    self.overall_bar.set(1.0 if not self.cancel_event.is_set() else self.overall_bar.get())
                    state_word = "Canceled" if self.cancel_event.is_set() else "Completed"
                    self.overall_lbl.configure(
                        text=f"{state_word}: {ok_n} OK/Skipped • {warn_n} Warning(s) • {err_n} Error(s)"
                    )
                    self._append_log(f"\n=== {state_word}: Report saved to {report_path} ===")
                elif kind == "fatal":
                    self._set_busy(False)
                    self.overall_lbl.configure(text=f"Error: {payload}")
                    self._append_log(f"[FATAL] {payload}")
                    messagebox.showerror("Error", str(payload))
        except queue.Empty:
            pass
        self.after(100, self._poll_queue)

    def _refresh_overall_progress(self) -> None:
        if not self.task_rows:
            return
        total = len(self.task_rows)
        accum = 0.0
        completed = 0
        for tid, row in self.task_rows.items():
            st = self.task_states.get(tid, "queued")
            if st in ("done", "skip", "warn", "error", "canceled"):
                accum += 1.0
                completed += 1
            elif st == "running":
                accum += row.progress.get()
        self.overall_bar.set(accum / total)
        self.overall_lbl.configure(text=f"Converting... {completed} / {total} completed")

    def _open_output_folder(self) -> None:
        cfg = self._build_config()
        out = (cfg.out_dir or (cfg.root_dir / "Converted")).resolve()
        target = out if out.is_dir() else cfg.root_dir
        if target.is_dir():
            if os.name == "nt":
                os.startfile(str(target))
            else:
                subprocess.Popen(["xdg-open", str(target)])
        else:
            messagebox.showinfo("Not Found", f"Folder does not exist yet:\n{out}")

    def _open_report_file(self) -> None:
        cfg = self._build_config()
        out = (cfg.out_dir or (cfg.root_dir / "Converted")).resolve()
        rep = self.last_report_path or (out / "conversion_report.txt")
        if rep.is_file():
            if os.name == "nt":
                os.startfile(str(rep))
            else:
                subprocess.Popen(["xdg-open", str(rep)])
        else:
            messagebox.showinfo("No Report Yet", "Run a conversion first to generate conversion_report.txt.")

    def _on_close(self) -> None:
        if self.is_running:
            self.cancel_event.set()
        self.destroy()


def main() -> int:
    initial = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else None
    app = DiscVaultApp(initial_dir=initial)
    app.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
