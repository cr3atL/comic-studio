"""Local framing suggestions. Regions are hints in source coordinates, never cut lines."""
import numpy as np
from PIL import Image


ASPECTS = ("4:3", "9:16", "16:9", "3:4", "1:1")
FULL = (0., 0., 1., 1.)


def ratio(aspect):
    w, h = map(int, aspect.split(":"))
    if min(w, h) <= 0:
        raise ValueError("画幅无效")
    return w / h


def pixel_box(box, size):
    w, h = size
    left, top, right, bottom = box
    if not (0 <= left < right <= 1 and 0 <= top < bottom <= 1):
        raise ValueError("取景框超出原格")
    points = tuple(round(value * length) for value, length in zip(box, (w, h, w, h)))
    if points[0] == points[2] or points[1] == points[3]:
        raise ValueError("取景框过小")
    return points


def normalized(box, size):
    return [n / length for n, length in zip(box, size * 2)]


def _frame(box, size, target):
    """Pad a subject to the target aspect, rejecting any frame that would cut it."""
    left, top, right, bottom = box
    scale = target * size[1] / size[0]
    height = max(bottom - top, (right - left) / scale)
    if height > min(1., 1. / scale):
        return None
    height = min(1., 1. / scale, height * 1.22)
    width = min(1., height * scale)
    x = max(0., min(1. - width, (left + right - width) / 2))
    y = max(0., min(1. - height, (top + bottom - height) / 2))
    return [x, y, x + width, y + height]


def cuts_region(frame, region):
    left, top, right, bottom = frame
    x, y, r, b = region
    intersects = left < r and right > x and top < b and bottom > y
    return intersects and not (left <= x and top <= y and right >= r and bottom >= b)


def _avoid_dialogue(frame, subject, bubbles):
    """Shift, never shrink, a proposal to avoid half a bubble without clipping its subject."""
    left, top, right, bottom = frame
    w, h = right - left, bottom - top
    positions = [(left, top)]
    for x, y, r, b in bubbles:
        if cuts_region(frame, (x, y, r, b)):
            positions.extend([(left, b+.012), (left, y-h-.012), (r+.012, top), (x-w-.012, top),
                              (left, y-.012), (left, b-h+.012), (x-.012, top), (r-w+.012, top)])
    positions.sort(key=lambda point: abs(point[0]-left) + abs(point[1]-top))
    for x, y in positions:
        candidate = [x, y, x+w, y+h]
        if (0 <= x <= subject[0] and subject[2] <= x+w <= 1
                and 0 <= y <= subject[1] and subject[3] <= y+h <= 1
                and not any(cuts_region(candidate, bubble) for bubble in bubbles)):
            return candidate
    return None


def _dialogue(cv, gray):
    """Look for enclosed light bubbles with several separate dark glyphs."""
    h, w = gray.shape
    white = cv.connectedComponentsWithStats((gray > 211).astype(np.uint8))[2][1:]
    white = white[(white[:, 4] >= w*h*.004) & (white[:, 4] < w*h*.40)]
    if not len(white):
        return []
    dark = cv.connectedComponentsWithStats((gray < 128).astype(np.uint8))[2][1:]
    if not len(dark):
        return []
    cx, cy = dark[:, 0] + dark[:, 2] / 2, dark[:, 1] + dark[:, 3] / 2
    result = []
    for x, y, dx, dy, n in sorted(white.tolist(), key=lambda row: -row[4])[:16]:
        if (n < w * h * .004 or dx * dy > w * h * .40 or n < dx * dy * .42
                or min(x, y, w - x - dx, h - y - dy) <= 0):
            continue
        inside = ((x + .06 * dx < cx) & (cx < x + .94 * dx)
                  & (y + .06 * dy < cy) & (cy < y + .94 * dy)
                  & (dark[:, 2] < .85 * dx) & (dark[:, 3] < .7 * dy) & (dark[:, 4] >= 2))
        if np.count_nonzero(inside) >= 3:
            result.append((x, y, x + dx, y + dy))
    return result[:6]


