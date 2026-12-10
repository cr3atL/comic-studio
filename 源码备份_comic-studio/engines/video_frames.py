import os
import cv2
import numpy as np


def _imwrite_unicode(path, img, ext=".png"):
    ok, buf = cv2.imencode(ext, img)
    if not ok:
        raise RuntimeError(f"Failed to encode image: {path}")
    buf.tofile(path)


def _frame_signature(frame):
    """计算用于相似帧去重的紧凑指纹（灰度缩略图 + HSV 色彩直方图）"""
    small = cv2.resize(frame, (64, 64), interpolation=cv2.INTER_AREA)
    gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY).astype(np.float32) / 255.0
    hsv = cv2.cvtColor(small, cv2.COLOR_BGR2HSV)
    hist = cv2.calcHist([hsv], [0, 1], None, [16, 16], [0, 180, 0, 256])
    cv2.normalize(hist, hist)
    return gray, hist


def _is_similar(sig_a, sig_b, similarity_threshold=0.92):
    gray_a, hist_a = sig_a
    gray_b, hist_b = sig_b
    # 结构像素相似度 (1 - MAE)
    pixel_sim = 1.0 - float(np.mean(np.abs(gray_a - gray_b)))
    # 色彩直方图相关性
    hist_sim = float(cv2.compareHist(hist_a, hist_b, cv2.HISTCMP_CORREL))
    combined = 0.65 * pixel_sim + 0.35 * max(0.0, hist_sim)
    return combined >= float(similarity_threshold)


def extract_video_frames(
    video_path,
    output_dir,
    sample_fps=1.0,
    dedup=True,
    similarity_threshold=0.92,
    max_frames=120,
    prefix="frame",
):
    """
    视频抽帧与相似帧去重：
    - sample_fps: 每秒采样帧数（如 1.0 表示每秒抽 1 帧，2.0 表示每 0.5 秒抽 1 帧）
    - dedup: 是否开启相似帧去重
    - similarity_threshold: 相似度阈值（0.80~0.99，越高越严格/保留更多帧）
    """
    os.makedirs(output_dir, exist_ok=True)
    cap = cv2.VideoCapture(video_path)
    if not cap.isOpened():
        raise ValueError("无法打开视频文件，请确认路径和视频格式是否正确")

    video_fps = cap.get(cv2.CAP_PROP_FPS) or 25.0
    total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
    duration = total_frames / video_fps if video_fps > 0 else 0.0
    step = max(1, int(round(video_fps / max(0.1, float(sample_fps)))))

    saved = []
    last_sig = None
    frame_idx = 0
    out_idx = 1

    try:
        while True:
            ret, frame = cap.read()
            if not ret:
                break
            if frame_idx % step == 0:
                sig = _frame_signature(frame)
                if (not dedup) or (last_sig is None) or (not _is_similar(last_sig, sig, similarity_threshold)):
                    out_path = os.path.join(output_dir, f"{prefix}_{out_idx:03d}.png")
                    _imwrite_unicode(out_path, frame, ".png")
                    saved.append(
                        {
                            "path": out_path,
                            "filename": os.path.basename(out_path),
                            "timestamp": round(frame_idx / video_fps, 2),
                            "width": int(frame.shape[1]),
                            "height": int(frame.shape[0]),
                        }
                    )
                    last_sig = sig
                    out_idx += 1
                    if out_idx > int(max_frames):
                        break
            frame_idx += 1
    finally:
        cap.release()

    return {
        "video_fps": round(video_fps, 2),
        "duration": round(duration, 2),
        "total_frames": total_frames,
        "extracted_count": len(saved),
        "frames": saved,
    }
