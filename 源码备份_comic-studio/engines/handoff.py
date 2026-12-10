import os
import io
import json
import html
import time
import tempfile
import uuid
import base64
import shutil
import zipfile
from PIL import Image
from pathlib import Path, PurePosixPath
from config import write_json_atomic


_OPTIONAL_PANEL_FIELDS = (
    "subject_fx", "subject_fy", "motion_plan", "sfx_key", "duration_source", "gap_before",
    "jianying_motion", "caption_source_text", "caption_cues", "subject_override", "framing_review", "track_subject", "audio_duration", "direction_locks",
)


def _make_embedded_data_uri(img_path, max_side=720, quality=82):
    """把分镜图压成轻量高清 JPEG Data URI 嵌进 HTML，哪怕不解压直接点开 zip 里的 HTML 或单独发微信也能 100% 秒看！"""
    try:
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
    except Exception:
        return ""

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

    full_script_js = json.dumps("\n".join(full_lines), ensure_ascii=False)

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
const STORE_KEY = "cs_done_" + {json.dumps(project_name, ensure_ascii=False)};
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


def export_handoff_zip(project, zip_output_path, master_audio_path=None, project_dir=None):
    """
    一键导出外包交接包 (.zip)：
    - 分镜图文对照表.html（外包双击浏览器即看，零依赖）
    - images/000.png, 001.png...（与对照表序号一一对应）
    - audio/000.mp3...（如有配音）
    - 完整文案.txt
    - project.json（支持其他漫创工坊一键导入还原完整工程）
    """
    output = Path(zip_output_path).absolute()
    with tempfile.TemporaryDirectory(prefix=".handoff-", dir=output.parent) as temp:
        stage = Path(temp) / "package.zip"
        result = _write_handoff_zip(project, stage, master_audio_path, project_dir)
        stage.replace(output)
    result["zip_path"] = zip_output_path
    return result