def _regions(cv, rgb):
    h, w = rgb.shape[:2]
    gray = cv.cvtColor(rgb, cv.COLOR_RGB2GRAY)
    if cv.meanStdDev(rgb)[1].max() < 5:
        return [], ["近乎空白"]
    bubbles = _dialogue(cv, gray)
    border = np.concatenate((rgb[0], rgb[-1], rgb[:, 0], rgb[:, -1]))
    bg = np.median(border, axis=0)
    flat_border = np.mean(np.max(np.abs(border - bg), axis=1) < 30) > .69
    edges = cv.Canny(gray, 50, 120)
    detail = False
    mask = edges
    if flat_border:
        background = cv.inRange(rgb, tuple((bg-32).tolist()), tuple((bg+32).tolist()))
        mask = cv.bitwise_or(edges, cv.bitwise_not(background))
    else:
        # On textured backgrounds require a distinct peak in local detail density.
        side = max(5, round(.11 * min(w, h)))
        density = cv.blur(edges, (side, side))
        mean, deviation = cv.meanStdDev(density)
        cutoff = max(24., mean.item()*1.65, mean.item() + 1.25*deviation.item())
        if density.max() > cutoff + 8:
            mask = cv.threshold(density, cutoff, 255, cv.THRESH_BINARY)[1]
            detail = True
    pad = max(2, round(min(w, h) * .025))
    for x, y, x2, y2 in bubbles:
        mask[max(0, y-pad):y2+pad, max(0, x-pad):x2+pad] = 0
    # Group nearby contours, never identify a character or infer a face from texture.
    k = max(3, round(min(w, h) * .045) | 1)
    grouped = cv.morphologyEx(mask, cv.MORPH_CLOSE, np.ones((k, k), np.uint8))
    grouped = cv.dilate(grouped, np.ones((3, 3), np.uint8))
    stats = cv.connectedComponentsWithStats(grouped)[2][1:]
    regions, warnings = [], []
    continuous = False
    for x, y, dx, dy, area in sorted(stats.tolist(), key=lambda row: -row[4])[:12]:
        if area < .012 * w * h or dx < .10 * w or dy < .075 * h:
            continue
        if dx > .82 * w and dy > .76 * h:
            continuous = True
            continue
        if dx >= w * .96 or dy >= h * .96 or area < .15 * dx * dy:
            continue
        if regions and area < .25 * largest:
            break
        if not regions:
            largest = area
        edge_touch = min(x, y, w - x - dx, h - y - dy) < 2
        confidence = .52 + .12 * flat_border + .08 * detail + min(.17, area / (w * h))
        if edge_touch:
            confidence -= .15
        regions.append({"kind": "subject", "label": f"主体 {len(regions)+1}",
                        "confidence": round(float(confidence), 2),
                        "box": normalized((x, y, x+dx, y+dy), (w, h))})
        if len(regions) >= 3:
            break
    if continuous:
        warnings.append("疑似连续动作")
    if not any(row["confidence"] >= .63 for row in regions):
        warnings.append("主体不明确")
    if bubbles:
        warnings.append("疑似对白")
        for i, box in enumerate(bubbles, 1):
            regions.append({"kind": "dialogue", "label": f"对白 {i}", "confidence": .66,
                            "box": normalized(box, (w, h))})
    return regions, warnings


def analyze_shot(image, aspect="4:3"):
    """Bound analysis cost independently of page resolution. Always keep the full original."""
    w, h = image.size
    try:
        import cv2
    except ImportError:
        regions, warnings = [], ["主体不明确"]
    else:
        scale = min(1., 288 / w, 480 / h)
        size = (max(1, round(w * scale)), max(1, round(h * scale)))
        sample = image.resize(size, Image.Resampling.BOX).convert("RGB")
        regions, warnings = _regions(cv2, np.asarray(sample)) if min(size) >= 12 else ([], ["主体不明确"])
    return frame_suggestions(image, aspect, regions, warnings)


def frame_suggestions(image, aspect, regions, warnings):
    """Changing output aspect only recomputes geometry, not image analysis."""
    target = ratio(aspect)
    long = image.height * target / image.width >= 1.55
    candidates = [{"kind": "full", "label": "完整原格", "box": list(FULL), "confidence": 1.}]
    subjects = [r for r in regions if r["kind"] == "subject" and r["confidence"] >= .63]
    bubbles = [r["box"] for r in regions if r["kind"] == "dialogue"]
    if subjects and "疑似连续动作" not in warnings:
        targets = list(subjects)
        if len(subjects) > 1:
            l, t, r, b = zip(*(s["box"] for s in subjects))
            targets.insert(0, {"kind": "group", "label": "主体同框", "box": [min(l), min(t), max(r), max(b)],
                               "confidence": min(s["confidence"] for s in subjects)})
        used = {pixel_box(FULL, image.size)}
        for item in targets:
            box = _frame(item["box"], image.size, target)
            if box and bubbles:
                box = _avoid_dialogue(box, item["box"], bubbles)
            if box is None:
                continue
            pixels = pixel_box(box, image.size)
            if pixels not in used:
                candidates.append({**item, "box": normalized(pixels, image.size)})
                used.add(pixels)
    return {"regions": regions, "candidates": candidates, "warnings": warnings, "long": long}


def work_image(original, number, analysis, box=FULL, *, manual=False):
    """A cropped shot holds one reference to its full source. The reverse link never exists."""
    pixels = pixel_box(box, original.size)
    cropped = pixels != (0, 0, *original.size)
    image = original.crop(pixels) if cropped else original
    if cropped:
        image.info["comic_source"] = original
    else:
        image.info.pop("comic_source", None)
    image.info.update(comic_crop=normalized(pixels, original.size), comic_index=number,
                      comic_manual=bool(manual),
                      comic_regions=[{**r, "box": list(r["box"])} for r in analysis["regions"]])
    return image
