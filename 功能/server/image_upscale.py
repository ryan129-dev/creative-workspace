"""Local AI super-resolution and output sizing for workbench image jobs."""

import shutil
import subprocess
import tempfile
import threading
from pathlib import Path

from server.db import detect_image_info


LONG_EDGES = {"2K": 2048, "4K": 4096, "8K": 8192}
# Square 8K images can require hundreds of megabytes of transient buffers.
_RESAMPLER = threading.BoundedSemaphore(1)


AI_MODEL = "realesrgan-x4plus"
_AI_RUNTIME = Path(__file__).resolve().parent / "vendor" / "realesrgan"
_NATIVE_SCALE = 4
# Bound the native 4x bitmap. Wide photos are processed in overlapping horizontal strips.
_MAX_STRIP_PIXELS = 1_500_000
_STRIP_OVERLAP = 32


def enlarge_image(raw: bytes, tier: str, *, require_larger: bool) -> tuple[bytes, str]:
    target = LONG_EDGES[tier]
    _, mime, width, height = detect_image_info(raw)
    decoders = {"image/png": "png", "image/jpeg": "mjpeg", "image/webp": "webp"}
    if mime not in decoders or not width or not height:
        raise ValueError("放大需要有效的 PNG、JPEG 或 WebP 图片")
    if max(width, height) >= target:
        if require_larger:
            raise ValueError(f"原图长边已达到 {max(width, height)} 像素，请选择更高档位")
        return raw, f"{width}x{height}"
    # Evaluate after FFmpeg applies the source orientation, including JPEG EXIF.
    scale = (f"scale=w='if(gte(iw,ih),{target},max(1,round(iw*{target}/ih)))':"
             f"h='if(gte(iw,ih),max(1,round(ih*{target}/iw)),{target})':flags=lanczos,setsar=1")
    result = _resample(raw, decoders[mime], scale)
    _, _, w, h = detect_image_info(result)
    if max(w, h) != target:
        raise ValueError("放大后的像素尺寸与所选档位不符")
    return result, f"{w}x{h}"


def _resample(raw, decoder, transform):
    binary = shutil.which("ffmpeg") or "/opt/homebrew/bin/ffmpeg"
    if not Path(binary).is_file():
        raise ValueError("本机缺少调整图片尺寸所需的 FFmpeg")
    with _RESAMPLER, tempfile.TemporaryDirectory(prefix="workbench-upscale-") as folder:
        out = Path(folder) / "output.png"
        try:
            subprocess.run([binary, "-hide_banner", "-loglevel", "error", "-xerror",
                            "-f", "image2pipe", "-c:v", decoder, "-i", "pipe:0",
                            "-filter_threads", "1", "-vf", transform, "-frames:v", "1",
                            "-threads", "1", "-compression_level", "3", str(out)],
                           input=raw, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                           check=True, timeout=180)
            return out.read_bytes()
        except (OSError, subprocess.SubprocessError) as exc:
            raise ValueError("本机图片放大失败，请检查原图和可用磁盘空间") from exc


