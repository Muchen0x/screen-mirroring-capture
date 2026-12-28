"""Player launch, playlist management, mpv IPC, process pruning, and click debounce service."""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from ..media import _NO_WINDOW, _is_safe_media_url, _log_stderr
from ..media_types import parse_media_target
from ..storage import (
    IPC_MODE_SWITCH,
    _find_player_executable,
    _get_ipc_mode,
    _get_player_manual_protocol,
    _get_player_path,
    _get_player_protocol,
)

log = logging.getLogger(__name__)

PLAYLIST_STEMS = (
    "vlc",
    "mpv",
    "mpc-hc",
    "mpc-hc64",
    "mpc-be",
    "mpc-be64",
    "potplayer",
    "potplayermini64",
)


@dataclass(frozen=True)
class LaunchPlan:
    """Resolved player launch parameters and routing policy."""

    player_path: str
    stem: str
    protocol: str
    use_playlist: bool
    use_ipc: bool


class PlayerService:
    """Manages external player processes, .m3u playlists, mpv IPC, and debounce rules."""

    def __init__(
        self,
        *,
        on_mpv_exited: Callable[[int], None] | None = None,
        popen_fn: Callable[..., subprocess.Popen] = subprocess.Popen,
        find_executable_fn: Callable[[str], str | None] = _find_player_executable,
        log_stderr_fn: Callable[[subprocess.Popen, str], None] = _log_stderr,
    ) -> None:
        self._on_mpv_exited = on_mpv_exited
        self._popen = popen_fn
        self._find_executable = find_executable_fn
        self._log_stderr = log_stderr_fn

        self.player_proc: subprocess.Popen | None = None
        self.manual_procs: list[subprocess.Popen] = []
        self.mpv_generation: int = 0
        self.ipc_pipe: str = ""
        self.playlist_path: Path | None = None

        self._last_manual_click_time: float = 0.0
        self._auto_play_last_url: str = ""
        self._auto_play_last_ts: float = 0.0

    # Fixed click debounce interval (seconds) to prevent accidental double-launch
    # without making normal rapid switching feel sluggish.
    MANUAL_CLICK_DEBOUNCE_SEC = 0.8

    # ── Debounce ─────────────────────────────────────────────

    def allow_manual_click(self, config: dict | None = None, *, now: float | None = None) -> bool:
        ts = time.monotonic() if now is None else now
        if ts - self._last_manual_click_time < self.MANUAL_CLICK_DEBOUNCE_SEC:
            return False
        self._last_manual_click_time = ts
        return True

    def allow_auto_play(self, url: str, *, cooldown: float = 2.0, now: float | None = None) -> bool:
        ts = time.monotonic() if now is None else now
        if url == self._auto_play_last_url and ts - self._auto_play_last_ts < cooldown:
            return False
        self._auto_play_last_url = url
        self._auto_play_last_ts = ts
        return True

    # ── Process Lifecycle & Pruning ──────────────────────────

    def prune_exited_procs(self) -> int:
        """Remove finished processes from manual_procs and player_proc; return count pruned."""
        before = len(self.manual_procs)
        alive: list[subprocess.Popen] = []
        for proc in self.manual_procs:
            try:
                if proc is not None and proc.poll() is None:
                    alive.append(proc)
            except Exception:
                pass
        self.manual_procs = alive
        pruned = before - len(alive)

        if self.player_proc is not None:
            try:
                if self.player_proc.poll() is not None:
                    self.player_proc = None
                    self.ipc_pipe = ""
                    pruned += 1
            except Exception:
                self.player_proc = None
                self.ipc_pipe = ""
                pruned += 1
        return pruned

    def stop_all(self) -> None:
        """Terminate all tracked player processes and reset IPC state."""
        for proc in [self.player_proc, *self.manual_procs]:
            if proc is not None:
                try:
                    if proc.poll() is None:
                        proc.terminate()
                except Exception:
                    pass
        self.player_proc = None
        self.manual_procs.clear()
        self.ipc_pipe = ""

    # ── Playlist File Management ─────────────────────────────

    @staticmethod
    def _sanitize_m3u_line(value: str) -> str:
        """Strip CR/LF/NUL characters so untrusted metadata cannot inject .m3u directives."""
        return str(value or "").replace("\r", " ").replace("\n", " ").replace("\x00", "").strip()

    def write_playlist(self, playlist_urls: list[dict]) -> Path | None:
        if not playlist_urls:
            return self.playlist_path
        if self.playlist_path is None:
            fd, name = tempfile.mkstemp(prefix="smc_playlist_", suffix=".m3u")
            os.close(fd)
            self.playlist_path = Path(name)
        lines = ["#EXTM3U"]
        for entry in playlist_urls:
            target = ""
            if entry.get("recorded"):
                out_path = str(entry.get("output") or "").strip()
                try:
                    if out_path and Path(out_path).is_file():
                        target = out_path
                except OSError:
                    pass
            if not target:
                target = str(entry.get("url") or "")
            safe_url = self._sanitize_m3u_line(target)
            if not safe_url:
                continue
            try:
                parse_media_target(safe_url, allow_local=True, allow_loopback=True)
            except ValueError:
                log.debug("跳过写入播放列表的不安全条目: %r", safe_url)
                continue
            title_raw = entry.get("remark") or (Path(safe_url).name if entry.get("recorded") else safe_url)
            title = self._sanitize_m3u_line(title_raw)
            lines.append(f"#EXTINF:-1,{title}")
            lines.append(safe_url)
        try:
            self.playlist_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        except OSError:
            pass
        return self.playlist_path

    def cleanup_playlist(self) -> None:
        if self.playlist_path is not None:
            try:
                self.playlist_path.unlink(missing_ok=True)
            except OSError:
                pass
            self.playlist_path = None

    # ── Launch Policy Routing ────────────────────────────────

    def resolve_launch(self, config: dict, player_name: str, *, manual: bool) -> LaunchPlan | None:
        """Resolve executable path and unified auto / direct / playlist / ipc strategy."""
        entry = config.get("players", {}).get(player_name)
        if not entry:
            return None
        path_or_cmd = _get_player_path(entry)
        protocol = _get_player_manual_protocol(entry) if manual else _get_player_protocol(entry)

        player_path = self._find_executable(path_or_cmd)
        if not player_path:
            return None

        stem = Path(player_path).stem.lower()
        is_mpv = "mpv" in stem

        if protocol == "direct":
            use_playlist = False
            use_ipc = False
        elif protocol == "ipc":
            use_playlist = True
            use_ipc = is_mpv
        elif protocol == "playlist":
            use_playlist = True
            use_ipc = False
        else:  # "auto" (or unknown fallback)
            use_playlist = any(k in stem for k in PLAYLIST_STEMS)
            use_ipc = is_mpv

        return LaunchPlan(
            player_path=player_path,
            stem=stem,
            protocol=protocol,
            use_playlist=use_playlist,
            use_ipc=use_ipc,
        )

    # ── Spawning & mpv IPC ───────────────────────────────────

    def _spawn(self, cmd: list[str], tag_name: str) -> subprocess.Popen:
        kwargs: dict = {"stderr": subprocess.PIPE}
        if _NO_WINDOW:
            kwargs["creationflags"] = _NO_WINDOW
        proc = self._popen(cmd, **kwargs)
        self._log_stderr(proc, f"[{tag_name}] ")
        return proc

    def _spawn_mpv(self, cmd: list[str], tag_name: str) -> subprocess.Popen:
        self.mpv_generation += 1
        gen = self.mpv_generation
        proc = self._spawn(cmd, tag_name)

        def watch() -> None:
            try:
                proc.wait()
            except Exception:
                pass
            if self._on_mpv_exited is not None:
                self._on_mpv_exited(gen)
            else:
                self.on_mpv_exited(gen)

        threading.Thread(target=watch, daemon=True).start()
        return proc

    def on_mpv_exited(self, gen: int) -> None:
        if gen == self.mpv_generation:
            self.ipc_pipe = ""
            self.player_proc = None

    # Bounded timeout (seconds) for mpv named-pipe IPC writes so a hung player
    # never stalls the UI thread while preserving synchronous False fallback.
    MPV_IPC_TIMEOUT_SEC = 0.4

    @staticmethod
    def _write_mpv_pipe(pipe_path: str, payload: bytes) -> None:
        with open(pipe_path, "r+b", buffering=0) as fh:
            fh.write(payload)
            fh.flush()

    @staticmethod
    def _switch_mpv_pipe(pipe_path: str, url: str) -> None:
        """Append *url* to mpv playlist without clearing it, then jump immediately to it."""
        cmd_append = (
            json.dumps({"command": ["loadfile", url, "append"], "request_id": 1}, ensure_ascii=False).encode("utf-8")
            + b"\n"
        )
        cmd_count = (
            json.dumps({"command": ["get_property", "playlist-count"], "request_id": 2}, ensure_ascii=False).encode("utf-8")
            + b"\n"
        )
        with open(pipe_path, "r+b", buffering=0) as fh:
            fh.write(cmd_append + cmd_count)
            fh.flush()
            target_idx: int | None = None
            for _ in range(64):
                raw = fh.readline()
                if not raw:
                    break
                try:
                    msg = json.loads(raw.decode("utf-8", errors="replace"))
                except Exception:
                    continue
                if isinstance(msg, dict) and msg.get("request_id") == 2:
                    data = msg.get("data")
                    if isinstance(data, int) and data > 0:
                        target_idx = data - 1
                    break
            if target_idx is not None:
                cmd_pos = (
                    json.dumps(
                        {"command": ["set_property", "playlist-pos", target_idx], "request_id": 3},
                        ensure_ascii=False,
                    ).encode("utf-8")
                    + b"\n"
                )
                cmd_play = (
                    json.dumps(
                        {"command": ["set_property", "pause", False], "request_id": 4},
                        ensure_ascii=False,
                    ).encode("utf-8")
                    + b"\n"
                )
                fh.write(cmd_pos + cmd_play)
                fh.flush()

    def mpv_ipc_append(self, url: str, mode: str, *, timeout: float | None = None) -> bool:
        if sys.platform != "win32" or not self.ipc_pipe:
            return False
        pipe_path = fr"\\.\pipe\{self.ipc_pipe}"
        is_switch = mode == IPC_MODE_SWITCH
        payload = (
            b""
            if is_switch
            else json.dumps({"command": ["loadfile", url, mode]}, ensure_ascii=False).encode("utf-8") + b"\n"
        )
        wait_sec = self.MPV_IPC_TIMEOUT_SEC if timeout is None else max(0.01, float(timeout))
        done = threading.Event()
        ok_box = [False]

        def _writer() -> None:
            try:
                if is_switch:
                    self._switch_mpv_pipe(pipe_path, url)
                else:
                    self._write_mpv_pipe(pipe_path, payload)
                ok_box[0] = True
            except Exception:
                log.debug("mpv IPC 写入失败 (%s)", pipe_path, exc_info=True)
            finally:
                done.set()

        threading.Thread(target=_writer, daemon=True).start()
        if not done.wait(timeout=wait_sec):
            log.warning("mpv IPC 写入超时 (%.0f ms)，回退到重新启动播放器", wait_sec * 1000)
            return False
        return ok_box[0]

    def launch(
        self,
        config: dict,
        player_name: str,
        url: str,
        playlist_urls: list[dict],
        *,
        manual: bool,
    ) -> bool:
        """Launch a player for url/playlist according to configured policy."""
        if not _is_safe_media_url(url, allow_local=True, allow_loopback=True):
            log.warning("拒绝播放不安全 URL: %r", url)
            return False
        self.prune_exited_procs()
        plan = self.resolve_launch(config, player_name, manual=manual)
        if plan is None:
            return False

        # mpv IPC reuse
        if plan.use_ipc and self.ipc_pipe and self.player_proc is not None and self.player_proc.poll() is None:
            self.write_playlist(playlist_urls)
            if self.mpv_ipc_append(url, _get_ipc_mode(config)):
                return True

        # Previous process teardown rules
        if manual and not plan.use_ipc and config.get("manual_kill_prev", False):
            self.stop_all()
        elif (not manual) or plan.use_ipc:
            if self.player_proc is not None and self.player_proc.poll() is None:
                self.stop_all()

        try:
            tag = "手动" if manual else "自动"
            if plan.use_playlist:
                pl_path = self.write_playlist(playlist_urls)
                target_arg = str(pl_path) if pl_path is not None else url
                if plan.use_ipc:
                    self.ipc_pipe = f"smc-mpv-{os.getpid()}"
                    cmd = [
                        plan.player_path,
                        fr"--input-ipc-server=\\.\pipe\{self.ipc_pipe}",
                        "--idle=yes",
                        "--keep-open=yes",
                        "--",
                        target_arg,
                    ]
                    self.player_proc = self._spawn_mpv(cmd, f"{tag} {player_name}")
                else:
                    if "mpv" in plan.stem or "vlc" in plan.stem:
                        cmd = [plan.player_path, "--", target_arg]
                    else:
                        cmd = [plan.player_path, target_arg]
                        if "ffplay" in plan.stem:
                            cmd.insert(1, "-nostats")
                    proc = self._spawn(cmd, f"{tag} {player_name}")
                    if manual:
                        self.manual_procs.append(proc)
                    else:
                        self.player_proc = proc
            else:
                if "mpv" in plan.stem or "vlc" in plan.stem:
                    cmd = [plan.player_path, "--", url]
                else:
                    cmd = [plan.player_path, url]
                    if "ffplay" in plan.stem:
                        cmd.insert(1, "-nostats")
                proc = self._spawn(cmd, f"{tag} {player_name}")
                if manual:
                    self.manual_procs.append(proc)
                else:
                    self.player_proc = proc
            log.info("%s播放 %s: %s", tag, player_name, url)
            return True
        except Exception as exc:
            log.error("启动播放器失败: %s", exc)
            return False

    def play_single(self, config: dict, player_name: str, url: str) -> tuple[bool, str]:
        """Play a single URL directly without modifying the session playlist.

        Returns (ok, error_reason).
        """
        if not _is_safe_media_url(url, allow_local=True, allow_loopback=True):
            log.warning("拒绝单次播放不安全 URL: %r", url)
            return False, "invalid_url"
        self.prune_exited_procs()
        entry = config.get("players", {}).get(player_name)
        if not entry:
            return False, "player_not_configured"
        player_path = self._find_executable(_get_player_path(entry))
        if not player_path:
            return False, "executable_not_found"
        try:
            stem = Path(player_path).stem.lower()
            if "mpv" in stem or "vlc" in stem:
                cmd = [player_path, "--", url]
            else:
                cmd = [player_path, url]
                if "ffplay" in stem:
                    cmd.insert(1, "-nostats")
            proc = self._spawn(cmd, f"单次 {player_name}")
            self.manual_procs.append(proc)
            return True, ""
        except Exception as exc:
            log.error("单次播放失败: %s", exc)
            return False, str(exc)
