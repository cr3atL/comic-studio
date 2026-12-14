import os
import re
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from PIL import Image

# 让 desktop/ 下的模块能导入根目录的 config 和 engines
ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from config import lama_command, load_settings
from diagnostics import LOGGER
from engines.inpaint import inpaint_image
from engines.upscaler import upscale_image
from engines.jianying import export_jianying_draft


def _run_lama(command, model, image_path, mask_png, output_path):
    # 只给 LaMa 写临时蒙版。所有文件在同一工作目录内，由同一个线程清理。
    with tempfile.TemporaryDirectory(prefix="lm-", dir=os.path.dirname(output_path)) as stage:
        mask = Path(stage) / "mask.png"
        result = Path(stage) / "out.png"
        mask.write_bytes(mask_png)
        # 旧版 torch 只能可靠地打开 ASCII 文件名，中文目录可通过 cwd 传入。
        model = Path(model)
        if not model.name.isascii():
            alias = Path(stage) / "model.pt"
            try:
                os.link(model, alias)
            except OSError:  # 不同盘符或不支持硬链接的文件系统
                shutil.copyfile(model, alias)
            model = alias
        proc = subprocess.run(
            [*command, os.path.abspath(image_path), str(mask), str(result), model.name, "lama"],
            cwd=str(model.parent),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=180,
            creationflags=0x08000000 if os.name == "nt" else 0,
        )
        if proc.returncode or not result.is_file():
            err = (proc.stderr or proc.stdout or "").strip()
            raise RuntimeError(f"LaMa 未生成结果（退出码 {proc.returncode}）: {err[-1200:]}")
        with Image.open(result) as repaired, Image.open(image_path) as source:
            if repaired.size != source.size:
                raise ValueError("LaMa 输出尺寸错误")
            repaired.load()
        os.replace(result, output_path)


def run_inpaint(image_path, mask_png, output_path, engine="lama"):
    """在擦除线程中执行，返回实际使用的引擎。output_path 是独立的编辑版本。"""
    if not os.path.isfile(image_path):
        raise FileNotFoundError(f"找不到待擦除的图片，请检查图片是否已移动：{image_path}")
    if not mask_png:
        raise ValueError("无法读取擦除蒙版，请重新涂抹。")
    if engine == "lama":
        cfg = load_settings()
        command = lama_command(cfg)
        if command:
            try:
                _run_lama(command, cfg["lama_model_path"], image_path, mask_png, output_path)
                return "lama"
            except (OSError, subprocess.SubprocessError, RuntimeError, ValueError):
                LOGGER.warning("LaMa failed; using OpenCV. worker=%s model=%s",
                               command[0], cfg["lama_model_path"], exc_info=True)
        else:
            LOGGER.warning("LaMa unavailable; using OpenCV. worker=%s model=%s",
                           cfg.get("lama_worker_exe"), cfg.get("lama_model_path"))

    # 快速模式使用便携包内的 OpenCV，无需外部 Python、torch 或 LaMa。
    inpaint_image(image_path, mask_png, output_path, model_path="", engine="fast")
    return "fast"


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
