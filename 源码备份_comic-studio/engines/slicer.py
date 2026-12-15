import os
import numpy as np
from PIL import Image


SENSITIVITY_PRESETS = {
    "loose": {
        "label": "宽松（保留大图/长镜）",
        "std_thresh": 5.0,
        "edge_thresh": 1.6,
        "min_gutter": 16,
        "min_height": 240,
        "max_height": 2600,
    },
    "standard": {
        "label": "标准（推荐·适配韩漫/条漫）",
        "std_thresh": 8.0,
        "edge_thresh": 2.4,
        "min_gutter": 9,
        "min_height": 150,
        "max_height": 2200,
    },
    "fine": {
        "label": "精细（紧缝也切分）",
        "std_thresh": 11.5,
        "edge_thresh": 3.4,
        "min_gutter": 5,
        "min_height": 100,
        "max_height": 1800,
    },
}


def _to_rgb_array(img_or_arr):
    if isinstance(img_or_arr, np.ndarray):
        arr = img_or_arr
        if arr.ndim == 2:
            arr = np.stack([arr, arr, arr], axis=-1)
        elif arr.shape[2] == 4:
            arr = arr[:, :, :3]
        return np.ascontiguousarray(arr, dtype=np.uint8)
    if isinstance(img_or_arr, Image.Image):
        return np.asarray(img_or_arr.convert("RGB"), dtype=np.uint8)
    raise TypeError(f"Unsupported image type: {type(img_or_arr)}")


