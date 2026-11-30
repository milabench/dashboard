"""`dashboard dev`: the Flask API in debug mode (auto-reload) and the UI Vite dev server (HMR),
from a source checkout. Both logs are printed, prefixed with ``[api]`` and ``[ui]``.

Examples::

    dashboard dev
    dashboard dev --port 5001 --ui-port 5174
    dashboard dev --env-db        # keep DATABASE_URI / POSTGRES_* from the environment
"""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

from argklass.command import Command, newparser

PACKAGE_DIR = Path(__file__).resolve().parent.parent
UI_DIR = PACKAGE_DIR / "ui"

# Same local database as `make back`: a prod DSN in the environment must not reach the dev server
LOCAL_DB_ENV = {
    "POSTGRES_HOST": "localhost",
    "POSTGRES_PORT": "5432",
    "POSTGRES_DB": "milabench",
    "POSTGRES_USER": "milabench_write",
    "POSTGRES_PSWD": "1234",
    "POSTGRES_SSLMODE": "",
}


def _pump(stream, prefix, out):
    """Copy the lines of a child's output, prefixed"""
    for line in iter(stream.readline, ""):
        out.write(f"{prefix} {line}")
        out.flush()
    stream.close()


def api_command(host, port):
    return [
        sys.executable,
        "-m",
        "flask",
        "--app",
        "dashboard.server.view:main",
        "run",
        "--debug",
        "--host",
        host,
        "--port",
        str(port),
    ]


def ui_command(npm, host, ui_port):
    return [npm, "run", "dev", "--", "--host", host, "--port", str(ui_port), "--strictPort"]


def child_env(port, local_db=True):
    env = dict(os.environ)
    if local_db:
        env.pop("DATABASE_URI", None)
        env.update(LOCAL_DB_ENV)
    # the Vite proxy target (vite.config.ts), the API is always reached locally
    env["DASHBOARD_API_URL"] = f"http://localhost:{port}"
    env["PYTHONUNBUFFERED"] = "1"
    return env


def _signal(proc, sig):
    # each child leads its own process group: reach the Flask reloader child and Vite's esbuild too
    try:
        os.killpg(proc.pid, sig)
    except (OSError, ProcessLookupError):
        pass


def _stop(procs, timeout=10):
    for proc in procs:
        if proc.poll() is None:
            _signal(proc, signal.SIGINT)
    deadline = time.time() + timeout
    for proc in procs:
        try:
            proc.wait(max(0.1, deadline - time.time()))
        except subprocess.TimeoutExpired:
            _signal(proc, signal.SIGKILL)
            proc.wait()


def run_dev(host="127.0.0.1", port=5000, ui_port=5173, local_db=True, ui_dir=UI_DIR, out=None):
    """Run both children until Ctrl-C or one of them exits; returns the exit code"""
    out = out or sys.stdout
    ui_dir = Path(ui_dir)
    if not (ui_dir / "package.json").is_file():
        print(
            f"dashboard dev needs a source checkout: no UI found at {ui_dir}.\n"
            "Clone the repository and install it in editable mode.",
            file=sys.stderr,
        )
        return 2

    npm = shutil.which("npm")
    if npm is None:
        print("dashboard dev needs npm (Node.js) to run the UI dev server", file=sys.stderr)
        return 2

    env = child_env(port, local_db)

    if not (ui_dir / "node_modules").is_dir():
        print("[ui] node_modules missing, running npm install", file=out)
        result = subprocess.run([npm, "install"], cwd=ui_dir, env=env)
        if result.returncode != 0:
            print("[ui] npm install failed", file=sys.stderr)
            return result.returncode or 1

    children = [
        ("[api]", api_command(host, port), None),
        ("[ui]", ui_command(npm, host, ui_port), ui_dir),
    ]
    procs = []
    threads = []
    # Ctrl-C only asks to stop: a second one (or the one `uv run` forwards) must not cut the shutdown short
    stop = threading.Event()
    previous = signal.signal(signal.SIGINT, lambda *_: stop.set())
    try:
        for prefix, cmd, cwd in children:
            proc = subprocess.Popen(
                cmd,
                cwd=cwd,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
                start_new_session=True,
            )
            procs.append(proc)
            thread = threading.Thread(target=_pump, args=(proc.stdout, prefix, out), daemon=True)
            thread.start()
            threads.append(thread)

        # the UI first: editors (VS Code) offer to open the first URL they see
        print(f"dashboard dev: open the UI at http://{host}:{ui_port}", file=out)
        print(f"dashboard dev: API on http://{host}:{port} (proxied by the UI dev server)", file=out)
        if local_db:
            print(f"dashboard dev: local database {LOCAL_DB_ENV['POSTGRES_HOST']}:"
                  f"{LOCAL_DB_ENV['POSTGRES_PORT']}/{LOCAL_DB_ENV['POSTGRES_DB']}", file=out)
        out.flush()

        while not stop.is_set():
            for (prefix, _, _), proc in zip(children, procs, strict=True):
                code = proc.poll()
                if code is not None:
                    print(f"{prefix} exited with code {code}, stopping", file=sys.stderr)
                    _stop(procs)
                    return code or 1
            time.sleep(0.2)
        _stop(procs)
        return 0
    finally:
        _stop(procs)
        signal.signal(signal.SIGINT, previous)
        for thread in threads:
            thread.join(timeout=1)


class Dev(Command):
    """Development: the API with auto-reload and the UI dev server with hot reload."""

    name: str = "dev"

    @staticmethod
    def arguments(subparsers):
        parser = newparser(subparsers, Dev)
        parser.add_argument("--host", type=str, default="127.0.0.1", help="interface to listen on (127.0.0.1)")
        parser.add_argument("--port", type=int, default=5000, help="API port (5000)")
        parser.add_argument("--ui-port", type=int, default=5173, help="UI dev server port (5173)")
        parser.add_argument(
            "--env-db",
            action="store_true",
            help="use the database of the environment instead of the local Postgres of `make back`",
        )

    @staticmethod
    def execute(args):
        return run_dev(args.host, args.port, args.ui_port, local_db=not args.env_db)


COMMANDS = Dev
