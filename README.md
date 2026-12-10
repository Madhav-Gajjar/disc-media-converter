# DiscVault — Legacy CD / DVD / VCD & Photo Converter

A modern desktop application and CLI for converting old disc backups (DVD-Video `VIDEO_TS`, VCD `MPEGAV/*.dat`, loose legacy video files, and legacy photos) into universally playable **H.264/H.265 MP4** and **JPEG/PNG** files — while preserving originals, checking for corrupt sectors/files, and automatically recovering footage past damaged DVD navigation blocks.

## Features

- **Modern Desktop UI (`app.py`)**: Built with CustomTkinter (Dark/Light themes), live per-file progress bars, speed readout, disc overview, corruption/warning log viewer, and safe cancellation.
- **DVD-Video Title Extraction**: Uses FFmpeg's `dvdvideo` demuxer to extract each title cleanly with proper A/V sync.
- **Automatic Raw-VOB Tail Recovery**: If `libdvdnav` aborts mid-disc on a scratched/corrupt DVD NAV sector, DiscVault detects the duration mismatch, scans the raw `.VOB` byte offsets for intact PTS-continuous segments, and recovers the remaining footage automatically (`*_recovered.mp4`).
- **Smart Deinterlacing & Aspect Ratio Correction**: Detects interlaced footage (`idet` / field order), applies `bwdif` (`50/60fps` smooth motion or `25/30fps`), and converts non-square DVD pixels (e.g. `720x576` `4:3`) to square pixels (`768x576`, `SAR 1:1`).
- **Photo Handling & Integrity Checks**: Copies modern images (`.jpg`, `.png`, `.webp`, `.gif`) while verifying decode integrity, and converts legacy formats (`.bmp`, `.tif`, `.tiff`, `.tga`, `.pcx`) to high-quality `.jpg`.
- **Incremental & Copy-Safe**: Skips folders modified recently (while discs are still copying), writes atomically via `.tmp.mp4`, skips already-converted outputs, and logs everything to `conversion_report.txt`.
- **Multi-Threaded Parallelism**: Runs configurable parallel worker jobs with balanced FFmpeg thread allocation.

## Requirements

- **Python 3.10+**
- **FFmpeg 7.0+ & ffprobe** (with `dvdvideo` demuxer support, e.g. `winget install Gyan.FFmpeg`)
- Python dependency:
  ```bash
  pip install -r requirements.txt
  ```

## Usage

### Desktop UI
```bash
python app.py
```
Or pass an initial CD backup folder path:
```bash
python app.py "D:\MyDiscBackups"
```
On Windows, you can also double-click `Launch_UI.bat`.

### Command Line (`cli.py`)
```bash
python cli.py --root "D:\MyDiscBackups" --codec h264 --crf 18 --deinterlace double --jobs 3
```

## License

MIT
