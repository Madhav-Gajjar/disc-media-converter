#!/usr/bin/env python3
"""Command-line interface for DiscVault."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from converter_core import ConversionConfig, run_conversion


def main() -> int:
    parser = argparse.ArgumentParser(description="Convert CD/DVD/VCD backups & photos to modern MP4/JPEG.")
    parser.add_argument("--root", type=Path, default=Path.cwd(), help="Folder containing CD subfolders")
    parser.add_argument("--out", type=Path, default=None, help="Output folder (default: <root>/Converted)")
    parser.add_argument("--codec", choices=["h264", "hevc"], default="h264", help="Video codec (default: h264)")
    parser.add_argument("--crf", type=int, default=18, help="CRF quality (default: 18)")
    parser.add_argument("--preset", default="medium", help="Encoder preset (default: medium)")
    parser.add_argument("--deinterlace", choices=["double", "single", "off"], default="double", help="Deinterlace mode")
    parser.add_argument("--jobs", type=int, default=3, help="Parallel worker jobs (default: 3)")
    parser.add_argument("--min-age", type=float, default=30.0, help="Skip folders modified within N seconds")
    args = parser.parse_args()

    cfg = ConversionConfig(
        root_dir=args.root,
        out_dir=args.out,
        codec=args.codec,
        crf=args.crf,
        preset=args.preset,
        deinterlace=args.deinterlace,
        jobs=args.jobs,
        min_age_seconds=args.min_age,
    )

    results, report_path = run_conversion(cfg, log_cb=lambda m: print(m, flush=True))
    ok_n = sum(1 for r in results if r.status in ("OK", "SKIP"))
    warn_n = sum(1 for r in results if r.status == "WARN")
    err_n = sum(1 for r in results if r.status == "ERROR")
    print(f"\n=== Summary: {ok_n} OK/Skipped, {warn_n} Warning(s), {err_n} Error(s) ===")
    print(f"Report saved to: {report_path}")
    return 1 if err_n > 0 else 0


if __name__ == "__main__":
    sys.exit(main())
