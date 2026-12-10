import os
import wave
import numpy as np


def _build_timemap(keep_chunks, sr):
    """
    根据保留的音频区间列表 [(orig_start_sample, orig_end_sample), ...]
    构造精确的旧时间 -> 新时间映射函数 map_sec(t_old_sec) -> t_new_sec。
    """
    segments = []  # (old_s, old_e, new_s, new_e)
    cur_new = 0
    for a, b in keep_chunks:
        dur = b - a
        segments.append((a / sr, b / sr, cur_new / sr, (cur_new + dur) / sr))
        cur_new += dur

    def map_sec(t_old):
        if not segments:
            return t_old
        if t_old <= segments[0][0]:
            return 0.0
        for old_s, old_e, new_s, new_e in segments:
            if t_old < old_s:
                return new_s
            if old_s <= t_old <= old_e:
                return new_s + (t_old - old_s)
        return segments[-1][3]

    return map_sec, segments


def _apply_broadcast_leveling(arr_2d, active_mask, target_dbfs=-11.5, peak_dbfs=-0.8):
    """
    漫剧解说级柔膝广播响度归一化：
    - 仅测量有效人声段 RMS，统一拉齐到 -11.5 dBFS（饱满清晰不忽大忽小）
    - 用平滑 tanh 软限幅将峰值锁死在 -0.8 dBFS 以内，0 削波失真
    """
    x = arr_2d.astype(np.float32) / 32768.0
    mono = x.mean(axis=1) if x.ndim == 2 and x.shape[1] > 1 else x.reshape(-1)
    active_samples = mono[active_mask] if (active_mask is not None and active_mask.any()) else mono
    rms = float(np.sqrt(np.mean(active_samples ** 2) + 1e-12))
    if rms < 1e-5:
        return arr_2d
    target_lin = 10.0 ** (target_dbfs / 20.0)
    gain = min(4.5, max(0.35, target_lin / rms))
    y = x * gain
    peak_lin = 10.0 ** (peak_dbfs / 20.0)
    knee = peak_lin * 0.85
    mag = np.abs(y)
    over = mag > knee
    if np.any(over):
        excess = (mag[over] - knee) / max(1e-5, (peak_lin - knee))
        y[over] = np.sign(y[over]) * (knee + (peak_lin - knee) * np.tanh(excess))
    return np.clip(np.round(y * 32767.0), -32768, 32767).astype(np.int16)


def trim_audio_breath_pauses(
    input_wav_path,
    output_wav_path,
    silence_db=-38.0,
    min_pause_sec=0.14,
    keep_gap_sec=0.13,
    fade_ms=12,
    return_timemap=False,
    level_broadcast=True,
):
    """
    纯本地 0 Token「专业漫剧级 AI 配音统一气口精剪引擎」：
    - 每 5ms 精准扫描波形能量，找出所有超过 min_pause_sec (默认 0.14s) 的句间空白/气口
    - 将每句话之间的空隙严格统一修剪为一致的 keep_gap_sec (默认 0.13s)，消除剪映波形上参差不齐的长短空白
    - 切点加 12ms 余弦平滑淡入淡出，零爆音/咔哒声，并自动做广播级人声响度均衡 (-11.5 dBFS / -0.8 dBFS 软限幅)
    - 若 return_timemap=True，同时返回 map_sec(t_old)->t_new，用于让所有分镜图片与字幕同步跟着气口收紧！
    """
    if not os.path.isfile(input_wav_path):
        raise FileNotFoundError(f"找不到音频文件：{input_wav_path}")

    with wave.open(input_wav_path, "rb") as w:
        sr = w.getframerate()
        nch = w.getnchannels()
        sw = w.getsampwidth()
        nframes = w.getnframes()
        if sw != 2:
            raise ValueError("目前自动剪气口支持标准 16-bit WAV 文件")
        raw = w.readframes(nframes)

    arr = np.frombuffer(raw, dtype=np.int16)
    if nch > 1:
        arr_2d = arr.reshape(-1, nch)
        mono = arr_2d.mean(axis=1).astype(np.float32) / 32768.0
    else:
        arr_2d = arr.reshape(-1, 1)
        mono = arr.astype(np.float32) / 32768.0

    return trim_pcm_array(
        arr_2d=arr_2d,
        mono=mono,
        sr=sr,
        nch=nch,
        sw=sw,
        output_wav_path=output_wav_path,
        silence_db=silence_db,
        min_pause_sec=min_pause_sec,
        keep_gap_sec=keep_gap_sec,
        fade_ms=fade_ms,
        return_timemap=return_timemap,
        level_broadcast=level_broadcast,
    )