def _run_image_command(command, *, timeout, stdout=subprocess.DEVNULL):
    try:
        subprocess.run(command, stdin=subprocess.DEVNULL, stdout=stdout, stderr=subprocess.PIPE,
                       check=True, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise ValueError("AI 超分处理超时，请稍后重试。") from exc
    except (OSError, subprocess.CalledProcessError) as exc:
        if isinstance(exc, subprocess.CalledProcessError) and b"invalid gpu device" in exc.stderr:
            raise ValueError("AI 超分无法访问 Mac 的图形处理器，请检查工作台的运行环境。") from exc
        raise ValueError("AI 超分处理失败，请检查原图、本机模型文件和可用磁盘空间。") from exc


def _face_regions(source):
    try:
        result = subprocess.run([_AI_RUNTIME / "face_regions", source], capture_output=True,
                                text=True, timeout=90, check=True)
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError("AI 超分无法读取本机人脸检测结果，请检查运行环境后重试。") from exc
    return [tuple(map(float, line.split())) for line in result.stdout.splitlines()]


def _portrait_reference(ffmpeg, source, folder, width, height):
    """Reduce isolated skin highlights and chroma speckles within detected face regions."""
    faces = _face_regions(source) if min(width, height) >= 32 else []
    if not faces:
        return source
    masks = []
    for x, y, w, h, *landmarks in faces:
        # Feather the face oval, including the forehead just above Vision's box.
        dx = f"(X/W-{x + w / 2:.7f})/{w * .57:.7f}"
        dy = f"(Y/H-{y + h * .43:.7f})/{h * .66:.7f}"
        oval = f"clip((1-({dx})^2-({dy})^2)*5,0,1)"
        for start in range(0, len(landmarks), 4):
            lx, ly, lw, lh = landmarks[start:start + 4]
            if not lw or not lh:
                continue
            ex = f"(X/W-{lx + lw/2:.7f})/{max(lw * .75, .0001):.7f}"
            ey = f"(Y/H-{ly + lh/2:.7f})/{max(lh * .95, .0001):.7f}"
            oval += f"*clip((({ex})^2+({ey})^2-0.55)*1.2,0,1)"
        masks.append(oval)
    coverage = masks[0]
    for mask in masks[1:]:
        coverage = f"max({coverage},{mask})"
    # Borrow surrounding skin colour for white glints. A neutral iris or dark lip
    # receives little correction through the brightness threshold below.
    warmth = "clip((cr(X,Y)-126)/9,0,1)*clip((136-cb(X,Y))/10,0,1)"
    # Estimate local illumination relative to a face, independent of photo resolution.
    radius = max(2, min(40, max(face[2] for face in faces) * width * .08))
    output = folder / "matte.png"
    guide_width = min(width, 640)
    filters = (
        "[0:v]format=yuv444p,split=3[base][local][guide];"
        f"[local]gblur=sigma={radius:.2f}[blur];"
        f"[guide]scale={guide_width}:-1,gblur=sigma=2,"
        f"geq=lum='255*({coverage})*{warmth}':cb=128:cr=128,format=yuv444p,extractplanes=y,scale={width}:{height},"
        "split=3[m0][m1][m2];[m0][m1][m2]mergeplanes=0x001020:yuv444p[mask];"
        "[base]split=2[orig][lit];"
        "[lit][blur]lut2=c0='x-clip((x-167)/38,0,1)*0.86*max(x-y-7,0)':c1=x:c2=x,bilateral=sigmaS=2.5:sigmaR=0.05:planes=6[soft];"
        "[orig][soft][mask]maskedmerge=planes=7,format=rgb24"
    )
    _run_image_command([*ffmpeg, "-i", source, "-filter_complex", filters, output], timeout=300)
    return output


def super_resolve_image(raw: bytes, tier: str) -> tuple[bytes, str]:
    return _super_resolve(raw, LONG_EDGES[tier])


def fit_generated_png(raw: bytes, size: tuple[int, int]) -> bytes:
    """Fill the requested canvas proportionally, cropping excess at the centre."""
    _, mime, width, height = detect_image_info(raw)
    if mime != "image/png" or not width or not height:
        raise ValueError("无法核对模型返回的 PNG 尺寸")
    if (width, height) == size:
        return raw
    w, h = size
    crop_w = max(1, min(width, round(height * w / h)))
    crop_h = max(1, min(height, round(width * h / w)))
    crop = f"crop={crop_w}:{crop_h}:exact=1"
    if crop_w < w or crop_h < h:
        return _super_resolve(raw, max(size), output_size=size, crop=crop)[0]
    return _resample(raw, "png", f"{crop},scale={w}:{h}:flags=lanczos,setsar=1")


def _super_resolve(raw, target, *, output_size=None, crop=None):
    ext, mime, width, height = detect_image_info(raw)
    if mime not in ("image/png", "image/jpeg", "image/webp") or not width or not height:
        raise ValueError("AI 超分需要有效的 PNG、JPEG 或 WebP 图片")
    if output_size is None and max(width, height) >= target:
        raise ValueError(f"原图长边已达到 {max(width, height)} 像素，请选择更高档位")
    ffmpeg = [shutil.which("ffmpeg") or "/opt/homebrew/bin/ffmpeg", "-v", "error", "-xerror",
              "-nostdin", "-y", "-filter_threads", "1", "-filter_complex_threads", "1"]
    engine = _AI_RUNTIME / "realesrgan-ncnn-vulkan"
    models = _AI_RUNTIME / "models"
    if not engine.is_file() or not all((models / f"{AI_MODEL}.{suffix}").is_file() for suffix in ("param", "bin")):
        raise ValueError("工作台缺少 Real-ESRGAN 超分模型或推理程序。")

    with _RESAMPLER, tempfile.TemporaryDirectory(prefix="workbench-ai-upscale-") as folder:
        root = Path(folder)
        source, normalized = root / f"input.{ext}", root / "normalized.png"
        source.write_bytes(raw)
        # Decode only the first frame and apply orientation before measuring and cropping.
        framing = ["-vf", crop] if crop else []
        _run_image_command([*ffmpeg, "-i", source, *framing, "-frames:v", "1", "-pix_fmt", "rgba", normalized], timeout=180)
        with normalized.open("rb") as file:
            _, _, width, height = detect_image_info(file.read(32))
        edge = max(width, height)
        out_w, out_h = output_size or (max(1, (width * target + edge // 2) // edge),
                                        max(1, (height * target + edge // 2) // edge))

        reference = _portrait_reference(ffmpeg, normalized, root, width, height)
        rgb = root / "enhanced.rgb"
        tile, enhanced = root / "strip.png", root / "enhanced.png"
        rows = max(1, _MAX_STRIP_PIXELS // width)
        with rgb.open("wb") as stream:
            for y in range(0, height, rows):
                end = min(y + rows, height)
                top, bottom = max(0, y - _STRIP_OVERLAP), min(height, end + _STRIP_OVERLAP)
                _run_image_command([*ffmpeg, "-i", normalized, "-vf", f"crop={width}:{bottom - top}:0:{top}",
                                    "-pix_fmt", "rgb24", tile], timeout=180)
                enhanced.unlink(missing_ok=True)
                _run_image_command([engine, "-i", tile, "-o", enhanced, "-m", models, "-n", AI_MODEL,
                                    "-s", str(_NATIVE_SCALE), "-t", "256"], timeout=1800)
                with enhanced.open("rb") as file:
                    if detect_image_info(file.read(32))[2:] != (width * _NATIVE_SCALE, (bottom - top) * _NATIVE_SCALE):
                        raise ValueError("AI 超分模型输出尺寸异常。")
                # Map shared strip boundaries to the same output row and discard overlap.
                first, last, start, stop = ((v * out_h + height // 2) // height for v in (top, bottom, y, end))
                transform = f"scale={out_w}:{last - first}:flags=lanczos,crop={out_w}:{stop - start}:0:{start - first}"
                _run_image_command([*ffmpeg, "-i", enhanced, "-vf", transform, "-frames:v", "1",
                                    "-pix_fmt", "rgb24", "-f", "rawvideo", "pipe:1"], timeout=180, stdout=stream)

        if rgb.stat().st_size != out_w * out_h * 3:
            raise ValueError("AI 超分输出不完整。")
        # Keep coverage from the original transparency mask, including semi-transparent pixels.
        size = f"{out_w}x{out_h}"
        output = root / "output.png"
        # Keep the reference colour and microtexture. Limit the positive luminance
        # residual so AI detail cannot turn into a new specular highlight.
        composite = (
            f"[1:v]scale={out_w}:{out_h}:flags=lanczos,format=yuv444p[base];"
            "[0:v]format=yuv444p[ai];"
            "[ai][base]lut2=c0='y+0.74*clip(x-y,-22,6+8*clip((165-y)/45,0,1))':c1=y:c2=y,format=rgb24[detail];"
            f"[2:v]alphaextract,scale={out_w}:{out_h}:flags=lanczos[a];"
            "[detail][a]alphamerge,format=rgba"
        )
        _run_image_command([*ffmpeg, "-f", "rawvideo", "-pix_fmt", "rgb24", "-video_size", size, "-i", rgb,
                            "-i", reference, "-i", normalized, "-filter_complex", composite, "-frames:v", "1",
                            "-compression_level", "3", output], timeout=300)
        result = output.read_bytes()
        if detect_image_info(result)[2:] != (out_w, out_h):
            raise ValueError("AI 超分输出尺寸与所选档位不符。")
        return result, size
