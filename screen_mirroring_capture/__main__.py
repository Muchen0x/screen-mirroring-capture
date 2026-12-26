"""CLI entry point — ``python -m screen_mirroring_capture`` or ``screen-mirroring-capture``."""

from __future__ import annotations

import argparse
import logging
import shutil
import subprocess
import sys
from pathlib import Path

from screen_mirroring_capture import PROTOCOLS, capture
from screen_mirroring_capture.media import _build_record_cmd, _is_safe_media_url
from screen_mirroring_capture.storage import _find_tool


def _parse_duration(raw: str) -> float:
    """Parse ``SS``, ``MM:SS``, or ``HH:MM:SS`` duration into positive seconds."""
    parts = raw.strip().split(":")
    if not parts or len(parts) > 3:
        raise ValueError(f"invalid duration format: {raw!r} (expected HH:MM:SS, MM:SS, or SS)")
    total = 0.0
    for part, mult in zip(reversed(parts), (1, 60, 3600)):
        val = float(part)
        if val < 0:
            raise ValueError(f"duration must be non-negative: {raw!r}")
        total += val * mult
    if total <= 0:
        raise ValueError(f"duration must be positive: {raw!r}")
    return total


def main() -> None:
    parser = argparse.ArgumentParser(
        description=(
            "Capture WeChat Video Channel (视频号) live stream URLs "
            "via fake screen casting (DLNA / AirPlay / Chromecast)."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""\
examples:
  %(prog)s                              # all protocols, print captured URL
  %(prog)s --protocol dlna              # DLNA only
  %(prog)s --protocol airplay cast      # AirPlay + Chromecast
  %(prog)s --record live.mp4            # record with ffmpeg
  %(prog)s --name "Living Room TV"      # custom device name
  %(prog)s | xargs vlc                  # pipe to VLC
""",
    )
    parser.add_argument(
        "--name",
        default="MAGI",
        help="device name shown in cast list (default: MAGI)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=9090,
        help="base HTTP port for DLNA (default: 9090)",
    )
    parser.add_argument(
        "--protocol",
        nargs="+",
        choices=PROTOCOLS,
        default=None,
        metavar="PROTO",
        help=f"protocols to enable (choices: {', '.join(PROTOCOLS)}; default: all)",
    )
    parser.add_argument(
        "--record",
        metavar="FILE",
        help="auto-record to FILE with ffmpeg after capture",
    )
    parser.add_argument(
        "--duration",
        metavar="HH:MM:SS",
        help="recording duration (ffmpeg format, e.g. 01:00:00)",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="debug logging",
    )
    parser.add_argument(
        "--gui",
        action="store_true",
        help="launch PySide6 graphical interface",
    )
    parser.add_argument(
        "--diagnose",
        action="store_true",
        help="run LAN discovery and environment self-diagnostics",
    )
    parser.add_argument(
        "--export-diagnostics",
        nargs="?",
        const="",
        default=None,
        metavar="PATH",
        help="export a redacted diagnostics .zip bundle (optional output path)",
    )
    args = parser.parse_args()

    if args.diagnose:
        from screen_mirroring_capture.diagnostics import run_diagnostics

        report = run_diagnostics()
        print(report.format_text())
        if args.export_diagnostics is None:
            return

    if args.export_diagnostics is not None:
        from screen_mirroring_capture.diagnostics import export_diagnostics_bundle

        out_path = export_diagnostics_bundle(args.export_diagnostics or None)
        print(f"已导出脱敏诊断包：{out_path}")
        return

    if args.gui:
        from screen_mirroring_capture.ui.main_window import main as run_gui

        run_gui()
        return

    if args.verbose:
        logging.basicConfig(
            level=logging.DEBUG,
            format="%(asctime)s [%(levelname)s] %(message)s",
        )
    else:
        logging.basicConfig(level=logging.WARNING)

    # Parse --duration (HH:MM:SS, MM:SS, or SS) to seconds for audio capture
    audio_dur = None
    if args.duration:
        try:
            audio_dur = _parse_duration(args.duration)
        except ValueError as exc:
            parser.error(str(exc))

    url = capture(
        name=args.name,
        port=args.port,
        protocols=args.protocol,
        audio_output=args.record,
        audio_duration=audio_dur,
    )
    if url is None:
        print("\n  Stopped (no URL captured)\n", file=sys.stderr)
        return
    print(f"\n  Captured: {url}\n", file=sys.stderr)

    # AirPlay audio capture returns the file path directly — no ffmpeg needed.
    if args.record and url == args.record:
        print(f"  Saved to {url}", file=sys.stderr)
    elif args.record:
        _record(url, args.record, args.duration)
    else:
        print(url)


def _graceful_stop_ffmpeg(proc: subprocess.Popen, *, grace_timeout: float = 5.0) -> None:
    """Ask ffmpeg to finalize cleanly via stdin 'q\\n', falling back to terminate/kill."""
    try:
        if proc.stdin:
            proc.stdin.write("q\n")
            proc.stdin.flush()
            proc.stdin.close()
    except Exception:
        try:
            proc.terminate()
        except Exception:
            pass
    try:
        proc.wait(timeout=grace_timeout)
        return
    except Exception:
        pass
    try:
        proc.terminate()
        proc.wait(timeout=2.0)
        return
    except Exception:
        pass
    try:
        proc.kill()
        proc.wait(timeout=1.0)
    except Exception:
        pass


def _record(url: str, output: str, duration: str | None) -> None:
    if not _is_safe_media_url(url):
        print(f"Error: unsafe stream URL rejected: {url!r}", file=sys.stderr)
        sys.exit(1)

    ffmpeg = _find_tool("ffmpeg") or shutil.which("ffmpeg")
    if not ffmpeg:
        print("Error: ffmpeg not found in PATH", file=sys.stderr)
        sys.exit(1)

    dur_sec = _parse_duration(duration) if duration else None
    Path(output).parent.mkdir(parents=True, exist_ok=True)
    cmd = _build_record_cmd(ffmpeg, url, output, dur_sec)

    print(f"  Recording to {output}...\n", file=sys.stderr)
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    try:
        proc.wait()
    except KeyboardInterrupt:
        print("\n  Stopping recording cleanly...", file=sys.stderr)
        _graceful_stop_ffmpeg(proc)
    print(f"\n  Saved to {output}", file=sys.stderr)


if __name__ == "__main__":
    main()