def _write_handoff_zip(project, zip_output_path, master_audio_path, project_dir):
    panels = project.get("panels") or []
    proj_name = project.get("name") or "未命名漫剧"

    portable_panels = []
    rows_meta = []
    script_lines = []
    total_words = 0

    with zipfile.ZipFile(zip_output_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for i, p in enumerate(panels):
            text = (p.get("text") or "").strip()
            total_words += len(text.replace(" ", "").replace("\n", ""))
            if text:
                script_lines.append(text)

            img_rel = None
            img_data_uri = ""
            src_img = p.get("image_path")
            if src_img and os.path.isfile(src_img):
                ext = os.path.splitext(src_img)[1] or ".png"
                img_rel = f"images/{i:03d}{ext}"
                zf.write(src_img, img_rel)
                img_data_uri = _make_embedded_data_uri(src_img)

            audio_rel = None
            src_aud = p.get("audio_path")
            if src_aud and os.path.isfile(src_aud):
                ext = os.path.splitext(src_aud)[1] or ".mp3"
                audio_rel = f"audio/{i:03d}{ext}"
                zf.write(src_aud, audio_rel)

            backup_rel = None
            backup = p.get("backup_rel")
            if backup and project_dir is not None:
                backup_dir = (Path(project_dir) / "backups").resolve()
                src_backup = (Path(project_dir) / backup).resolve()
                if src_backup.is_relative_to(backup_dir) and src_backup.is_file():
                    backup_rel = f"backups/{i:03d}{src_backup.suffix}"
                    zf.write(src_backup, backup_rel)

            rows_meta.append(
                {
                    "idx": i,
                    "img_rel": img_rel,
                    "img_data_uri": img_data_uri,
                    "audio_rel": audio_rel,
                    "text": text,
                    "keyframe": p.get("keyframe") or "default",
                    "effect": p.get("effect") or "点击选择",
                    "transition": p.get("transition") or "点击选择",
                    "sfx": p.get("sfx") or "点击选择",
                    "duration": float(p.get("duration") or 3.5),
                }
            )
            portable_panels.append(
                {
                    "id": p.get("id") or ("p_" + uuid.uuid4().hex[:8]),
                    "image_rel": img_rel,
                    "audio_rel": audio_rel,
                    "backup_rel": backup_rel,
                    "width": p.get("width", 0),
                    "height": p.get("height", 0),
                    "text": p.get("text") or "",
                    "keyframe": p.get("keyframe") or "default",
                    "effect": p.get("effect") or "点击选择",
                    "transition": p.get("transition") or "点击选择",
                    "sfx": p.get("sfx") or "点击选择",
                    "duration": float(p.get("duration") or 3.5),
                    "upscaled": bool(p.get("upscaled", False)),
                    **{key: p[key] for key in _OPTIONAL_PANEL_FIELDS if key in p},
                }
            )

        master_audio_rel = None
        if master_audio_path and os.path.isfile(master_audio_path):
            ext = os.path.splitext(master_audio_path)[1] or ".mp3"
            master_audio_rel = f"audio/master_audio{ext}"
            zf.write(master_audio_path, master_audio_rel)

        html_str = _build_offline_html(proj_name, rows_meta, total_words)
        zf.writestr("分镜图文对照表.html", html_str.encode("utf-8"))
        zf.writestr("完整文案.txt", "\n".join(script_lines).encode("utf-8"))

        manifest = {
            "name": proj_name,
            "exported_at": int(time.time()),
            "panels": portable_panels,
            "master_audio_rel": master_audio_rel,
            "master_audio_name": project.get("master_audio_name"),
            "default_duration": project.get("default_duration", 3.5),
        }
        zf.writestr("project.json", json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8"))

    return {
        "zip_path": zip_output_path,
        "panel_count": len(panels),
        "image_count": sum(1 for r in rows_meta if r["img_rel"]),
        "total_words": total_words,
    }


def import_handoff_zip(zip_path, projects_root):
    """将外包交接包 (.zip) 一键导入为本地可编辑/可导出剪映的完整项目"""
    if not os.path.isfile(zip_path):
        raise FileNotFoundError("找不到交接包文件")

    root = Path(projects_root).resolve()
    root.mkdir(parents=True, exist_ok=True)
    pid = "proj_" + uuid.uuid4().hex[:8]
    pdir = root / pid
    with tempfile.TemporaryDirectory(prefix=".handoff-", dir=root) as temp:
        stage = Path(temp) / "project"
        for sub in ("images", "audio", "backups"):
            (stage / sub).mkdir(parents=True)
        with zipfile.ZipFile(zip_path, "r") as zf:
            if "project.json" not in zf.namelist():
                raise ValueError("该压缩包缺少 project.json")
            manifest = json.loads(zf.read("project.json").decode("utf-8-sig"))
            members = set(zf.namelist())

            def restore(rel, category):
                if not rel:
                    return None
                if not isinstance(rel, str) or "\\" in rel or ":" in rel:
                    raise ValueError("交接包包含无效的媒体路径")
                path = PurePosixPath(rel)
                if (len(path.parts) != 2 or path.parts[0] != category or path.name in (".", "..")
                        or path.name.endswith((".", " ")) or Path(path.name).is_reserved()
                        or any(c in path.name for c in '<>"|?*')):
                    raise ValueError("交接包包含无效的媒体路径")
                target = stage / category / path.name
                if not target.resolve().is_relative_to(stage.resolve() / category):
                    raise ValueError("交接包包含无效的媒体文件名")
                if path.as_posix() not in members:
                    return None
                if not target.exists():
                    with zf.open(path.as_posix()) as src, target.open("xb") as dst:
                        shutil.copyfileobj(src, dst)
                return path.as_posix()

            panels = []
            for p in manifest.get("panels") or []:
                img_rel = restore(p.get("image_rel"), "images")
                aud_rel = restore(p.get("audio_rel"), "audio")
                panels.append({
                    "id": "p_" + uuid.uuid4().hex[:8],
                    "image_path": str(pdir / img_rel) if img_rel else None,
                    "image_rel": img_rel,
                    "backup_rel": restore(p.get("backup_rel"), "backups"),
                    "width": p.get("width", 0), "height": p.get("height", 0),
                    "text": p.get("text") or "", "keyframe": p.get("keyframe") or "default",
                    "effect": p.get("effect") or "点击选择", "transition": p.get("transition") or "点击选择",
                    "sfx": p.get("sfx") or "点击选择",
                    "audio_path": str(pdir / aud_rel) if aud_rel else None, "audio_rel": aud_rel,
                    "duration": float(p.get("duration") or 3.5), "upscaled": bool(p.get("upscaled", False)),
                    "ver": int(time.time() * 1000),
                    **{key: p[key] for key in _OPTIONAL_PANEL_FIELDS if key in p},
                })

            master = manifest.get("master_audio_rel")
            if not master:
                master = next((name for name in sorted(members)
                               if name.startswith("audio/master_audio.") and name.count("/") == 1), None)
            proj = {
                "id": pid, "name": (manifest.get("name") or "导入的项目") + "_导入",
                "created_at": int(time.time()), "updated_at": int(time.time()), "panels": panels,
                "master_audio_rel": restore(master, "audio"),
                "master_audio_name": manifest.get("master_audio_name"),
                "default_duration": float(manifest.get("default_duration") or 3.5),
            }
        write_json_atomic(stage / "project.json", proj)
        stage.rename(pdir)
    return proj
