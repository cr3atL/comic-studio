"""Self-contained handoff preview. No project files, local paths or browser state."""
import base64
import html
import io
import json
import os
import time

from PIL import Image


def _js_text(value):
    # Content is embedded in a script element, where even quoted closing tags end it.
    return json.dumps(value).replace("<", r"\u003c")


def _make_embedded_data_uri(img_path, max_side=720, quality=82):
    """把分镜图压成轻量高清 JPEG Data URI 嵌进 HTML，哪怕不解压直接点开 zip 里的 HTML 或单独发微信也能 100% 秒看！"""
    with Image.open(img_path) as im:
        rgb = im.convert("RGB")
        w, h = rgb.size
        if max(w, h) > max_side:
            scale = max_side / float(max(w, h))
            rgb = rgb.resize((max(1, int(round(w * scale))), max(1, int(round(h * scale)))), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        rgb.save(buf, format="JPEG", quality=quality, optimize=True)
        b64 = base64.b64encode(buf.getvalue()).decode("ascii")
        return f"data:image/jpeg;base64,{b64}"

KF_LABEL_MAP = {
    "default": "默认运镜",
    "up": "向上匀速",
    "down": "向下匀速",
    "zoom_in": "推进放大",
    "zoom_out": "拉远缩小",
    "left": "向左匀速",
    "right": "向右匀速",
    "alternate_y": "一上一下",
    "fast_drop_y": "⚡快甩·竖(3点快速帧)",
    "fast_whip_x": "⚡快甩·横(3点快速帧)",
    "fast_slam_zoom": "⚡快砸·急缩(3点快速帧)",
    "none": "无运镜",
}


def _build_offline_html(project_name, rows_meta, total_words):
    """生成零网络依赖、双击浏览器即看的外包剪辑分镜图文对照表 HTML"""
    safe_title = html.escape(project_name)
    now_str = time.strftime("%Y-%m-%d %H:%M")

    tr_html = []
    full_lines = []
    for r in rows_meta:
        idx = r["idx"]
        img_rel = r["img_rel"]
        audio_rel = r["audio_rel"]
        text = r["text"]
        if text:
            full_lines.append(text)
        safe_text = html.escape(text)
        kf_txt = KF_LABEL_MAP.get(r["keyframe"], r["keyframe"])

        tags = []
        if kf_txt and kf_txt != "默认运镜":
            tags.append(f'<span class="tag tag-kf">关键帧: {html.escape(kf_txt)}</span>')
        if r["effect"] and r["effect"] not in ("点击选择", "无"):
            tags.append(f'<span class="tag tag-fx">特效: {html.escape(r["effect"])}</span>')
        if r["transition"] and r["transition"] not in ("点击选择", "无"):
            tags.append(f'<span class="tag tag-tr">转场: {html.escape(r["transition"])}</span>')
        if r["sfx"] and r["sfx"] not in ("点击选择", "无"):
            tags.append(f'<span class="tag tag-sfx">音效: {html.escape(r["sfx"])}</span>')
        tags.append(f'<span class="tag tag-dur">时长: {r["duration"]:.1f}s</span>')

        if img_rel:
            img_data_uri = r.get("img_data_uri") or ""
            display_src = img_data_uri or img_rel
            img_cell = (
                f'<img class="thumb" src="{html.escape(display_src)}" alt="分镜 {idx}" '
                f'onclick="openLightbox(this.src, {idx})" />'
                f'<div class="fname">{html.escape(os.path.basename(img_rel))}</div>'
            )
        else:
            img_cell = '<div class="no-img">（本行无图）</div>'

        audio_html = (
            f'<audio controls preload="none" src="{html.escape(audio_rel)}" class="aud"></audio>'
            if audio_rel
            else ""
        )

        tr_html.append(
            f"""
            <tr data-row="{idx}">
              <td class="col-id">
                <div class="idx-num">#{idx:03d}</div>
                <label class="done-chk"><input type="checkbox" onchange="toggleDone({idx}, this.checked)" /> 已剪</label>
              </td>
              <td class="col-img">{img_cell}</td>
              <td class="col-meta">
                <div class="tags">{''.join(tags)}</div>
                {audio_html}
              </td>
              <td class="col-text">
                <div class="script-box" id="txt-{idx}">{safe_text or '<span class="muted">（无文案）</span>'}</div>
                <button class="copy-btn" onclick="copyOne({idx})">复制本句</button>
              </td>
            </tr>
            """
        )

    full_script_js = _js_text("\n".join(full_lines))

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>{safe_title} — 外包剪辑分镜对照表</title>
<style>
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  body {{ font-family: "Microsoft YaHei", "Segoe UI", sans-serif; background: #f1f5f9; color: #0f172a; padding: 20px; }}
  .wrap {{ max-width: 1280px; margin: 0 auto; background: #fff; border-radius: 12px; box-shadow: 0 4px 20px rgba(15,23,42,0.08); overflow: hidden; }}
  .header {{ padding: 18px 24px; background: #0f172a; color: #fff; display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 12px; }}
  .header h1 {{ font-size: 20px; }}
  .header .meta {{ font-size: 12.5px; color: #cbd5e1; margin-top: 4px; }}
  .h-actions {{ display: flex; gap: 10px; }}
  .btn {{ border: none; border-radius: 6px; padding: 8px 14px; font-size: 13px; font-weight: 600; cursor: pointer; }}
  .btn-primary {{ background: #10b981; color: #fff; }}
  .btn-primary:hover {{ background: #059669; }}
  .btn-sub {{ background: #334155; color: #fff; }}
  table {{ width: 100%; border-collapse: collapse; }}
  th {{ background: #f8fafc; color: #475569; font-size: 13px; text-align: left; padding: 11px 12px; border-bottom: 1px solid #e2e8f0; position: sticky; top: 0; z-index: 5; }}
  td {{ padding: 12px; border-bottom: 1px solid #e2e8f0; vertical-align: top; }}
  tr.is-done {{ opacity: 0.45; background: #f8fafc; }}
  .col-id {{ width: 76px; text-align: center; }}
  .idx-num {{ font-weight: 800; font-size: 15px; color: #0ea5e9; margin-bottom: 8px; }}
  .done-chk {{ font-size: 12px; color: #64748b; cursor: pointer; display: inline-flex; align-items: center; gap: 4px; }}
  .col-img {{ width: 220px; text-align: center; }}
  .thumb {{ max-width: 200px; max-height: 170px; border-radius: 6px; border: 1px solid #cbd5e1; cursor: zoom-in; background: #0f172a; object-fit: contain; }}
  .fname {{ font-size: 11.5px; color: #64748b; margin-top: 5px; font-family: Consolas, monospace; }}
  .no-img {{ height: 90px; display: grid; place-items: center; background: #f8fafc; border: 1px dashed #cbd5e1; border-radius: 6px; color: #94a3b8; font-size: 12px; }}
  .col-meta {{ width: 210px; }}
  .tags {{ display: flex; flex-wrap: wrap; gap: 6px; }}
  .tag {{ font-size: 11.5px; padding: 3px 8px; border-radius: 99px; font-weight: 600; }}
  .tag-kf {{ background: #ccfbf1; color: #0f766e; }}
  .tag-fx {{ background: #ede9fe; color: #6d28d9; }}
  .tag-tr {{ background: #e0f2fe; color: #0369a1; }}
  .tag-sfx {{ background: #fef3c7; color: #b45309; }}
  .tag-dur {{ background: #f1f5f9; color: #475569; }}
  .aud {{ width: 100%; height: 32px; margin-top: 10px; }}
  .col-text {{ position: relative; }}
  .script-box {{ font-size: 15px; line-height: 1.7; white-space: pre-wrap; color: #0f172a; padding-right: 76px; }}
  .muted {{ color: #94a3b8; font-size: 13px; }}
  .copy-btn {{ position: absolute; top: 12px; right: 12px; background: #f1f5f9; color: #334155; border: 1px solid #cbd5e1; border-radius: 5px; padding: 4px 10px; font-size: 12px; cursor: pointer; }}
  .copy-btn:hover {{ background: #0ea5e9; color: #fff; border-color: #0ea5e9; }}
  .lightbox {{ position: fixed; inset: 0; background: rgba(0,0,0,0.88); display: none; align-items: center; justify-content: center; flex-direction: column; z-index: 999; cursor: zoom-out; }}
  .lightbox.show {{ display: flex; }}
  .lightbox img {{ max-width: 92vw; max-height: 86vh; border-radius: 6px; }}
  .lightbox .cap {{ color: #fff; margin-top: 10px; font-size: 14px; }}
  .toast {{ position: fixed; right: 24px; bottom: 24px; background: #0f172a; color: #fff; padding: 10px 16px; border-radius: 8px; display: none; z-index: 1000; }}
</style>
</head>
<body>
<div class="wrap">
  <div class="header">
    <div>
      <h1>📖 {safe_title} — 外包剪辑分镜对照表</h1>
      <div class="meta">共 {len(rows_meta)} 个分镜 · 总字数 {total_words} 字 · 导出时间 {now_str} · 点击图片可放大，images/ 文件夹内图片按序号一一对应</div>
    </div>
    <div class="h-actions">
      <button class="btn btn-primary" onclick="copyAll()">一键复制全部文案</button>
      <button class="btn btn-sub" onclick="window.print()">打印 / 存 PDF</button>
    </div>
  </div>
  <table>
    <thead>
      <tr>
        <th style="width:76px;text-align:center;">序号</th>
        <th style="width:220px;text-align:center;">对应分镜图（点击放大）</th>
        <th style="width:210px;">关键帧 / 剪辑要求</th>
        <th>配音解说文案</th>
      </tr>
    </thead>
    <tbody>
      {''.join(tr_html)}
    </tbody>
  </table>
</div>

<div id="lb" class="lightbox" onclick="this.classList.remove('show')">
  <img id="lbImg" src="" />
  <div id="lbCap" class="cap"></div>
</div>
<div id="toast" class="toast"></div>

<script>
const FULL_SCRIPT = {full_script_js};
const STORE_KEY = "cs_done_" + {_js_text(project_name)};
let doneMap = {{}};
try {{ doneMap = JSON.parse(localStorage.getItem(STORE_KEY) || "{{}}"); }} catch(e) {{}}

function showToast(msg) {{
  const t = document.getElementById("toast");
  t.textContent = msg;
  t.style.display = "block";
  clearTimeout(window._tt);
  window._tt = setTimeout(() => t.style.display = "none", 2000);
}}

function copyText(txt) {{
  if (navigator.clipboard) {{
    navigator.clipboard.writeText(txt).then(() => showToast("已复制到剪贴板！"));
  }} else {{
    const ta = document.createElement("textarea");
    ta.value = txt; document.body.appendChild(ta); ta.select();
    document.execCommand("copy"); ta.remove();
    showToast("已复制到剪贴板！");
  }}
}}

function copyOne(idx) {{
  const el = document.getElementById("txt-" + idx);
  if (el) copyText(el.innerText.trim());
}}

function copyAll() {{ copyText(FULL_SCRIPT); }}

function openLightbox(src, idx) {{
  document.getElementById("lbImg").src = src;
  document.getElementById("lbCap").textContent = "分镜 #" + String(idx).padStart(3, "0") + "（点击任意处关闭）";
  document.getElementById("lb").classList.add("show");
}}

function toggleDone(idx, checked) {{
  doneMap[idx] = checked;
  try {{ localStorage.setItem(STORE_KEY, JSON.stringify(doneMap)); }} catch(e) {{}}
  const tr = document.querySelector('tr[data-row="' + idx + '"]');
  if (tr) tr.classList.toggle("is-done", checked);
}}

// 恢复上次勾选的剪辑进度
Object.keys(doneMap).forEach(k => {{
  if (doneMap[k]) {{
    const tr = document.querySelector('tr[data-row="' + k + '"]');
    if (tr) {{
      tr.classList.add("is-done");
      const chk = tr.querySelector('input[type="checkbox"]');
      if (chk) chk.checked = true;
    }}
  }}
}});
</script>
</body>
</html>
"""