def trim_pcm_array(
    arr_2d,
    mono,
    sr,
    nch,
    sw,
    output_wav_path,
    silence_db=-38.0,
    min_pause_sec=0.14,
    keep_gap_sec=0.13,
    fade_ms=12,
    return_timemap=False,
    level_broadcast=True,
):
    nframes = len(mono)
    orig_dur = nframes / float(sr)
    win = max(1, int(sr * 0.005))  # 5ms 精细步进，精准捕捉每一处句间气口
    n_win = nframes // win
    if n_win < 4:
        raise ValueError("音频过短，无需剪气口")

    rms = np.sqrt(np.mean(mono[: n_win * win].reshape(n_win, win) ** 2, axis=1) + 1e-12)
    db = 20.0 * np.log10(rms)
    is_silent = db < float(silence_db)

    # 识别所有连续静音区间
    silent_spans = []
    st = None
    for i, flag in enumerate(is_silent):
        if flag and st is None:
            st = i
        elif not flag and st is not None:
            silent_spans.append((st * win, i * win))
            st = None
    if st is not None:
        silent_spans.append((st * win, nframes))

    min_pause_samples = int(sr * float(min_pause_sec))
    keep_half = int(sr * float(keep_gap_sec) * 0.5)
    fade_samples = min(max(1, keep_half), max(1, int(sr * (fade_ms / 1000.0))))

    keep_chunks = []
    cursor = 0
    trimmed_count = 0

    for s_start, s_end in silent_spans:
        span_len = s_end - s_start
        if span_len >= min_pause_samples:
            if s_start == 0:
                lead = min(span_len, int(sr * 0.02))
                cursor = s_end - lead
                trimmed_count += 1
                continue
            cut_left = min(s_end, s_start + keep_half)
            if cut_left > cursor:
                keep_chunks.append((cursor, cut_left))
            cursor = max(cut_left, s_end - keep_half)
            trimmed_count += 1

    if cursor < nframes:
        tail_end = nframes
        if silent_spans and silent_spans[-1][1] == nframes:
            tail_sil = silent_spans[-1][1] - silent_spans[-1][0]
            if tail_sil > int(sr * 0.08):
                tail_end = min(nframes, silent_spans[-1][0] + int(sr * 0.05))
        if tail_end > cursor:
            keep_chunks.append((cursor, tail_end))

    if not keep_chunks:
        keep_chunks = [(0, nframes)]

    out_parts = []
    active_parts = []
    active_win_mask = ~is_silent
    for idx, (a, b) in enumerate(keep_chunks):
        seg = arr_2d[a:b].astype(np.float32)
        if len(seg) == 0:
            continue
        f_len = min(fade_samples, len(seg) // 2)
        if f_len > 1:
            t_ramp = np.linspace(0.0, np.pi, f_len, dtype=np.float32)
            if idx > 0:
                # 余弦半波淡入（比线性更顺滑，彻底消除拼接咔哒声）
                ramp_in = (0.5 * (1.0 - np.cos(t_ramp)))[:, None]
                seg[:f_len] *= ramp_in
            if idx < len(keep_chunks) - 1:
                ramp_out = (0.5 * (1.0 + np.cos(t_ramp)))[:, None]
                seg[-f_len:] *= ramp_out
        out_parts.append(np.clip(seg, -32768, 32767).astype(np.int16))
        if level_broadcast:
            w_idx = np.clip(np.arange(a, b) // win, 0, n_win - 1)
            active_parts.append(active_win_mask[w_idx])

    merged = np.vstack(out_parts)
    if level_broadcast and active_parts:
        merged = _apply_broadcast_leveling(merged, np.concatenate(active_parts))

    os.makedirs(os.path.dirname(os.path.abspath(output_wav_path)), exist_ok=True)
    with wave.open(output_wav_path, "wb") as wo:
        wo.setnchannels(nch)
        wo.setsampwidth(sw)
        wo.setframerate(sr)
        wo.writeframes(merged.tobytes())

    new_dur = len(merged) / float(sr)
    res = {
        "output_path": output_wav_path,
        "orig_duration": round(orig_dur, 2),
        "new_duration": round(new_dur, 2),
        "removed_seconds": round(max(0.0, orig_dur - new_dur), 2),
        "trimmed_pauses": trimmed_count,
    }
    if return_timemap:
        map_sec, segs = _build_timemap(keep_chunks, sr)
        res["map_sec"] = map_sec
        res["segments"] = segs
    return res
