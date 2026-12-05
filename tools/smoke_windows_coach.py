"""从解压后的发行包启动两个冻结程序，并向固定版本的上游资源核对响应。"""
import argparse
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import time
from urllib.error import HTTPError
from urllib.request import urlopen
from zipfile import ZipFile


def fetch(origin, path):
    with urlopen(origin + path, timeout=3) as response:
        return response.headers.get_content_type(), response.read()


def verify(origin, pack, manifest):
    kind, body = fetch(origin, "/api/v1/coach/tts/config")
    settings = json.loads(body)
    assert kind == "application/json" and settings["config"]["voicepack_enabled"]
    assert settings["persist_configured"], "启动器必须提供可保存设置的文件"
    kind, body = fetch(origin, "/api/v1/coach/voicepack")
    served = json.loads(body)
    assert kind == "application/json" and served["enabled"]
    assert served["clips"] == manifest["clips"]
    filename = served["clips"]["clip/voice_on"]["file"]
    kind, audio = fetch(origin, served["clips_base_url"] + "/" + filename)
    assert kind == "audio/mpeg" and len(audio) > 0
    assert audio == (pack / "clips" / filename).read_bytes()
    print(f"{origin}：读取设置、{len(served['clips'])} 条清单记录及 {filename}（{len(audio)} 字节）成功", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dash_zip", type=Path)
    parser.add_argument("coach_zip", type=Path)
    parser.add_argument("upstream", type=Path)
    args = parser.parse_args()
    pack = args.upstream / "gt7coach/voicepacks/default"
    manifest = json.loads((pack / "manifest.json").read_text(encoding="utf-8"))
    with TemporaryDirectory(prefix="GT7 Windows smoke ") as directory:
        root = Path(directory)
        with ZipFile(args.dash_zip) as dash, ZipFile(args.coach_zip) as coach:
            assert {n for n in dash.namelist() if n.endswith(".exe")} == {
                "gt7-dashboard.exe", "gt7-recorder.exe", "gt7-decrypt.exe"}
            assert set(dash.namelist()).isdisjoint(coach.namelist())
            assert coach.read("LICENSE-gt7-coach.txt") == (args.upstream / "LICENSE").read_bytes()
            dash.extractall(root)
            coach.extractall(root)
        env = {k: v for k, v in os.environ.items() if not k.startswith("GT7_COACH_")}
        proc = subprocess.Popen([root / "gt7-coach.exe", "--no-browser"], cwd=root, env=env)
        try:
            for origin in ("http://127.0.0.1:8788", "http://127.0.0.1:8787"):
                deadline = time.monotonic() + 60
                while True:
                    if proc.poll() is not None:
                        raise RuntimeError(f"启动器提前退出，退出码 {proc.returncode}")
                    try:
                        verify(origin, pack, manifest)
                        break
                    except OSError as exc:
                        if isinstance(exc, HTTPError) and exc.code < 500:
                            raise
                        if time.monotonic() >= deadline:
                            raise
                        time.sleep(0.3)
            kind, body = fetch("http://127.0.0.1:8787", "/tts")
            assert kind == "text/html" and body
        finally:
            if proc.poll() is None:
                subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], check=True)
            proc.wait()


if __name__ == "__main__":
    main()
