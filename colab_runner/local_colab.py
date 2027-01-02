"""Offline directory-backed `Colab` stand-in for `--local-cpu` dry runs (never touches Google Colab)."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Mapping, Optional

from colab_runner import colab_cli
from colab_runner.colab_cli import BackgroundCall, CliResult, Colab, _validate_download_paths, write_cell


class LocalColab(Colab):
    """Offline directory-backed `Colab` stand-in for `--local-cpu` dry runs (never touches Google Colab)."""

    def __init__(self, content_dir: Path, **kw: Any) -> None:
        super().__init__(("local-cpu",), **kw)
        self.content_dir = Path(content_dir)
        self.content_dir.mkdir(parents=True, exist_ok=True)
        self.active_sessions: dict[str, dict[str, str]] = {}
        self.confirmed_stops: list[str] = []

    def _translate_remote(self, remote: str) -> Path:
        root = self.content_dir.resolve()
        norm = remote.replace("\\", "/").strip()
        if norm == "/content":
            return self.content_dir
        if norm.startswith("/content/"):
            rel = norm[len("/content/"):]
            dest = (self.content_dir / rel).resolve()
            if not dest.is_relative_to(root):
                raise ValueError("remote path escapes /content: %s" % remote)
            return dest
        if Path(remote).is_absolute():
            dest = Path(remote).resolve()
            if not dest.is_relative_to(root):
                raise ValueError("remote path escapes content root: %s" % remote)
            return dest
        dest = (self.content_dir / norm.lstrip("/")).resolve()
        if not dest.is_relative_to(root):
            raise ValueError("remote path escapes content root: %s" % remote)
        return dest

    def sessions(self, timeout: float = 30.0) -> CliResult:
        lines = [
            "[%s] local | Hardware: %s | Shape: %s | Variant: %s"
            % (name, info["card"], info["shape"], "DEFAULT" if info["card"] == "CPU" else "GPU")
            for name, info in sorted(self.active_sessions.items())
        ]
        return CliResult(0, "\n".join(lines) + ("\n" if lines else ""))

    def new_session(
        self,
        session: str,
        *,
        card: str,
        shape: Optional[str] = None,
        cli_flag: str = "--gpu",
        timeout: float = 180.0,
    ) -> CliResult:
        label = "High-RAM" if (card.upper() == "CPU" or shape == "high-mem") else "Standard"
        self.active_sessions[session] = {"card": card.upper(), "shape": label}
        return CliResult(0, "Started session %s (%s)\n" % (session, label))

    def upload(self, session: str, local: str, remote: str, timeout: float = 120.0) -> CliResult:
        if session not in self.active_sessions:
            return CliResult(1, "", "session %s not open" % session)
        dest = self._translate_remote(remote)
        if dest.parent != self.content_dir.resolve():
            return CliResult(1, "", "500 Server Error: parent directory does not exist for %s" % remote)
        shutil.copyfile(local, dest)
        return CliResult(0, "Uploaded %s\n" % remote)

    def exec_cell(
        self,
        session: str,
        source: str,
        env: Mapping[str, str] | None = None,
        timeout: float = 60.0,
    ) -> CliResult:
        if session not in self.active_sessions:
            return CliResult(1, "", "session %s not open" % session)
        merged = dict(env or {})
        with tempfile.TemporaryDirectory(prefix="colab-local-cell-") as tmp:
            cell = write_cell(Path(tmp), source, merged)
            saved_argv = self.argv
            self.argv = [sys.executable]
            try:
                return self.run([str(cell)], timeout)
            finally:
                self.argv = saved_argv

    def start_cell(
        self,
        session: str,
        source: str,
        env: Mapping[str, str] | None = None,
        timeout: float = 60.0,
    ) -> BackgroundCall:
        merged = dict(env or {})
        saved_argv = self.argv
        self.argv = [sys.executable]
        try:
            tmp = tempfile.TemporaryDirectory(prefix="colab-local-bg-")
            cell = write_cell(Path(tmp.name), source, merged)
            out_fh = (Path(tmp.name) / "out.txt").open("w", encoding="utf-8")
            err_fh = (Path(tmp.name) / "err.txt").open("w", encoding="utf-8")
            try:
                kwargs: dict[str, Any] = {"start_new_session": True} if os.name == "posix" else {}
                proc = subprocess.Popen(
                    [sys.executable, str(cell)],
                    stdin=subprocess.DEVNULL,
                    stdout=out_fh,
                    stderr=err_fh,
                    env=self.env,
                    **kwargs,
                )
            finally:
                out_fh.close()
                err_fh.close()
            return BackgroundCall(proc, tmp, time.monotonic() + max(0.0, float(timeout)))
        finally:
            self.argv = saved_argv

    def download(self, session: str, remote: str, local: str, timeout: float = 120.0) -> CliResult:
        _validate_download_paths(remote, local)
        try:
            src = self._translate_remote(remote)
            if not src.exists():
                return CliResult(1, "", "no such file: %s" % remote)
            if src.is_dir():
                return CliResult(1, "", "is a directory: %s" % remote)
            dst = Path(local)
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, dst)
            return CliResult(0, "")
        finally:
            if not self._skip_download_scrub:
                colab_cli.scrub_local(
                    local,
                    quarantine_dir=self.quarantine_dir,
                    base_dir=self._base_dir,
                    log=self.log,
                    on_quarantine=self.on_quarantine,
                )

    def download_unscrubbed(self, session: str, remote: str, local: str, timeout: float = 120.0) -> CliResult:
        _validate_download_paths(remote, local)
        src = self._translate_remote(remote)
        if not src.exists():
            return CliResult(1, "", "no such file: %s" % remote)
        if src.is_dir():
            return CliResult(1, "", "is a directory: %s" % remote)
        dst = Path(local)
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dst)
        return CliResult(0, "")

    def stop(self, session: str, timeout: float = 120.0) -> CliResult:
        self.active_sessions.pop(session, None)
        self.confirmed_stops.append(session)
        return CliResult(0, "Stopped %s\n" % session)

    def restart_kernel(self, session: str, timeout: float = 180.0) -> CliResult:
        return CliResult(0, "restarted\n")

    def usage(self, timeout: float = 60.0) -> CliResult:
        return CliResult(
            0,
            "Current balance: 100.00 compute units\nUsage rate: 0.26 / hr\nActive assignments: %d\n"
            % len(self.active_sessions),
        )


__all__ = ["LocalColab"]
