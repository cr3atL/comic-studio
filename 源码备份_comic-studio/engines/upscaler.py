import os
import subprocess

AVAILABLE_MODELS = [
    {"id": "realesrgan-x4plus-anime", "label": "动漫专用 4x (realesrgan-x4plus-anime)", "default_scale": 4},
    {"id": "realesrgan-x4plus", "label": "通用高清 4x (realesrgan-x4plus)", "default_scale": 4},
    {"id": "realesr-animevideov3", "label": "动漫视频极速版 (realesr-animevideov3)", "default_scale": 2},
]


def upscale_image(
    input_path,
    output_path,
    exe_path,
    models_dir,
    model_name="realesrgan-x4plus-anime",
    scale=4,
    tile_size=0,
):
    """调用本机 realesrgan-ncnn-vulkan.exe 进行 Vulkan GPU 加速超分"""
    if not os.path.isfile(exe_path):
        raise FileNotFoundError(f"未找到 Real-ESRGAN 可执行文件：{exe_path}")
    if not os.path.isdir(models_dir):
        raise FileNotFoundError(f"未找到 Real-ESRGAN 模型目录：{models_dir}")

    os.makedirs(os.path.dirname(output_path), exist_ok=True)
    scale = int(scale)
    if model_name in ("realesrgan-x4plus-anime", "realesrgan-x4plus"):
        scale = 4
    elif scale not in (2, 3, 4):
        scale = 2

    cmd = [
        exe_path,
        "-i",
        input_path,
        "-o",
        output_path,
        "-m",
        models_dir,
        "-n",
        model_name,
        "-s",
        str(scale),
        "-f",
        "png",
    ]
    if int(tile_size) > 0:
        cmd.extend(["-t", str(int(tile_size))])

    proc = subprocess.run(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="ignore",
        creationflags=0x08000000 if os.name == "nt" else 0,
    )
    if proc.returncode != 0 or not os.path.isfile(output_path):
        err_msg = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(f"Real-ESRGAN 超分失败 (code={proc.returncode}): {err_msg[:300]}")

    return output_path
