"""`openlogfire serve | status | stop | open`."""

from __future__ import annotations

import argparse
import os
import webbrowser
from collections.abc import Sequence

from openlogfire import _viewer


def _status() -> tuple[bool, dict | None]:
    state = _viewer.read_state()
    return bool(state and _viewer.healthz_pid(state["ui_port"]) == state["pid"]), state


def main(argv: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="openlogfire")
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("serve", help="run the viewer in the foreground (like `traceviewer serve`)")
    sub.add_parser("status", help="show the background viewer")
    sub.add_parser("stop", help="stop the background viewer (the database is kept)")
    sub.add_parser("open", help="open the background viewer in a browser")
    cmd = p.parse_args(argv).command

    if cmd == "serve":
        from traceviewer.__main__ import main as serve

        # local-friendly defaults; any variable you set still wins
        os.environ.setdefault("OTLP_LISTEN_ADDR", "127.0.0.1:4318")
        os.environ.setdefault("UI_LISTEN_ADDR", f"127.0.0.1:{_viewer.DEFAULT_UI_PORT}")
        os.environ.setdefault("DB_PATH", str(_viewer._dir() / "traces.db"))
        return serve(["serve"])
    if cmd == "stop":
        result = _viewer.stop_viewer()
        print({"stopped": "openlogfire viewer stopped (data kept)", "not-running": "openlogfire viewer is not running",
               "not-ours": "recorded pid is not an openlogfire viewer; nothing stopped"}[result])
        return 0 if result != "not-ours" else 1
    running, state = _status()
    if cmd == "open":
        if not (running and state):
            print("openlogfire viewer is not running")
            return 1
        webbrowser.open(_viewer.ui_url(state))
        return 0
    if running and state:
        print(f"openlogfire viewer running: {_viewer.ui_url(state)} (pid {state['pid']}, ingest port "
              f"{state['ingest_port']}, db {state['db_path']})")
        return 0
    print("openlogfire viewer not running" + (f" (data in {state['db_path']})" if state else f" (data dir {_viewer.data_dir()})"))
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
