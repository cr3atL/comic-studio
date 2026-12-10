import os
import re
import json
import shutil
import subprocess
import sys

# 让 desktop/ 下的模块能导入根目录的 config 和 engines
ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from config import load_settings
from diagnostics import LOGGER
from engines.upscaler import upscale_image
from engines.jianying import export_jianying_draft

LAMA_PYTHON_EXE = r"D:\ManHua\python-aiearser\python.exe"


def run_lama_inpaint_subprocess(image_path, mask_path, output_path, engine="lama"):
    r"""
    优先调用便携版内置的 tools/lama_worker/lama_worker.exe，
    开发模式回退到本机 D:\ManHua\python-aiearser\python.exe。
    """
    cfg = load_settings()
    model_path = cfg["lama_model_path"]
    worker_exe = cfg.get("lama_worker_exe") or ""
    model_dir = None
    if worker_exe and os.path.isfile(worker_exe):
        model_dir = os.path.dirname(os.path.abspath(model_path))
        cmd = [
            os.path.abspath(worker_exe),
            os.path.abspath(image_path),
            os.path.abspath(mask_path),
            os.path.abspath(output_path),
            os.path.basename(model_path),
            engine,
        ]
    else:
        cli_script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "run_lama_cli.py")
        cmd = [
            LAMA_PYTHON_EXE,
            cli_script,
            image_path,
            mask_path,
            output_path,
            model_path,
            engine,
        ]
    try:
        proc = subprocess.run(
            cmd,
            cwd=model_dir,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=180,
            creationflags=0x08000000 if os.name == "nt" else 0,
        )
    except subprocess.TimeoutExpired as exc:
        stderr = (exc.stderr or b"").decode("utf-8", errors="replace")
        LOGGER.error("LaMa process timed out; stderr=%s", stderr[-1800:])
        raise RuntimeError("LaMa 擦字进程等待超时，请查看诊断日志") from exc
    if proc.returncode != 0 or not os.path.isfile(output_path):
        err = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(f"AI 擦字失败（退出码 {proc.returncode}）: {err[-1200:]}")
    return output_path


def run_upscale(image_path, output_path, model_name="realesrgan-x4plus-anime", scale=4):
    cfg = load_settings()
    return upscale_image(
        image_path,
        output_path,
        exe_path=cfg["realesrgan_exe"],
        models_dir=cfg["realesrgan_models"],
        model_name=model_name,
        scale=scale,
    )


def parse_srt_file(srt_path):
    """解析 SRT 字幕文件，返回 [{text, start, end, duration}, ...]"""
    with open(srt_path, "r", encoding="utf-8-sig", errors="ignore") as f:
        raw = f.read().replace("\r\n", "\n")

    blocks = re.split(r"\n\s*\n", raw.strip())
    items = []
    ts_re = re.compile(
        r"(\d{2}):(\d{2}):(\d{2})[,.](\d{3})\s*-->\s*(\d{2}):(\d{2}):(\d{2})[,.](\d{3})"
    )

    def to_sec(h, m, s, ms):
        return int(h) * 3600 + int(m) * 60 + int(s) + int(ms) / 1000.0

    for blk in blocks:
        lines = [ln.strip() for ln in blk.split("\n") if ln.strip()]
        if len(lines) < 2:
            continue
        m = None
        ts_idx = -1
        for i, ln in enumerate(lines):
            m = ts_re.search(ln)
            if m:
                ts_idx = i
                break
        if not m:
            continue
        start = to_sec(*m.groups()[:4])
        end = to_sec(*m.groups()[4:])
        text = "\n".join(lines[ts_idx + 1 :]).strip()
        if text and end > start:
            items.append(
                {
                    "text": text,
                    "start": start,
                    "end": end,
                    "duration": round(end - start, 3),
                }
            )
    items.sort(key=lambda item: item["start"])
    if all(a["end"] <= b["start"] for a, b in zip(items, items[1:])):
        return items

    edges = sorted({edge for item in items for edge in (item["start"], item["end"])})
    normalized = []
    for start, end in zip(edges, edges[1:]):
        text = "\n".join(item["text"] for item in items if item["start"] <= start < item["end"])
        if text:
            normalized.append({"start": start, "end": end, "duration": round(end - start, 3), "text": text})
    return normalized