def _row_metrics_chunked(arr, chunk_rows=4000, inset_x=True):
    """
    分块计算每行 RGB 最大标准差、横向边缘均值与亮度均值（低内存，支持超长条漫）。
    inset_x=True 时自动向内缩进左右各约 2%（6~16px），彻底免疫网页深色背景与漫画白边交界处的 1~3px 抗锯齿阴影干扰。
    """
    h, w = arr.shape[:2]
    if inset_x and w >= 100:
        mx = min(16, max(5, w // 45))
        work = arr[:, mx : w - mx, :]
    else:
        work = arr
    ww = work.shape[1]
    step = max(1, ww // 360)
    row_std = np.empty(h, dtype=np.float32)
    row_edge = np.empty(h, dtype=np.float32)
    row_mean = np.empty((h, 3), dtype=np.float32)

    for y0 in range(0, h, chunk_rows):
        y1 = min(h, y0 + chunk_rows)
        sub = work[y0:y1, ::step, :].astype(np.float32)
        row_mean[y0:y1] = np.mean(sub, axis=1)
        # 三个通道标准差取最大值：纯白/纯黑/纯色行都很小，有彩色文字/画面的行会显著偏大
        row_std[y0:y1] = np.max(np.std(sub, axis=1), axis=1)
        gray = 0.299 * sub[:, :, 0] + 0.587 * sub[:, :, 1] + 0.114 * sub[:, :, 2]
        if gray.shape[1] > 1:
            row_edge[y0:y1] = np.mean(np.abs(np.diff(gray, axis=1)), axis=1)
        else:
            row_edge[y0:y1] = 0.0

    return row_std, row_edge, row_mean


def _col_metrics(arr, inset_y=True):
    """计算每列 RGB 最大标准差、纵向边缘均值与颜色均值。"""
    h, w = arr.shape[:2]
    if inset_y and h >= 80:
        my = min(10, max(3, h // 45))
        work = arr[my : h - my, :, :]
    else:
        work = arr
    wh = work.shape[0]
    step = max(1, wh // 360)
    sub = work[::step, :, :].astype(np.float32)
    col_mean = np.mean(sub, axis=0)
    col_std = np.max(np.std(sub, axis=0), axis=1)
    gray = 0.299 * sub[:, :, 0] + 0.587 * sub[:, :, 1] + 0.114 * sub[:, :, 2]
    if gray.shape[0] > 1:
        col_edge = np.mean(np.abs(np.diff(gray, axis=0)), axis=0)
    else:
        col_edge = np.zeros(w, dtype=np.float32)
    return col_std, col_edge, col_mean


def _find_contiguous_runs(mask, min_len):
    """返回布尔数组中连续为 True 且长度 >= min_len 的区间列表 [(start, end), ...]。"""
    n = len(mask)
    if n == 0:
        return []
    padded = np.concatenate(([False], mask, [False]))
    diff = np.diff(padded.astype(np.int8))
    starts = np.where(diff == 1)[0]
    ends = np.where(diff == -1)[0]
    runs = []
    for s, e in zip(starts, ends):
        if (e - s) >= min_len:
            runs.append((int(s), int(e)))
    return runs


def detect_comic_column_bounds(img_or_arr, col_hint=None):
    """
    自动识别网页截图中漫画主体条漫的左右 X 范围 [x1, x2]，
    剔除浏览器两侧深色/浅色留白、滚动条与孤立小悬浮按钮。
    """
    arr = _to_rgb_array(img_or_arr)
    h, w = arr.shape[:2]
    if w < 80 or h < 40:
        return 0, w

    # 如果调用方传入了来自网页 DOM <img> 的有效列宽参考，先做边界校验
    if col_hint is not None:
        hx1, hx2 = int(col_hint[0]), int(col_hint[1])
        hx1 = max(0, min(w - 2, hx1))
        hx2 = max(hx1 + 2, min(w, hx2))
        if (hx2 - hx1) >= max(160, int(w * 0.25)):
            return hx1, hx2

    # 排除最右侧约 16px 的滚动条区域进行采样判断
    scan_w = w - 16 if w > 300 else w
    sub_arr = arr[:, :scan_w, :]
    col_std, col_edge, col_mean = _col_metrics(sub_arr)

    # 估计左右外侧网页背景色
    edge_n = max(4, min(14, scan_w // 20))
    bg_left = np.median(col_mean[:edge_n], axis=0)
    bg_right = np.median(col_mean[scan_w - edge_n : scan_w], axis=0)

    # 某列属于有效漫画内容：方差足够，或边缘梯度足够，或颜色明显区别于两侧网页背景
    dist_l = np.max(np.abs(col_mean - bg_left), axis=1)
    dist_r = np.max(np.abs(col_mean - bg_right), axis=1)
    bg_dist = np.minimum(dist_l, dist_r)

    # 同时检查每列有多少比例的行与背景不同（过滤 40x40 的小悬浮按钮）
    step_y = max(1, h // 240)
    sample = sub_arr[::step_y, :, :].astype(np.float32)
    diff_l = np.max(np.abs(sample - bg_left[None, None, :]), axis=2) > 12.0
    diff_r = np.max(np.abs(sample - bg_right[None, None, :]), axis=2) > 12.0
    active_ratio = np.mean(diff_l & diff_r, axis=0)

    is_content = (
        ((col_std > 7.0) | (col_edge > 2.2) | (bg_dist > 14.0))
        & (active_ratio > 0.08)
    )

    # 允许列内出现很窄的纵向留白缝（<= 14px）桥接，但不桥接离漫画很远的悬浮图标
    runs = _find_contiguous_runs(is_content, min_len=24)
    if not runs:
        return 0, scan_w

    # 合并间距 <= 24px 的相邻内容段
    merged = [list(runs[0])]
    for s, e in runs[1:]:
        if s - merged[-1][1] <= 24:
            merged[-1][1] = e
        else:
            merged.append([s, e])

    # 选取最宽且居中度最好的主漫画栏
    center_x = scan_w * 0.5
    best = max(
        merged,
        key=lambda seg: (seg[1] - seg[0]) - 0.15 * abs((seg[0] + seg[1]) * 0.5 - center_x),
    )
    x1, x2 = int(best[0]), int(best[1])
    if (x2 - x1) < max(160, int(w * 0.22)):
        return 0, scan_w
    return max(0, x1), min(w, x2)


def _tight_trim_box(arr, x1, y1, x2, y2, std_thresh=8.0, edge_thresh=2.4, pad=2):
    """
    紧贴画面四边裁掉外围纯白/纯黑/纯色留白边。
    使用「边缘颜色跟随」机制：只裁与最外缘留白颜色接近的行/列，避免误伤画面内的纯黑夜空或纯白天空。
    """
    sub = arr[y1:y2, x1:x2]
    sh, sw = sub.shape[:2]
    if sh < 20 or sw < 20:
        return x1, y1, x2, y2

    r_std, r_edge, r_mean = _row_metrics_chunked(sub)
    uniform_r = (r_std <= std_thresh) & (r_edge <= edge_thresh)

    top = 0
    if uniform_r[0]:
        bg_top = r_mean[0]
        while top < sh - 16 and uniform_r[top] and np.max(np.abs(r_mean[top] - bg_top)) <= 22.0:
            top += 1

    bot = sh
    if uniform_r[-1]:
        bg_bot = r_mean[-1]
        while bot > top + 16 and uniform_r[bot - 1] and np.max(np.abs(r_mean[bot - 1] - bg_bot)) <= 22.0:
            bot -= 1

    ny1 = y1 + max(0, top - pad)
    ny2 = y1 + min(sh, bot + pad)
    if ny2 - ny1 < 16:
        ny1, ny2 = y1, y2

    sub2 = arr[ny1:ny2, x1:x2]
    c_std, c_edge, c_mean = _col_metrics(sub2)
    uniform_c = (c_std <= std_thresh) & (c_edge <= edge_thresh)

    left = 0
    if uniform_c[0]:
        bg_l = c_mean[0]
        while left < sw - 16 and uniform_c[left] and np.max(np.abs(c_mean[left] - bg_l)) <= 22.0:
            left += 1

    right = sw
    if uniform_c[-1]:
        bg_r = c_mean[-1]
        while right > left + 16 and uniform_c[right - 1] and np.max(np.abs(c_mean[right - 1] - bg_r)) <= 22.0:
            right -= 1

    nx1 = x1 + max(0, left - pad)
    nx2 = x1 + min(sw, right + pad)
    if nx2 - nx1 < 24:
        nx1, nx2 = x1, x2

    return int(nx1), int(ny1), int(nx2), int(ny2)


def _framed_gap(strip, start, end):
    """Require visible boundaries on both sides, not just empty space between subjects."""
    if start == 0 or end >= len(strip):
        return False
    stride = max(1, strip.shape[1] // 256)
    reference = strip[(start + end) // 2, ::stride].astype(np.int16)
    for band in (strip[max(0, start-5):start], strip[end:end+5]):
        delta = np.abs(band[:, ::stride].astype(np.int16) - reference)
        if np.mean(delta.max(axis=(0, 2)) > 24) < .52:
            return False
    return True


def _split_side_by_side(arr, x1, y1, x2, y2, std_thresh=8.0, edge_thresh=2.4, *, framed_only=False):
    """
    检测同一横带内是否存在左右并排两格/多格（中间有清晰纯色竖向分格缝），
    若有则返回拆分并各自紧贴裁边后的矩形列表，否则返回单个矩形。
    """
    bw = x2 - x1
    bh = y2 - y1
    if bw < 320 or bh < 110:
        return [(x1, y1, x2, y2)]

    sub = arr[y1:y2, x1:x2]
    c_std, c_edge, c_mean = _col_metrics(sub)
    # 竖向分格缝通常是纯白(>232)或纯黑(<24)，或高度方向几乎无变化
    is_bright_or_dark = (np.min(c_mean, axis=1) >= 228.0) | (np.max(c_mean, axis=1) <= 28.0)
    is_vgutter = (c_std <= std_thresh) & (c_edge <= edge_thresh) & is_bright_or_dark

    margin = max(60, int(bw * 0.20))
    inner = np.zeros(bw, dtype=bool)
    inner[margin : bw - margin] = is_vgutter[margin : bw - margin]
    vruns = _find_contiguous_runs(inner, min_len=7)
    if not vruns:
        return [(x1, y1, x2, y2)]

    cuts = [0]
    for s, e in vruns:
        if framed_only and not _framed_gap(sub.transpose(1, 0, 2), s, e):
            continue
        mid = (s + e) // 2
        if mid - cuts[-1] >= max(120, int(bw * 0.20)):
            cuts.append(mid)
    if bw - cuts[-1] < max(120, int(bw * 0.20)):
        if len(cuts) > 1:
            cuts[-1] = bw
        else:
            return [(x1, y1, x2, y2)]
    else:
        cuts.append(bw)

    if len(cuts) <= 2:
        return [(x1, y1, x2, y2)]

    boxes = []
    for i in range(len(cuts) - 1):
        sx1 = x1 + cuts[i]
        sx2 = x1 + cuts[i + 1]
        if framed_only:
            boxes.append((sx1, y1, sx2, y2))
            continue
        tx1, ty1, tx2, ty2 = _tight_trim_box(arr, sx1, y1, sx2, y2, std_thresh, edge_thresh)
        if (tx2 - tx1) >= 100 and (ty2 - ty1) >= 70:
            boxes.append((tx1, ty1, tx2, ty2))
    return boxes if len(boxes) >= 2 else [(x1, y1, x2, y2)]


def _classify_panel_quality(sub_arr):
    """
    自动判断切出来的单格是否是有效漫画画面，还是疑似纯色过渡/碎条/无效广告横幅。
    返回 (recommended: bool, tag: str)。
    """
    h, w = sub_arr.shape[:2]
    if h < 85 or w < 110:
        return False, "过小碎片"

    if (w / max(1, h)) > 5.2 and h < 150:
        return False, "疑似横幅/分割条"

    step_y = max(1, h // 120)
    step_x = max(1, w // 120)
    sample = sub_arr[::step_y, ::step_x, :].astype(np.float32)
    gray = 0.299 * sample[:, :, 0] + 0.587 * sample[:, :, 1] + 0.114 * sample[:, :, 2]

    overall_std = float(np.std(gray))
    gx = np.abs(np.diff(gray, axis=1))
    gy = np.abs(np.diff(gray, axis=0))
    edge_density = float(np.mean(gx > 10.0) * 0.5 + np.mean(gy > 10.0) * 0.5)

    if overall_std < 9.5 and edge_density < 0.015:
        return False, "疑似纯色过渡"
    if edge_density < 0.008 and overall_std < 18.0:
        return False, "画面信息极少"

    return True, ""


def detect_visible_panels(img_or_arr, col_hint=None, sensitivity="standard", split_side_by_side=True):
    """
    专为 F3「智能吸格点截」设计：
    在 ~10-20ms 内识别当前冻结浏览器画面中所有可见漫画分镜格，
    返回按从上到下、从左到右排列的精确像素框列表 [(x1, y1, x2, y2), ...]。
    """
    arr = _to_rgb_array(img_or_arr)
    h, w = arr.shape[:2]
    if h < 40 or w < 60:
        return []

    preset = SENSITIVITY_PRESETS.get(sensitivity, SENSITIVITY_PRESETS["standard"])
    std_t = preset["std_thresh"]
    edge_t = preset["edge_thresh"]

    cx1, cx2 = detect_comic_column_bounds(arr, col_hint=col_hint)
    strip = arr[:, cx1:cx2]
    r_std, r_edge, _ = _row_metrics_chunked(strip)
    is_gutter = (r_std <= std_t) & (r_edge <= edge_t)

    # 在单屏吸格中，允许更精细的 6px 缝隙，直接提取非留白内容区间（避免白缝接黑缝粘连）
    gutters = _find_contiguous_runs(is_gutter, min_len=6)
    gutter_mask = np.zeros(h, dtype=bool)
    for gs, ge in gutters:
        gutter_mask[gs:ge] = True
    content_runs = _find_contiguous_runs(~gutter_mask, min_len=24)
    if not content_runs:
        content_runs = [(0, h)]

    boxes = []
    for by1, by2 in content_runs:
        if by2 - by1 < 36:
            continue
        tx1, ty1, tx2, ty2 = _tight_trim_box(arr, cx1, by1, cx2, by2, std_t, edge_t, pad=2)
        if (tx2 - tx1) < 80 or (ty2 - ty1) < 44:
            continue
        # 过滤纯白/纯黑无内容空带
        sub = arr[ty1:ty2, tx1:tx2]
        if float(np.std(sub[:: max(1, (ty2 - ty1) // 60), :: max(1, (tx2 - tx1) // 60)])) < 6.5:
            continue
        if split_side_by_side:
            boxes.extend(_split_side_by_side(arr, tx1, ty1, tx2, ty2, std_t, edge_t))
        else:
            boxes.append((tx1, ty1, tx2, ty2))

    # 若整个屏幕是一张无留白的大跨图，返回整个漫画主栏紧贴框
    if not boxes:
        tx1, ty1, tx2, ty2 = _tight_trim_box(arr, cx1, 0, cx2, h, std_t, edge_t, pad=0)
        if (tx2 - tx1) >= 80 and (ty2 - ty1) >= 44:
            boxes.append((tx1, ty1, tx2, ty2))
        else:
            boxes.append((cx1, 0, cx2, h))

    return boxes


def find_panel_at_point(boxes, px, py):
    """在预检测的 boxes 列表中查找鼠标 (px, py) 命中或最近的漫画分镜格。"""
    if not boxes:
        return None
    # 1. 优先精确命中内部（若重叠取面积最小的）
    inside = [b for b in boxes if b[0] <= px <= b[2] and b[1] <= py <= b[3]]
    if inside:
        return min(inside, key=lambda b: (b[2] - b[0]) * (b[3] - b[1]))

    # 2. 若鼠标停在两格之间的留白缝中，找距离最近的一格
    best = None
    best_dist = 1e9
    for b in boxes:
        dx = max(b[0] - px, 0, px - b[2])
        dy = max(b[1] - py, 0, py - b[3])
        d = dx * dx + dy * dy
        if d < best_dist:
            best_dist = d
            best = b
    return best


def iter_scroll_strips(frames, scroll_deltas_px=None, dpr=1.0):
    """Yield each nonoverlapping strip, keeping only the current and previous frame."""
    images = iter(frames)
    first = next(images, None)
    if first is None:
        raise ValueError("没有可拼接的截图帧")
    first = _to_rgb_array(first)
    w = first.shape[1]

    # 仅使用中间 76% 宽度做重叠匹配，天然免疫左右角落的悬浮按钮/水印图标
    mx1 = int(w * 0.12)
    mx2 = max(mx1 + 32, int(w * 0.88))
    x_step = max(1, (mx2 - mx1) // 220)

    def _to_strip_gray(a):
        s = a[:, mx1:mx2:x_step, :].astype(np.float32)
        return 0.299 * s[:, :, 0] + 0.587 * s[:, :, 1] + 0.114 * s[:, :, 2]

    prev_g = _to_strip_gray(first)
    yield first

    for index, frame in enumerate(images):
        curr = _to_rgb_array(frame)
        if curr.shape[1] != w:
            h, cw = curr.shape[:2]
            image = Image.fromarray(curr).resize(
                (w, max(1, round(h * w / cw))), Image.Resampling.BILINEAR,
            )
            curr = np.asarray(image, dtype=np.uint8)
        ch = curr.shape[0]
        ph = prev_g.shape[0]
        curr_g = _to_strip_gray(curr)

        expected_shift = None
        if scroll_deltas_px is not None and index < len(scroll_deltas_px):
            distance = scroll_deltas_px[index]
            if distance is not None and distance > 0:
                expected_shift = round(float(distance) * float(dpr))
        if expected_shift is None and ph == ch and float(np.mean(np.abs(prev_g - curr_g))) < 1.0:
            continue

        chosen_ov = None
        max_ov = min(ph, ch) - 1

        if expected_shift is not None:
            if expected_shift >= ph:
                chosen_ov = 0
            else:
                ov_exp = max(0, min(max_ov, ph - expected_shift))
                # 在实测期望重叠 ±28px 窗口内做像素级精确对齐
                lo = max(24, ov_exp - 28)
                hi = min(max_ov, ov_exp + 28)
                if lo <= hi:
                    # 取重叠区纹理标准差判断是否为纯白/纯黑留白
                    ref_band = prev_g[ph - ov_exp : ph] if ov_exp >= 24 else prev_g[-24:]
                    if float(np.std(ref_band)) < 4.5:
                        # 纯色留白带：直接信任实测滚动步长，零漂移
                        chosen_ov = ov_exp
                    else:
                        best_ov = ov_exp
                        best_score = 1e9
                        best_mae = 1e9
                        for ov in range(lo, hi + 1):
                            # 为兼顾速度与精度，大重叠区均匀采样最多 160 行比较
                            row_step = max(1, ov // 160)
                            a_band = prev_g[ph - ov : ph : row_step]
                            b_band = curr_g[0:ov:row_step]
                            n = min(a_band.shape[0], b_band.shape[0])
                            if n < 8:
                                continue
                            mae = float(np.mean(np.abs(a_band[:n] - b_band[:n])))
                            score = mae + 0.02 * abs(ov - ov_exp)
                            if score < best_score:
                                best_score = score
                                best_mae = mae
                                best_ov = ov
                        chosen_ov = best_ov if best_mae < 14.0 else ov_exp
                else:
                    chosen_ov = ov_exp

        # 若无可靠滚动步长，退回全局粗+精搜索
        if chosen_ov is None:
            lo = max(24, int(min(ph, ch) * 0.08))
            hi = min(max_ov, int(min(ph, ch) * 0.88))
            candidates = []
            for ov in range(lo, hi + 1, 4):
                row_step = max(1, ov // 100)
                a_band = prev_g[ph - ov : ph : row_step]
                b_band = curr_g[0:ov:row_step]
                n = min(a_band.shape[0], b_band.shape[0])
                if n < 10:
                    continue
                if float(np.std(a_band[:n])) < 4.0:
                    continue
                mae = float(np.mean(np.abs(a_band[:n] - b_band[:n])))
                candidates.append((mae, ov))
            candidates.sort(key=lambda x: x[0])
            best_ov = 0
            best_mae = 1e9
            for _, c_ov in candidates[:3]:
                for ov in range(max(lo, c_ov - 4), min(hi, c_ov + 4) + 1):
                    row_step = max(1, ov // 140)
                    a_band = prev_g[ph - ov : ph : row_step]
                    b_band = curr_g[0:ov:row_step]
                    n = min(a_band.shape[0], b_band.shape[0])
                    mae = float(np.mean(np.abs(a_band[:n] - b_band[:n])))
                    if mae < best_mae:
                        best_mae = mae
                        best_ov = ov
            chosen_ov = best_ov if best_mae < 12.0 else 0

        new_part = curr[chosen_ov:, :]
        if new_part.shape[0] > 0:
            yield new_part
        prev_g = curr_g


def stitch_scroll_frames(frames, scroll_deltas_px=None, dpr=1.0, max_total_height=140000):
    """Stitch frames for the bounded in-memory panel review workflow."""
    strips = []
    remaining = max_total_height
    for strip in iter_scroll_strips(frames, scroll_deltas_px=scroll_deltas_px, dpr=dpr):
        if remaining <= 0:
            break
        strips.append(strip[:remaining])
        remaining -= strip.shape[0]
    image = np.vstack(strips) if len(strips) > 1 else strips[0]
    return Image.fromarray(image, mode="RGB")


def stitch_scroll_frames_to_file(frame_paths, destination, scroll_deltas_px=None, dpr=1.0):
    """Write a contiguous RGB buffer for full-length, disk-backed panel detection."""
    def images():
        for path in frame_paths:
            with Image.open(path) as image:
                yield image

    height = 0
    with open(destination, "wb") as output:
        for strip in iter_scroll_strips(images(), scroll_deltas_px=scroll_deltas_px, dpr=dpr):
            rows, width, _ = strip.shape
            strip.tofile(output)
            height += rows
    return height, width, 3


def slice_long_comic_array(
    img_or_arr,
    sensitivity="standard",
    split_side_by_side=True,
    auto_trim_sides=True,
    *,
    preserve_continuous=True,
):
    """
    将拼接好的整话条漫长图（或本地漫画长图）按视觉分镜留白缝自动切成单格列表。
    返回列表，每项为：
      {
        "image": PIL.Image,
        "width": int,
        "height": int,
        "y1": int,
        "y2": int,
        "recommended": bool,
        "tag": str,
      }
    """
    arr = _to_rgb_array(img_or_arr)
    h, w = arr.shape[:2]
    if h < 40 or w < 40:
        return []

    preset = SENSITIVITY_PRESETS.get(sensitivity, SENSITIVITY_PRESETS["standard"])
    std_t = preset["std_thresh"]
    edge_t = preset["edge_thresh"]
    min_gutter = preset["min_gutter"]
    min_h = preset["min_height"]
    max_h = preset["max_height"]

    # 1. 可选自动裁掉整条长图两侧的统一背景边
    cx1, cx2 = (detect_comic_column_bounds(arr) if auto_trim_sides else (0, w))
    if preserve_continuous and (cx1 or cx2 != w):
        # The browser-column detector may have picked just one of two large subjects.
        # Keep edge content and full-bleed local pages, including the last 16 pixels.
        outside = np.r_[0:cx1, cx2:w]
        deviations = _col_metrics(arr)[0]
        if (cx1 < 2 or cx2 >= w - 16 or abs(cx1 + cx2 - w) > .14 * w
                or np.count_nonzero(deviations[outside] > 8) > .06 * w):
            cx1, cx2 = 0, w
        else:
            # A continuous page column has a sustained edge against the web backdrop.
            sample = arr[::max(1, h//256)].astype(np.int16)
            support = [np.mean(np.max(np.abs(sample[:, x] - sample[:, outer]), axis=1) > 20)
                       for x, outer in ((cx1+1, 0), (cx2-2, w-17))]
            if min(support) < .42:
                cx1, cx2 = 0, w
    strip = arr[:, cx1:cx2]
    sh, sw = strip.shape[:2]

    # 2. 逐行计算留白/黑边/纯色分格缝，直接提取非留白内容区间（彻底避免白缝接黑缝时互相粘连）
    r_std, r_edge, r_mean = _row_metrics_chunked(strip)
    is_gutter = (r_std <= std_t) & (r_edge <= edge_t)
    if preserve_continuous:
        is_gutter &= (r_mean.min(axis=1) > 225) | (r_mean.max(axis=1) < 30)
    gutters = _find_contiguous_runs(is_gutter, min_len=min_gutter)
    if preserve_continuous:
        gutters = [(s, e) for s, e in gutters if _framed_gap(strip, s, e)]

    gutter_mask = np.zeros(sh, dtype=bool)
    for gs, ge in gutters:
        gutter_mask[gs:ge] = True

    content_runs = _find_contiguous_runs(~gutter_mask, min_len=16)
    if not content_runs:
        content_runs = [(0, sh)]

    # 合并紧挨着的极小碎段（如紧贴画面上方的浮动台词/拟声词）
    merged_runs = []
    for cs, ce in content_runs:
        if not merged_runs:
            merged_runs.append([cs, ce])
            continue
        prev_s, prev_e = merged_runs[-1]
        gap = cs - prev_e
        if (ce - cs) < min_h and gap < max(min_gutter * 3, 40):
            merged_runs[-1][1] = ce
        elif (prev_e - prev_s) < min_h and gap < max(min_gutter * 3, 40):
            merged_runs[-1][1] = ce
        else:
            merged_runs.append([cs, ce])

    # 3. 桌面筛选保留整张连续画面。仅旧版按高度切图接口使用固定上限。
    quiet_score = r_std + 2.5 * r_edge
    final_runs = []
    for rs, re in merged_runs:
        cur = rs
        while not preserve_continuous and re - cur > max_h:
            lo = cur + max(min_h, int(max_h * 0.45))
            hi = min(re - max(min_h // 2, 120), cur + max_h)
            if hi <= lo:
                split_y = cur + max_h
            else:
                split_y = lo + int(np.argmin(quiet_score[lo:hi]))
            final_runs.append((cur, split_y))
            cur = split_y
        if re - cur >= 48:
            final_runs.append((cur, re))

    # 4. 逐段紧贴裁边 + 可选左右双格拆分 + 自动质量打标
    panels = []
    for by1, by2 in final_runs:
        if by2 - by1 < 48:
            continue
        if preserve_continuous:
            tx1, ty1, tx2, ty2 = cx1, by1, cx2, by2
        else:
            tx1, ty1, tx2, ty2 = _tight_trim_box(arr, cx1, by1, cx2, by2, std_t, edge_t, pad=2)
        if (tx2 - tx1) < 60 or (ty2 - ty1) < 48:
            continue

        if split_side_by_side:
            sub_boxes = _split_side_by_side(arr, tx1, ty1, tx2, ty2, std_t, edge_t,
                                            framed_only=preserve_continuous)
        else:
            sub_boxes = [(tx1, ty1, tx2, ty2)]

        for bx1, by_1, bx2, by_2 in sub_boxes:
            crop = arr[by_1:by_2, bx1:bx2]
            if crop.shape[0] < 40 or crop.shape[1] < 40:
                continue
            rec, tag = _classify_panel_quality(crop)
            # A sparse drawing can still be a valid shot. Keep it selected with a warning.
            if preserve_continuous and tag == "画面信息极少":
                rec = True
            # 完全纯白/纯黑的极薄空条直接丢弃，不污染筛选列表
            if not preserve_continuous and not rec and tag == "疑似纯色过渡" and crop.shape[0] < 140:
                continue
            panels.append(
                {
                    "image": Image.fromarray(crop, mode="RGB"),
                    "width": int(crop.shape[1]),
                    "height": int(crop.shape[0]),
                    "y1": int(by_1),
                    "y2": int(by_2),
                    "recommended": rec,
                    "tag": tag,
                }
            )

    return panels


def slice_comic_image(
    image_path,
    output_dir,
    mode="auto",
    min_height=320,
    max_height=1800,
    std_threshold=8.0,
    min_gutter=12,
    fixed_height=1280,
    trim_whitespace=True,
    prefix="slice",
):
    """
    兼容旧接口：本地漫画长图智能切图并保存到 output_dir（零 cv2 依赖）。
    """
    os.makedirs(output_dir, exist_ok=True)
    im = Image.open(image_path).convert("RGB")
    arr = np.asarray(im, dtype=np.uint8)
    h, w = arr.shape[:2]

    saved = []
    if mode == "fixed":
        step = max(100, int(fixed_height))
        idx = 1
        for y1 in range(0, h, step):
            y2 = min(h, y1 + step)
            if y2 - y1 < 40:
                continue
            out_path = os.path.join(output_dir, f"{prefix}_{idx:03d}.png")
            Image.fromarray(arr[y1:y2, :], mode="RGB").save(out_path, "PNG")
            saved.append({"path": out_path, "filename": os.path.basename(out_path), "width": w, "height": y2 - y1})
            idx += 1
        return saved

    panels = slice_long_comic_array(arr, sensitivity="standard", split_side_by_side=True,
                                    auto_trim_sides=trim_whitespace, preserve_continuous=False)
    for idx, p in enumerate(panels, 1):
        out_path = os.path.join(output_dir, f"{prefix}_{idx:03d}.png")
        p["image"].save(out_path, "PNG")
        saved.append(
            {
                "path": out_path,
                "filename": os.path.basename(out_path),
                "width": p["width"],
                "height": p["height"],
            }
        )
    return saved
