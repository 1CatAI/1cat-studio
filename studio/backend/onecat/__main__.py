# SPDX-License-Identifier: LicenseRef-1Cat-Community-1.0
from __future__ import annotations

import argparse
import copy
import errno
import fcntl
import json
import logging
import os
import socket
import time
from pathlib import Path

log = logging.getLogger("onecat.server")


def _try_bind_socket(host: str, port: int) -> socket.socket:
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    sock = socket.socket(family, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.bind((host, port))
        sock.listen(2048)
        sock.set_inheritable(True)
        return sock
    except OSError:
        sock.close()
        raise


def bind_available_socket(
    host: str,
    preferred_port: int,
    *,
    allow_fallback: bool = True,
    max_attempts: int = 32,
) -> tuple[socket.socket, int]:
    """Bind preferred_port, or fall back to the next free port (8888 -> 8889 -> ...) on EADDRINUSE."""
    candidates = [preferred_port]
    if allow_fallback and preferred_port > 0:
        candidates.extend(
            p for p in range(preferred_port + 1, min(65536, preferred_port + 1 + max_attempts))
        )
        candidates.append(0)
    last_error: OSError | None = None
    for candidate in candidates:
        try:
            sock = _try_bind_socket(host, candidate)
            actual_port = int(sock.getsockname()[1])
            return sock, actual_port
        except OSError as exc:
            last_error = exc
            if exc.errno not in {errno.EADDRINUSE, errno.EACCES}:
                raise
    assert last_error is not None
    raise last_error


def _runtime_state_files(root: Path) -> list[Path]:
    paths = [root / "server.json"]
    run_dir = Path("/run/onecat-studio")
    if run_dir.is_dir() and os.access(run_dir, os.W_OK):
        paths.append(run_dir / "server.json")
    return paths


def _write_runtime_state(paths: list[Path], payload: dict) -> None:
    encoded = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    for path in paths:
        try:
            tmp = path.with_suffix(".json.tmp")
            tmp.write_text(encoded, encoding="utf-8")
            os.chmod(tmp, 0o644)
            os.replace(tmp, path)
        except OSError:
            pass


def _remove_runtime_state(paths: list[Path], expected_pid: int) -> None:
    for path in paths:
        try:
            if path.is_file():
                data = json.loads(path.read_text(encoding="utf-8"))
                if data.get("pid") == expected_pid:
                    path.unlink(missing_ok=True)
        except (OSError, ValueError):
            pass


class QuietPolling(logging.Filter):
    """Hide successful GETs, which are the UI's polling; keep writes and errors."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        return not (
            isinstance(args, tuple) and len(args) == 5 and args[1] == "GET" and args[4] < 400
        )


def log_config() -> dict:
    from uvicorn.config import LOGGING_CONFIG

    config = copy.deepcopy(LOGGING_CONFIG)
    config["filters"] = {"quiet_polling": {"()": QuietPolling}}
    config["loggers"]["uvicorn.access"]["filters"] = ["quiet_polling"]
    return config


def main():
    parser = argparse.ArgumentParser(description="1Cat Studio Linux inference workbench")
    parser.add_argument("--host")
    parser.add_argument("--port", type=int)
    parser.add_argument("--state-dir", type=Path)
    args = parser.parse_args()
    if args.state_dir:
        os.environ["ONECAT_STUDIO_HOME"] = str(args.state_dir.expanduser().resolve())
    from . import db
    from .config import initialize_paths

    root = initialize_paths()
    with (root / "manager.lock").open("a") as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            parser.error("A Studio manager already owns this state directory")
        import uvicorn

        from .app import create_app

        settings = db.settings()
        host = args.host or "0.0.0.0"
        os.environ["ONECAT_STUDIO_BIND_MODE"] = "explicit" if args.host else "auto"
        preferred_port = int(args.port or settings["port"] or 8888)
        allow_fallback = args.port is None and os.environ.get("ONECAT_STUDIO_STRICT_PORT") != "1"
        primary_sock, port = bind_available_socket(
            host, preferred_port, allow_fallback=allow_fallback
        )
        if port != preferred_port:
            log.warning(
                "Port %s is already in use; 1Cat Studio automatically switched to port %s",
                preferred_port,
                port,
            )
        os.environ["ONECAT_STUDIO_LISTEN_HOST"] = host
        os.environ["ONECAT_STUDIO_LISTEN_PORT"] = str(port)
        app = create_app()
        app.state.lan_api_only = args.host is None and settings["host"] == "127.0.0.1"
        app.state.listen_host = host
        app.state.listen_port = port
        runtime_files = _runtime_state_files(root)
        pid = os.getpid()
        _write_runtime_state(
            runtime_files,
            {
                "pid": pid,
                "host": host,
                "port": port,
                "preferred_port": preferred_port,
                "url": f"http://127.0.0.1:{port}",
                "started_at": time.time(),
            },
        )
        config = uvicorn.Config(
            app,
            host=host,
            port=port,
            log_config=log_config(),
            log_level="info",
            proxy_headers=False,
            timeout_graceful_shutdown=10,
        )
        server = uvicorn.Server(config)
        try:
            if os.environ.get("ONECAT_LOCAL_DESKTOP") == "1":
                from .agent.desktop import ADDRESS, PORT
                with primary_sock, socket.create_server((ADDRESS, PORT)) as local:
                    server.run(sockets=[primary_sock, local])
            else:
                with primary_sock:
                    server.run(sockets=[primary_sock])
        finally:
            _remove_runtime_state(runtime_files, pid)


if __name__ == "__main__":
    main()
