"""配套包入口。双击启动仪表盘和教练，带子命令时使用上游 CLI。"""
import os
from pathlib import Path
import socket
import subprocess
import sys
import time
from urllib.request import urlopen
import webbrowser

from gt7coach.cli import main

DASH = "http://127.0.0.1:8787"
COACH = "http://127.0.0.1:8788"


def launch(open_browser):
    root = Path(sys.executable).parent
    dashboard = root / "gt7-dashboard.exe"
    if not dashboard.is_file():
        raise RuntimeError("请将同一版本的 Dash 基础包和 Coach 配套包解压到同一目录。")
    for port in (8787, 8788):
        with socket.socket() as probe:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            probe.bind(("127.0.0.1", port))

    data = root / "data"
    data.mkdir(exist_ok=True)
    procs = []
    try:
        procs.append(subprocess.Popen(
            [dashboard, "--bind", "127.0.0.1", "--port", "8787", "--history", data,
             "--status", data / "status.json"], cwd=root,
            env={**os.environ, "GT7_COACH_UPSTREAM": COACH}))
        procs.append(subprocess.Popen(
            [sys.executable, "serve", "--bind", "127.0.0.1", "--port", "8788",
             "--dash", DASH, "--ui-state", data / "coach-ui.json"], cwd=root))
        deadline = time.monotonic() + 60
        while all(proc.poll() is None for proc in procs):
            try:
                with urlopen(DASH + "/api/v1/coach/tts/config", timeout=1) as response:
                    if response.headers.get_content_type() == "application/json":
                        break
            except OSError:
                pass
            if time.monotonic() >= deadline:
                raise RuntimeError("Dash 未能通过同源接口读取 Coach 设置，请检查两个包的版本。")
            time.sleep(0.25)
        else:
            raise RuntimeError("Dash 或 Coach 启动失败。")

        url = DASH + "/?coach=" + DASH
        print(url, flush=True)
        if open_browser:
            webbrowser.open(url)
        while all(proc.poll() is None for proc in procs):
            time.sleep(0.5)
        return next(proc.returncode for proc in procs if proc.returncode is not None)
    finally:
        for proc in procs:
            if proc.poll() is None:
                # Windows onefile 有引导进程及其子进程，需一并结束。
                subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                               stdout=subprocess.DEVNULL, check=False)
            proc.wait()


if __name__ == "__main__":
    if sys.argv[1:] not in ([], ["--no-browser"]):
        sys.exit(main())
    try:
        sys.exit(launch(not sys.argv[1:]))
    except KeyboardInterrupt:
        sys.exit(0)
    except (OSError, RuntimeError) as exc:
        print(exc, file=sys.stderr)
        sys.exit(1)
