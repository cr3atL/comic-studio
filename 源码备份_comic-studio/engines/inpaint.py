import os
import threading
import cv2
import numpy as np

_LAMA_LOCK = threading.Lock()
_LAMA_MODEL = None
_LAMA_LOADED_PATH = None


def _imread_unicode(path, flags=cv2.IMREAD_COLOR):
    data = np.fromfile(path, dtype=np.uint8)
    return cv2.imdecode(data, flags)


def _imwrite_unicode(path, img, ext=".png"):
    ok, buf = cv2.imencode(ext, img)
    if not ok:
        raise RuntimeError(f"Failed to encode image: {path}")
    buf.tofile(path)


def _get_lama_model(model_path):
    global _LAMA_MODEL, _LAMA_LOADED_PATH
    with _LAMA_LOCK:
        if _LAMA_MODEL is not None and _LAMA_LOADED_PATH == model_path:
            return _LAMA_MODEL
        if not os.path.isfile(model_path):
            raise FileNotFoundError(f"未找到 LaMa 模型文件：{model_path}")
        import torch
        with open(model_path, "rb") as model_file:
            model = torch.jit.load(model_file, map_location="cpu")
        model.eval()
        _LAMA_MODEL = model
        _LAMA_LOADED_PATH = model_path
        return _LAMA_MODEL


def _pad_to_modulo(img, mod=8):
    h, w = img.shape[:2]
    out_h = ((h + mod - 1) // mod) * mod
    out_w = ((w + mod - 1) // mod) * mod
    pad_h = out_h - h
    pad_w = out_w - w
    if pad_h == 0 and pad_w == 0:
        return img, h, w
    if img.ndim == 3:
        padded = cv2.copyMakeBorder(img, 0, pad_h, 0, pad_w, cv2.BORDER_REFLECT)
    else:
        padded = cv2.copyMakeBorder(img, 0, pad_h, 0, pad_w, cv2.BORDER_CONSTANT, value=0)
    return padded, h, w


def inpaint_image(
    image_path,
    mask_bytes_or_array,
    output_path,
    model_path,
    engine="lama",
    crop_margin=128,
):
    """
    AI 无痕擦字 / 去水印：
    - engine="lama": 使用大尺寸 LaMa 模型（自动按涂抹区域裁剪上下文加速 CPU 推理）
    - engine="fast": 使用 OpenCV Telea 快速修补（毫秒级预览）
    """
    img_bgr = _imread_unicode(image_path, cv2.IMREAD_COLOR)
    if img_bgr is None:
        raise ValueError("无法读取原图")
    h, w = img_bgr.shape[:2]

    if isinstance(mask_bytes_or_array, (bytes, bytearray)):
        arr = np.frombuffer(mask_bytes_or_array, dtype=np.uint8)
        mask_raw = cv2.imdecode(arr, cv2.IMREAD_UNCHANGED)
    else:
        mask_raw = mask_bytes_or_array

    if mask_raw is None:
        raise ValueError("无法解析擦除蒙版")

    # 如果前端传入 RGBA 透明画布，优先取 Alpha 通道或亮度
    if mask_raw.ndim == 3 and mask_raw.shape[2] == 4:
        mask_gray = np.maximum(mask_raw[:, :, 3], cv2.cvtColor(mask_raw[:, :, :3], cv2.COLOR_BGR2GRAY))
    elif mask_raw.ndim == 3:
        mask_gray = cv2.cvtColor(mask_raw, cv2.COLOR_BGR2GRAY)
    else:
        mask_gray = mask_raw

    if mask_gray.shape[:2] != (h, w):
        mask_gray = cv2.resize(mask_gray, (w, h), interpolation=cv2.INTER_NEAREST)

    mask_bin = (mask_gray > 20).astype(np.uint8) * 255
    # 轻微膨胀 3px 保证文字边缘完全覆盖
    kernel = np.ones((5, 5), np.uint8)
    mask_bin = cv2.dilate(mask_bin, kernel, iterations=1)

    ys, xs = np.where(mask_bin > 0)
    if len(ys) == 0:
        _imwrite_unicode(output_path, img_bgr, ".png")
        return output_path

    if engine == "fast":
        result = cv2.inpaint(img_bgr, mask_bin, 5, cv2.INPAINT_TELEA)
        _imwrite_unicode(output_path, result, ".png")
        return output_path

    # LaMa 推理：围绕涂抹区域做上下文裁剪以大幅加速 CPU 推理
    y1 = max(0, int(ys.min()) - int(crop_margin))
    y2 = min(h, int(ys.max()) + int(crop_margin) + 1)
    x1 = max(0, int(xs.min()) - int(crop_margin))
    x2 = min(w, int(xs.max()) + int(crop_margin) + 1)

    crop_bgr = img_bgr[y1:y2, x1:x2]
    crop_mask = mask_bin[y1:y2, x1:x2]

    crop_rgb = cv2.cvtColor(crop_bgr, cv2.COLOR_BGR2RGB)
    pad_rgb, orig_h, orig_w = _pad_to_modulo(crop_rgb, 8)
    pad_mask, _, _ = _pad_to_modulo(crop_mask, 8)

    import torch
    img_t = torch.from_numpy(pad_rgb.astype(np.float32) / 255.0).permute(2, 0, 1).unsqueeze(0)
    mask_t = torch.from_numpy((pad_mask > 0).astype(np.float32)).unsqueeze(0).unsqueeze(0)

    model = _get_lama_model(model_path)
    with torch.no_grad():
        out_t = model(img_t, mask_t)
        if isinstance(out_t, (tuple, list)):
            out_t = out_t[0]
        out_np = out_t[0].permute(1, 2, 0).detach().cpu().numpy()
        out_np = np.clip(out_np * 255.0, 0, 255).astype(np.uint8)

    out_crop_bgr = cv2.cvtColor(out_np[:orig_h, :orig_w], cv2.COLOR_RGB2BGR)

    # 羽化融合回原图，仅替换蒙版区域
    result = img_bgr.copy()
    mask_bool = crop_mask > 0
    roi = result[y1:y2, x1:x2]
    roi[mask_bool] = out_crop_bgr[mask_bool]
    result[y1:y2, x1:x2] = roi

    _imwrite_unicode(output_path, result, ".png")
    return output_path
