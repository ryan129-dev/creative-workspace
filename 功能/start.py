"""Check environment, import existing image assets, and start Image Studio."""

from __future__ import annotations

import argparse
import re
import shutil
import subprocess
import sys
import threading
import webbrowser
from pathlib import Path

from server.app import DATA_ROOT, GENERATED_ASSETS_DIR, WORKSPACE_ROOT, create_server
from server.db import StudioDB
from server.workspace_lock import WorkspaceBusyError, own_workspace
from server.generator import find_node_binary
from server.importer import import_workspace_assets


def check_environment() -> list[str]:
    missing: list[str] = []
    if sys.version_info < (3, 10):
        missing.append("Python 3.10+")
    if not shutil.which("curl"):
        missing.append("curl")
    node_bin = shutil.which("node") or find_node_binary()
    if not Path(node_bin).is_file() and not shutil.which(node_bin):
        missing.append("node")
    else:
        version = subprocess.run([node_bin, "--version"], capture_output=True, text=True, check=True).stdout
        match = re.search(r"v(\d+)", version)
        if not match or int(match.group(1)) < 20:
            missing.append("Node.js 20+")
    return missing


def main() -> int:
    parser = argparse.ArgumentParser(description="Start Image Studio unified workbench locally")
    parser.add_argument("--port", type=int, default=8780)
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--no-open", action="store_true")
    parser.add_argument("--import-only", action="store_true")
    parser.add_argument("--skip-import", action="store_true")
    args = parser.parse_args()

    if not 1024 <= args.port <= 65535:
        parser.error("port must be 1024..65535")

    missing = check_environment()
    if missing:
        print("Missing requirements: " + ", ".join(missing), file=sys.stderr)
        return 1
    print("Environment ready: Python, Node.js and curl", flush=True)
    if args.check:
        return 0

    try:
        if args.import_only:
            with own_workspace(DATA_ROOT):
                db = StudioDB(DATA_ROOT / "studio.db", GENERATED_ASSETS_DIR, workspace_root=WORKSPACE_ROOT)
                stats = import_workspace_assets(db, WORKSPACE_ROOT)
                print(f"Imported workspace assets: {stats}", flush=True)
                return 0

        httpd, ctx = create_server(
            host="127.0.0.1",
            port=args.port,
            data_root=DATA_ROOT,
            workspace_root=WORKSPACE_ROOT,
            assets_dir=GENERATED_ASSETS_DIR,
        )
    except (WorkspaceBusyError, OSError) as exc:
        print(f"工作台启动失败，{exc}", file=sys.stderr)
        return 1

    try:
        if not args.skip_import:
            stats = import_workspace_assets(ctx.db, WORKSPACE_ROOT)
            print(
                f"Assets ready (inserted={stats['inserted']}, updated={stats['updated']}, skipped={stats['skipped']})",
                flush=True,
            )

        url = f"http://127.0.0.1:{args.port}/"
        print(f"Image Studio: {url}", flush=True)
        print("Ctrl+C to stop.", flush=True)
        if not args.no_open:
            threading.Timer(0.4, lambda: webbrowser.open(url)).start()
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
