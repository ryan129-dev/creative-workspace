"""查看当前三视图预设，或用一张角色原图制作定妆表并归入漫剧资产库。"""
import argparse
import http.client
import json
import re
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from urllib.parse import urlencode


def request(port, path, *, body=None, media=False):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
    headers = {}
    if isinstance(body, dict):
        body = json.dumps(body, ensure_ascii=False).encode()
        headers["Content-Type"] = "application/json"
    elif body is not None:
        headers["Content-Type"] = "application/octet-stream"
    try:
        conn.request("POST" if body is not None else "GET", path, body, headers)
        response = conn.getresponse()
        if response.status >= 300:
            detail = response.read(8192).decode(errors="replace")
            raise RuntimeError(f"{path.split('?')[0]} 返回 HTTP {response.status} {detail[:500]}")
        if media:
            limit = 20 * 1024 * 1024  # The studio's single-image import limit.
            raw = response.read(limit + 1)
            if len(raw) > limit:
                raise ValueError("图片超过漫剧资产库单张 20 MB 上限")
            return raw
        return json.loads(response.read())
    finally:
        conn.close()


def child_ports(studio_port):
    # The studio owns its engine as a direct child on an ephemeral loopback port.
    output = subprocess.check_output(
        ["lsof", "-nP", "-a", "-iTCP", "-sTCP:LISTEN", "-FpRn"], text=True, timeout=10
    )
    listeners = {}
    pid = parent = None
    for line in output.splitlines():
        if line.startswith("p"):
            pid, parent = line[1:], None
        elif line.startswith("R"):
            parent = line[1:]
        elif line.startswith("n127.0.0.1:"):
            listeners[int(line.rsplit(":", 1)[1])] = (pid, parent)
    if studio_port not in listeners:
        raise RuntimeError("无法定位本机漫剧创作台的监听进程")
    owner = listeners[studio_port][0]
    return [port for port, (_, parent) in listeners.items() if parent == owner]


def private_engine(studio):
    if request(studio, "/api/health").get("service") != "漫剧创作台":
        raise RuntimeError("当前端口没有运行漫剧创作台")
    ports = child_ports(studio)
    if not ports:
        # On a cold start this is how the studio itself initializes its providers.
        request(studio, "/api/providers")
        ports = child_ports(studio)
    if len(ports) != 1:
        raise RuntimeError("无法唯一定位漫剧私有生图引擎，请检查漫剧创作台的生图服务状态")
    return ports[0]


def load_preset(engine):
    catalog = request(engine, "/api/style-presets")
    for preset in catalog["presets"]:
        if preset["id"] == "three-view":
            if preset.get("kind") == "layout" and preset.get("sizeMode") == "1:1" and preset.get("prompt"):
                return preset
            break
    raise RuntimeError("私有引擎缺少方形 three-view 预设")


def identifier(value):
    if not re.fullmatch(r"[A-Za-z0-9-]{1,128}", value or ""):
        raise ValueError("资产或任务编号无效")
    return value


def submit(studio, engine, args):
    from server.image_provider import _reference

    name = args.name.strip()
    if not name or len(name) > 150 or "/" in name:
        raise ValueError("角色名须为 1 到 150 字，且不含斜杠")
    with tempfile.TemporaryDirectory() as directory:
        if args.image:
            source = args.image.expanduser()
        else:
            source = Path(directory) / "reference"
            source.write_bytes(request(studio, f"/api/media/{identifier(args.asset)}", media=True))
        reference = _reference(source)
    reference["name"] = name
    try:
        job = request(engine, "/api/jobs", body={
            "inputMode": "image-to-image", "recipe": "three-view", "references": [reference]
        })
        return identifier(job.get("id"))
    except (OSError, http.client.HTTPException, ValueError) as exc:
        raise RuntimeError("未取得有效提交回执，请先在私有引擎的 /api/jobs 核对任务再重试") from exc


def collect(studio, engine, job_id):
    from server.media import image_suffix, probe

    deadline = time.monotonic() + 900
    while True:
        job = request(engine, f"/api/jobs/{job_id}")
        state = job["status"]
        if state not in ("running", "queued"):
            break
        if time.monotonic() >= deadline:
            raise RuntimeError(f"任务仍在{state}，稍后用 collect {job_id} 接续")
        time.sleep(2)
    if state != "completed":
        raise RuntimeError(f"任务状态 {state}，{job.get('error') or '没有可归档的成片'}")
    if job["params"].get("stylePreset") != "three-view" or job["mode"] != "img2img":
        raise ValueError("该任务没有使用图生图三视图预设")
    raw = request(engine, f"/api/assets/{identifier(job.get('assetId'))}/image", media=True)
    suffix = image_suffix(raw)
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / ("sheet" + suffix)
        path.write_bytes(raw)
        size = probe(path, "image")
    if size["width"] != size["height"]:
        raise ValueError(f"成片为 {size['width']}×{size['height']}，不符合方形预设，已暂停归档")
    asset = str(uuid.uuid5(uuid.NAMESPACE_URL, f"manju:character-three-view:{job_id}"))
    query = urlencode({"name": job["title"] + suffix, "type": "角色", "requestId": asset})
    receipt = request(studio, "/api/assets/file?" + query, body=raw)
    if receipt.get("id") != asset:
        raise RuntimeError("归档回执与任务不符，请在角色资产库核对")
    return {**size, "title": job["title"], "assetId": asset, "url": f"http://127.0.0.1:{studio}/api/media/{asset}"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8791, help="漫剧创作台端口")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("preset", help="查看私有引擎当前使用的完整预设")
    generate = commands.add_parser("generate", help="制作并归档一张角色三视图")
    source = generate.add_mutually_exclusive_group(required=True)
    source.add_argument("--image", type=Path, help="本地角色参考图")
    source.add_argument("--asset", type=identifier, help="漫剧参考图资产 ID")
    generate.add_argument("--name", required=True, help="角色名，可含造型版本")
    commands.add_parser("collect", help="接续归档已有任务").add_argument("job", type=identifier)
    args = parser.parse_args()
    engine = private_engine(args.port)
    if args.command in ("generate", "preset"):
        preset = load_preset(engine)
        if args.command == "preset":
            print(preset["prompt"])
            return
    # Share the studio's reference conversion, file recognition and decode checks.
    sys.path.insert(0, str(Path.home() / "漫剧创作区" / "功能"))
    job_id = submit(args.port, engine, args) if args.command == "generate" else args.job
    print(json.dumps({"jobId": job_id}), flush=True)
    print(json.dumps(collect(args.port, engine, job_id), ensure_ascii=False))


if __name__ == "__main__":
    try:
        main()
    except (OSError, http.client.HTTPException, RuntimeError, ValueError, KeyError, ImportError, subprocess.SubprocessError) as exc:
        sys.exit(f"三视图：{exc}")
