"""在独立的临时 Compose 项目里核对三种启动命令和两种存活探针。

仅使用指定的本地镜像。没有主机挂载和外部网络。只改变检查周期与重试次数，
不改变探针、请求超时和状态文件过期阈值。结束时释放本次创建的容器和测试卷。
"""

from __future__ import annotations

import argparse
import json
import subprocess
import tempfile
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DASH = "gt7-dashboard"
REC = "gt7-recorder"


def docker(*args: str) -> str:
    return subprocess.check_output(["docker", *args], text=True, cwd=ROOT, timeout=90).strip()


def _project(image: str, services: dict) -> dict:
    project = {"services": {}, "volumes": {"standalone": {}, "shared": {}}}
    for name in ("standalone", REC, DASH):
        source = services.get(name, {})
        health = dict(source.get("healthcheck", {}))
        health.update(interval="1s", retries=1, start_period="1s")
        volume = "standalone" if name == "standalone" else "shared"
        service = {
            "image": image,
            "network_mode": "none",
            "volumes": [volume + ":/data"],
            "healthcheck": health,
        }
        if "command" in source:
            service["command"] = source["command"]
        project["services"][name] = service
    return project


def _expect(ids, unhealthy=None):
    expected = {cid: "unhealthy" if name == unhealthy else "healthy" for name, cid in ids.items()}
    deadline = time.monotonic() + 35
    while time.monotonic() < deadline:
        containers = json.loads(docker("inspect", *ids.values()))
        health = {c["Id"]: c["State"].get("Health", {}) for c in containers}
        if all(
            health[cid].get("Status") == status
            and health[cid].get("Log")
            and (health[cid]["Log"][-1]["ExitCode"] == 0) == (status == "healthy")
            for cid, status in expected.items()
        ):
            print({name: health[cid]["Status"] for name, cid in ids.items()}, flush=True)
            return
        time.sleep(0.25)
    raise RuntimeError(f"等待容器状态超时 {health}")


def _signal(cid: str, service: str, sig: str):
    # 只暂停本次容器内的业务进程，tini 与 Docker 自身的健康检查继续运行。
    docker(
        "exec",
        cid,
        "python",
        "-c",
        """
import os, signal, sys
from pathlib import Path
pids = [p.parent.name for p in Path('/proc').glob('[0-9]*/cmdline')
        if p.read_bytes().split(b'\\0')[1:2] == [sys.argv[1].encode()]]
assert len(pids) == 1, pids
os.kill(int(pids[0]), getattr(signal, sys.argv[2]))
""",
        service + ".py",
        sig,
    )


def check(image: str):
    docker("image", "inspect", image)
    services = json.loads(docker("compose", "config", "--format", "json"))["services"]
    with tempfile.TemporaryDirectory() as stage:
        config = Path(stage) / "compose.json"
        project = _project(image, services)
        config.write_text(json.dumps(project), encoding="utf-8")
        cmd = ("compose", "-p", "gt7-check-" + uuid.uuid4().hex, "-f", str(config))
        try:
            docker(*cmd, "up", "-d", "--no-build", "--pull", "never")
            ids = {name: docker(*cmd, "ps", "-q", name) for name in project["services"]}
            if not all(ids.values()):
                raise RuntimeError(f"启动失败 {ids}")
            _expect(ids)
            for service in (DASH, REC):
                _signal(ids[service], service, "SIGSTOP")
                try:
                    if service == REC:
                        docker(
                            "exec",
                            ids[DASH],
                            "python",
                            "-c",
                            "import os; os.utime('/data/status.json', (1, 1))",
                        )
                    _expect(ids, unhealthy=service)
                finally:
                    _signal(ids[service], service, "SIGCONT")
                _expect(ids)
        finally:
            docker(*cmd, "down", "--volumes", "--timeout", "5")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("image", help="刚构建的本地镜像，例如 gt7-dash:ci")
    check(parser.parse_args().image)
