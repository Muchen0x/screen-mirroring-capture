"""CLI entry point — ``python -m screen_mirroring_capture`` or ``screen-mirroring-capture``."""

from __future__ import annotations

import argparse
import logging
import shutil
import signal
import subprocess
import sys

from screen_mirroring_capture import PROTOCOLS, capture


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
        help="launch graphical interface (tkinter)",
    )
    args = parser.parse_args()

    if args.gui:
        from screen_mirroring_capture.gui import run

        run()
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


def _record(url: str, output: str, duration: str | None) -> None:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        print("Error: ffmpeg not found in PATH", file=sys.stderr)
        sys.exit(1)

    cmd = [ffmpeg, "-hide_banner", "-loglevel", "info", "-re", "-i", url, "-c", "copy"]
    if duration:
        cmd.extend(["-t", duration])
    cmd.extend(["-y", output])

    print(f"  Recording to {output}...\n", file=sys.stderr)
    proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL)
    signal.signal(signal.SIGINT, lambda *_: proc.send_signal(signal.SIGINT))
    proc.wait()
    print(f"\n  Saved to {output}", file=sys.stderr)


if __name__ == "__main__":
    main()
