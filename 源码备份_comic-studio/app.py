import os
import io
import json
import time
import uuid
import shutil
import base64
import zipfile
import subprocess
from flask import Flask, request, jsonify, send_from_directory, send_file, Response
from flask_cors import CORS
from PIL import Image

from config import load_settings, save_settings, get_tool_status
from engines.slicer import slice_comic_image
from engines.video_frames import extract_video_frames
from engines.inpaint import inpaint_image
from engines.upscaler import upscale_image, AVAILABLE_MODELS
from engines.typeset_tts import typeset_comic_text, generate_tts_audio, VOICE_PRESETS
from engines.jianying import export_jianying_draft

app = Flask(__name__, static_folder="static", static_url_path="/static")
CORS(app)


def _projects_root():
    cfg = load_settings()
    root = os.path.join(cfg["data_dir"], "projects")
    os.makedirs(root, exist_ok=True)
    return root


def _project_dir(pid):
    safe_pid = "".join(c for c in pid if c.isalnum() or c in ("-", "_"))
    return os.path.join(_projects_root(), safe_pid)


def _project_meta_path(pid):
    return os.path.join(_project_dir(pid), "project.json")


def _load_project(pid):
    path = _project_meta_path(pid)
    if not os.path.isfile(path):
        return None
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def _save_project(proj):
    pdir = _project_dir(proj["id"])
    os.makedirs(pdir, exist_ok=True)
    proj["updated_at"] = int(time.time())
    with open(_project_meta_path(proj["id"]), "w", encoding="utf-8") as f:
        json.dump(proj, f, ensure_ascii=False, indent=2)
    return proj


def _ensure_default_project():
    root = _projects_root()
    projects = []
    for name in os.listdir(root):
        p = _load_project(name)
        if p:
            projects.append(p)
    projects.sort(key=lambda x: x.get("updated_at", 0), reverse=True)
    if not projects:
        pid = "proj_" + uuid.uuid4().hex[:8]
        pdir = _project_dir(pid)
        os.makedirs(os.path.join(pdir, "images"), exist_ok=True)
        os.makedirs(os.path.join(pdir, "audio"), exist_ok=True)
        os.makedirs(os.path.join(pdir, "backups"), exist_ok=True)
        proj = {
            "id": pid,
            "name": "我的第一个漫剧项目",
            "created_at": int(time.time()),
            "updated_at": int(time.time()),
            "panels": [],
        }
        _save_project(proj)
        projects.append(proj)
    return projects


def _add_panel_record(proj, image_path=None, text="", duration=3.5, insert_index=None):
    w, h, rel = 0, 0, None
    if image_path and os.path.isfile(image_path):
        with Image.open(image_path) as im:
            w, h = im.size
        rel = os.path.relpath(image_path, _project_dir(proj["id"])).replace("\\", "/")
    panel_id = "p_" + uuid.uuid4().hex[:8]
    panel = {
        "id": panel_id,
        "image_rel": rel,
        "image_path": image_path,
        "backup_rel": None,
        "width": w,
        "height": h,
        "text": text,
        "keyframe": "default",
        "audio_rel": None,
        "audio_path": None,
        "duration": duration,
        "ver": int(time.time() * 1000),
    }
    if insert_index is not None and 0 <= insert_index <= len(proj["panels"]):
        proj["panels"].insert(insert_index, panel)
    else:
        proj["panels"].append(panel)
    return panel


def _backup_panel_image(proj, panel):
    """在擦字/超分/嵌字前自动保存备份以便一键还原"""
    pdir = _project_dir(proj["id"])
    bdir = os.path.join(pdir, "backups")
    os.makedirs(bdir, exist_ok=True)
    src = panel["image_path"]
    if not os.path.isfile(src):
        return
    dst = os.path.join(bdir, f"{panel['id']}_orig.png")
    if not os.path.isfile(dst):
        shutil.copy2(src, dst)
        panel["backup_rel"] = os.path.relpath(dst, pdir).replace("\\", "/")


def _find_panel(proj, panel_id):
    for p in proj["panels"]:
        if p["id"] == panel_id:
            return p
    return None


@app.route("/")
def index():
    return send_from_directory(app.static_folder, "index.html")


@app.route("/api/status", methods=["GET"])
def api_status():
    st = get_tool_status()
    st["upscale_models"] = AVAILABLE_MODELS
    st["voices"] = VOICE_PRESETS
    return jsonify(st)


@app.route("/api/settings", methods=["POST"])
def api_settings():
    data = request.get_json(force=True) or {}
    cfg = save_settings(data)
    return jsonify({"ok": True, "settings": cfg})


@app.route("/api/projects", methods=["GET"])
def api_list_projects():
    projects = _ensure_default_project()
    return jsonify({"projects": projects})


@app.route("/api/projects", methods=["POST"])
def api_create_project():
    data = request.get_json(force=True) or {}
    name = (data.get("name") or "").strip() or f"漫剧项目_{time.strftime('%m%d_%H%M')}"
    pid = "proj_" + uuid.uuid4().hex[:8]
    pdir = _project_dir(pid)
    os.makedirs(os.path.join(pdir, "images"), exist_ok=True)
    os.makedirs(os.path.join(pdir, "audio"), exist_ok=True)
    os.makedirs(os.path.join(pdir, "backups"), exist_ok=True)
    proj = {
        "id": pid,
        "name": name,
        "created_at": int(time.time()),
        "updated_at": int(time.time()),
        "panels": [],
    }
    _save_project(proj)
    return jsonify({"ok": True, "project": proj})


@app.route("/api/projects/<pid>", methods=["DELETE"])
def api_delete_project(pid):
    pdir = _project_dir(pid)
    if os.path.isdir(pdir):
        shutil.rmtree(pdir, ignore_errors=True)
    return jsonify({"ok": True})


@app.route("/api/projects/<pid>/upload", methods=["POST"])
def api_upload_panels(pid):
    proj = _load_project(pid)
    if not proj:
        return jsonify({"error": "项目不存在"}), 404
    files = request.files.getlist("files")
    if not files:
        return jsonify({"error": "请选择至少一张图片"}), 400
    img_dir = os.path.join(_project_dir(pid), "images")
    os.makedirs(img_dir, exist_ok=True)
    added = []
    for f in files:
        ext = os.path.splitext(f.filename or "")[1].lower()
        if ext not in (".png", ".jpg", ".jpeg", ".webp", ".bmp"):
            continue
        dst = os.path.join(img_dir, f"img_{uuid.uuid4().hex[:8]}{ext}")
        f.save(dst)
        added.append(_add_panel_record(proj, dst))
    _save_project(proj)
    return jsonify({"ok": True, "added": len(added), "project": proj})


@app.route("/api/projects/<pid>/panels/<panel_id>", methods=["PATCH", "DELETE"])
def api_panel_ops(pid, panel_id):
    proj = _load_project(pid)
    if not proj:
        return jsonify({"error": "项目不存在"}), 404
    panel = _find_panel(proj, panel_id)
    if not panel:
        return jsonify({"error": "分镜不存在"}), 404

    if request.method == "DELETE":
        proj["panels"] = [p for p in proj["panels"] if p["id"] != panel_id]
        _save_project(proj)
        return jsonify({"ok": True, "project": proj})

    data = request.get_json(force=True) or {}
    if "text" in data:
        panel["text"] = str(data["text"])
    if "keyframe" in data:
        panel["keyframe"] = str(data["keyframe"])
    if "duration" in data:
        try:
            panel["duration"] = max(0.5, float(data["duration"]))
        except Exception:
            pass
    _save_project(proj)
    return jsonify({"ok": True, "panel": panel, "project": proj})


@app.route("/api/projects/<pid>/panels/blank", methods=["POST"])
def api_insert_blank_panel(pid):
    proj = _load_project(pid)
    if not proj:
        return jsonify({"error": "项目不存在"}), 404
    data = request.get_json(silent=True) or {}
    insert_index = data.get("insert_index")
    text = str(data.get("text") or "")
    panel = _add_panel_record(proj, image_path=None, text=text, insert_index=insert_index)
    _save_project(proj)
    return jsonify({"ok": True, "panel": panel, "project": proj})


@app.route("/api/projects/<pid>/capture", methods=["POST"])
def api_capture_image(pid):
    """接收左侧拉框截图或 Ctrl+V 粘贴的 base64 图片，写入指定分镜行或新建一行"""
    proj = _load_project(pid)
    if not proj:
        return jsonify({"error": "项目不存在"}), 404
    data = request.get_json(force=True) or {}
    img_b64 = data.get("image_data_url", "")
    panel_id = data.get("panel_id")
    if not img_b64:
        return jsonify({"error": "未收到截图数据"}), 400
    if "," in img_b64:
        img_b64 = img_b64.split(",", 1)[1]
    raw = base64.b64decode(img_b64)

    img_dir = os.path.join(_project_dir(pid), "images")
    os.makedirs(img_dir, exist_ok=True)
    dst = os.path.join(img_dir, f"cap_{uuid.uuid4().hex[:8]}.png")
    with open(dst, "wb") as f:
        f.write(raw)

    if panel_id:
        panel = _find_panel(proj, panel_id)
        if panel:
            with Image.open(dst) as im:
                panel["width"], panel["height"] = im.size
            panel["image_path"] = dst
            panel["image_rel"] = os.path.relpath(dst, _project_dir(pid)).replace("\\", "/")
            panel["backup_rel"] = None
            panel["ver"] = int(time.time() * 1000)
            _save_project(proj)
            return jsonify({"ok": True, "panel": panel, "project": proj})

    panel = _add_panel_record(proj, image_path=dst)
    _save_project(proj)
    return jsonify({"ok": True, "panel": panel, "project": proj})


@app.route("/api/projects/<pid>/import-script", methods=["POST"])
def api_import_script(pid):
    """按行批量导入解说文案，自动生成/填充对应分镜行"""
    proj = _load_project(pid)
    if not proj:
        return jsonify({"error": "项目不存在"}), 404
    data = request.get_json(force=True) or {}
    script = str(data.get("script") or "")
    lines = [ln.strip() for ln in script.replace("\r\n", "\n").split("\n") if ln.strip()]
    if not lines:
        return jsonify({"error": "文案内容为空"}), 400
    for ln in lines:
        _add_panel_record(proj, image_path=None, text=ln)
    _save_project(proj)
    return jsonify({"ok": True, "count": len(lines), "project": proj})


@app.route("/api/projects/<pid>/batch-update", methods=["POST"])
def api_batch_update(pid):
    proj = _load_project(pid)
    if not proj:
        return jsonify({"error": "项目不存在"}), 404
    data = request.get_json(force=True) or {}
    kf = data.get("keyframe")
    for p in proj["panels"]:
        if kf is not None:
            p["keyframe"] = str(kf)
    _save_project(proj)
    return jsonify({"ok": True, "project": proj})


@app.route("/api/projects/<pid>/export-text", methods=["GET"])
def api_export_text(pid):
    proj = _load_project(pid)
    if not proj:
        return jsonify({"error": "项目不存在"}), 404
    lines = [p.get("text", "").strip() for p in proj["panels"] if p.get("text", "").strip()]
    content = "\n".join(lines)
    return Response(
        content.encode("utf-8"),
        mimetype="text/plain; charset=utf-8",
        headers={"Content-Disposition": f"attachment; filename=script_{pid}.txt"},
    )


@app.route("/api/projects/<pid>/export-images", methods=["GET"])
def api_export_images(pid):
    proj = _load_project(pid)
    if not proj:
        return jsonify({"error": "项目不存在"}), 404
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for i, p in enumerate(proj["panels"]):
            ip = p.get("image_path")
            if ip and os.path.isfile(ip):
                ext = os.path.splitext(ip)[1] or ".png"
                zf.write(ip, f"{i+1:03d}{ext}")
    buf.seek(0)
    return send_file(
        buf,
        mimetype="application/zip",
        as_attachment=True,
        download_name=f"images_{pid}.zip",
    )


@app.route("/api/projects/<pid>/reorder", methods=["POST"])
def api_reorder_panels(pid):
    proj = _load_project(pid)
    if not proj:
        return jsonify({"error": "项目不存在"}), 404
    data = request.get_json(force=True) or {}
    order = data.get("order") or []
    by_id = {p["id"]: p for p in proj["panels"]}
    new_panels = [by_id[i] for i in order if i in by_id]
    for p in proj["panels"]:
        if p["id"] not in order:
            new_panels.append(p)
    proj["panels"] = new_panels
    _save_project(proj)
    return jsonify({"ok": True, "project": proj})


@app.route("/api/projects/<pid>/panels/<panel_id>/revert", methods=["POST"])
def api_revert_panel(pid, panel_id):
    proj = _load_project(pid)
    if not proj:
        return jsonify({"error": "项目不存在"}), 404
    panel = _find_panel(proj, panel_id)
    if not panel or not panel.get("backup_rel"):
        return jsonify({"error": "该分镜没有可还原的原始备份"}), 400
    backup_path = os.path.join(_project_dir(pid), panel["backup_rel"])
    if not os.path.isfile(backup_path):
        return jsonify({"error": "备份文件不存在"}), 404
    shutil.copy2(backup_path, panel["image_path"])
    with Image.open(panel["image_path"]) as im:
        panel["width"], panel["height"] = im.size
    panel["ver"] = int(time.time() * 1000)
    _save_project(proj)
    return jsonify({"ok": True, "panel": panel, "project": proj})


@app.route("/api/media/<pid>/<path:relpath>")
def api_media(pid, relpath):
    pdir = _project_dir(pid)
    full = os.path.abspath(os.path.join(pdir, relpath))
    if not full.startswith(os.path.abspath(pdir)) or not os.path.isfile(full):
        return jsonify({"error": "文件不存在"}), 404
    return send_file(full)


@app.route("/api/slice", methods=["POST"])
def api_slice():
    pid = request.form.get("project_id")
    proj = _load_project(pid)
    if not proj:
        return jsonify({"error": "项目不存在"}), 404
    f = request.files.get("file")
    if not f:
        return jsonify({"error": "请上传需要切分的漫画长图"}), 400

    pdir = _project_dir(pid)
    tmp_dir = os.path.join(pdir, "uploads")
    img_dir = os.path.join(pdir, "images")
    os.makedirs(tmp_dir, exist_ok=True)
    os.makedirs(img_dir, exist_ok=True)

    ext = os.path.splitext(f.filename or ".png")[1] or ".png"
    src_path = os.path.join(tmp_dir, f"long_{uuid.uuid4().hex[:8]}{ext}")
    f.save(src_path)

    mode = request.form.get("mode", "auto")
    min_height = int(request.form.get("min_height", 320))
    max_height = int(request.form.get("max_height", 1800))
    std_threshold = float(request.form.get("std_threshold", 8.0))
    fixed_height = int(request.form.get("fixed_height", 1280))
    trim = request.form.get("trim_whitespace", "true").lower() == "true"

    try:
        slices = slice_comic_image(
            src_path,
            img_dir,
            mode=mode,
            min_height=min_height,
            max_height=max_height,
            std_threshold=std_threshold,
            fixed_height=fixed_height,
            trim_whitespace=trim,
            prefix=f"slice_{uuid.uuid4().hex[:4]}",
        )
        for s in slices:
            _add_panel_record(proj, s["path"])
        _save_project(proj)
        return jsonify({"ok": True, "count": len(slices), "project": proj})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/extract-frames", methods=["POST"])
def api_extract_frames():
    pid = request.form.get("project_id")
    proj = _load_project(pid)
    if not proj:
        return jsonify({"error": "项目不存在"}), 404
    f = request.files.get("file")
    if not f:
        return jsonify({"error": "请上传需要抽帧的视频文件"}), 400

    pdir = _project_dir(pid)
    tmp_dir = os.path.join(pdir, "uploads")
    img_dir = os.path.join(pdir, "images")
    os.makedirs(tmp_dir, exist_ok=True)
    os.makedirs(img_dir, exist_ok=True)

    ext = os.path.splitext(f.filename or ".mp4")[1] or ".mp4"
    src_path = os.path.join(tmp_dir, f"vid_{uuid.uuid4().hex[:8]}{ext}")
    f.save(src_path)

    sample_fps = float(request.form.get("sample_fps", 1.0))
    dedup = request.form.get("dedup", "true").lower() == "true"
    similarity = float(request.form.get("similarity", 0.92))
    max_frames = int(request.form.get("max_frames", 100))

    try:
        res = extract_video_frames(
            src_path,
            img_dir,
            sample_fps=sample_fps,
            dedup=dedup,
            similarity_threshold=similarity,
            max_frames=max_frames,
            prefix=f"vf_{uuid.uuid4().hex[:4]}",
        )
        for fr in res["frames"]:
            _add_panel_record(proj, fr["path"])
        _save_project(proj)
        return jsonify({"ok": True, "summary": res, "project": proj})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/inpaint", methods=["POST"])
def api_inpaint():
    data = request.get_json(force=True) or {}
    pid = data.get("project_id")
    panel_id = data.get("panel_id")
    mask_b64 = data.get("mask_data_url", "")
    engine = data.get("engine", "lama")

    proj = _load_project(pid)
    if not proj:
        return jsonify({"error": "项目不存在"}), 404
    panel = _find_panel(proj, panel_id)
    if not panel:
        return jsonify({"error": "分镜不存在"}), 404
    if not mask_b64:
        return jsonify({"error": "请先在画面上涂抹需要擦除的区域"}), 400

    if "," in mask_b64:
        mask_b64 = mask_b64.split(",", 1)[1]
    mask_bytes = base64.b64decode(mask_b64)

    cfg = load_settings()
    try:
        _backup_panel_image(proj, panel)
        inpaint_image(
            panel["image_path"],
            mask_bytes,
            panel["image_path"],
            model_path=cfg["lama_model_path"],
            engine=engine,
        )
        panel["ver"] = int(time.time() * 1000)
        _save_project(proj)
        return jsonify({"ok": True, "panel": panel, "project": proj})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/upscale", methods=["POST"])
def api_upscale():
    data = request.get_json(force=True) or {}
    pid = data.get("project_id")
    panel_ids = data.get("panel_ids") or []
    model_name = data.get("model_name", "realesrgan-x4plus-anime")
    scale = int(data.get("scale", 4))

    proj = _load_project(pid)
    if not proj:
        return jsonify({"error": "项目不存在"}), 404
    if not panel_ids:
        panel_ids = [p["id"] for p in proj["panels"]]

    cfg = load_settings()
    done = 0
    errors = []
    for panel_id in panel_ids:
        panel = _find_panel(proj, panel_id)
        if not panel or not os.path.isfile(panel["image_path"]):
            continue
        try:
            _backup_panel_image(proj, panel)
            tmp_out = panel["image_path"] + ".up.png"
            upscale_image(
                panel["image_path"],
                tmp_out,
                exe_path=cfg["realesrgan_exe"],
                models_dir=cfg["realesrgan_models"],
                model_name=model_name,
                scale=scale,
            )
            shutil.move(tmp_out, panel["image_path"])
            with Image.open(panel["image_path"]) as im:
                panel["width"], panel["height"] = im.size
            panel["ver"] = int(time.time() * 1000)
            done += 1
        except Exception as e:
            errors.append(f"{panel_id}: {e}")

    _save_project(proj)
    return jsonify({"ok": len(errors) == 0, "done": done, "errors": errors, "project": proj})


@app.route("/api/typeset", methods=["POST"])
def api_typeset():
    data = request.get_json(force=True) or {}
    pid = data.get("project_id")
    panel_id = data.get("panel_id")
    text = (data.get("text") or "").strip()
    if not text:
        return jsonify({"error": "请输入需要嵌字的台词内容"}), 400

    proj = _load_project(pid)
    if not proj:
        return jsonify({"error": "项目不存在"}), 404
    panel = _find_panel(proj, panel_id)
    if not panel:
        return jsonify({"error": "分镜不存在"}), 404

    cfg = load_settings()
    try:
        _backup_panel_image(proj, panel)
        typeset_comic_text(
            panel["image_path"],
            panel["image_path"],
            text=text,
            fonts_dir=cfg["fonts_dir"],
            font_name=data.get("font_name", "zh-hans.ttf"),
            font_size=int(data.get("font_size", 36)),
            x_ratio=float(data.get("x_ratio", 0.5)),
            y_ratio=float(data.get("y_ratio", 0.85)),
            max_width_ratio=float(data.get("max_width_ratio", 0.8)),
            text_color=data.get("text_color", "#111111"),
            stroke_color=data.get("stroke_color", "#FFFFFF"),
            stroke_width=int(data.get("stroke_width", 3)),
            bg_enabled=bool(data.get("bg_enabled", True)),
            bg_color=data.get("bg_color", "#FFFFFF"),
            bg_opacity=int(data.get("bg_opacity", 235)),
            align=data.get("align", "center"),
        )
        panel["ver"] = int(time.time() * 1000)
        _save_project(proj)
        return jsonify({"ok": True, "panel": panel, "project": proj})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/tts", methods=["POST"])
def api_tts():
    data = request.get_json(force=True) or {}
    pid = data.get("project_id")
    panel_ids = data.get("panel_ids") or []
    voice = data.get("voice", "zh-CN-YunxiNeural")
    rate = data.get("rate", "+0%")
    pitch = data.get("pitch", "+0Hz")

    proj = _load_project(pid)
    if not proj:
        return jsonify({"error": "项目不存在"}), 404
    if not panel_ids:
        panel_ids = [p["id"] for p in proj["panels"] if (p.get("text") or "").strip()]

    cfg = load_settings()
    audio_dir = os.path.join(_project_dir(pid), "audio")
    os.makedirs(audio_dir, exist_ok=True)

    done = 0
    errors = []
    for panel_id in panel_ids:
        panel = _find_panel(proj, panel_id)
        if not panel or not (panel.get("text") or "").strip():
            continue
        try:
            out_mp3 = os.path.join(audio_dir, f"{panel_id}.mp3")
            res = generate_tts_audio(
                panel["text"],
                out_mp3,
                python_exe=cfg["edge_tts_python"],
                voice=voice,
                rate=rate,
                pitch=pitch,
            )
            panel["audio_path"] = res["audio_path"]
            panel["caption_cues"] = res.get("caption_cues", [])
            panel["caption_source_text"] = (panel.get("text") or "").strip()
            if res.get("audio_duration"):
                panel["audio_duration"] = res["audio_duration"]
            panel["audio_rel"] = os.path.relpath(res["audio_path"], _project_dir(pid)).replace("\\", "/")
            panel["duration"] = res["duration"]
            panel["ver"] = int(time.time() * 1000)
            done += 1
        except Exception as e:
            errors.append(f"{panel_id}: {e}")

    _save_project(proj)
    return jsonify({"ok": len(errors) == 0, "done": done, "errors": errors, "project": proj})


@app.route("/api/export-jianying", methods=["POST"])
def api_export_jianying():
    pid = request.form.get("project_id") if request.form else None
    if not pid:
        data = request.get_json(silent=True) or {}
        pid = data.get("project_id")
        aspect = data.get("aspect", "9:16")
        motion_mode = data.get("motion_mode", "alternate_y")
        default_duration = float(data.get("default_duration", 3.5))
        include_subtitles = bool(data.get("include_subtitles", True))
        bgm_volume = float(data.get("bgm_volume", 0.18))
        bgm_path = None
    else:
        aspect = request.form.get("aspect", "9:16")
        motion_mode = request.form.get("motion_mode", "alternate_y")
        default_duration = float(request.form.get("default_duration", 3.5))
        include_subtitles = request.form.get("include_subtitles", "true").lower() == "true"
        bgm_volume = float(request.form.get("bgm_volume", 0.18))
        bgm_path = None
        bgm_file = request.files.get("bgm")
        if bgm_file and bgm_file.filename:
            up_dir = os.path.join(_project_dir(pid), "uploads")
            os.makedirs(up_dir, exist_ok=True)
            ext = os.path.splitext(bgm_file.filename)[1] or ".mp3"
            bgm_path = os.path.join(up_dir, f"bgm_{uuid.uuid4().hex[:6]}{ext}")
            bgm_file.save(bgm_path)

    proj = _load_project(pid)
    if not proj:
        return jsonify({"error": "项目不存在"}), 404

    cfg = load_settings()
    try:
        res = export_jianying_draft(
            project_name=proj["name"],
            panels=proj["panels"],
            drafts_root_dir=cfg["jianying_drafts_dir"],
            aspect=aspect,
            motion_mode=motion_mode,
            default_duration=default_duration,
            include_subtitles=include_subtitles,
            bgm_path=bgm_path,
            bgm_volume=bgm_volume,
        )
        return jsonify({"ok": True, "result": res})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/open-folder", methods=["POST"])
def api_open_folder():
    data = request.get_json(force=True) or {}
    path = data.get("path", "")
    if path and os.path.exists(path) and os.name == "nt":
        subprocess.Popen(["explorer", os.path.normpath(path)])
        return jsonify({"ok": True})
    return jsonify({"error": "目录不存在"}), 404


if __name__ == "__main__":
    import socket
    import threading
    import webbrowser

    cfg = load_settings()
    port = int(cfg.get("port", 8765))
    url = f"http://127.0.0.1:{port}"

    def _launch_browser():
        if os.environ.get("COMIC_STUDIO_NO_BROWSER") == "1":
            return
        try:
            if os.name == "nt":
                os.startfile(url)
            else:
                webbrowser.open(url)
        except Exception:
            webbrowser.open(url)

    # 如果端口已经在运行，直接打开浏览器并退出，避免端口冲突
    already_running = False
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.3):
            already_running = True
    except OSError:
        already_running = False

    if already_running:
        print(f"漫创工坊已在运行中，正在直接打开浏览器: {url}")
        _launch_browser()
    else:
        def _open_when_ready():
            for _ in range(50):
                try:
                    with socket.create_connection(("127.0.0.1", port), timeout=0.3):
                        break
                except OSError:
                    time.sleep(0.2)
            _launch_browser()

        threading.Thread(target=_open_when_ready, daemon=True).start()
        print(f"漫创工坊 ComicStudio 已启动: {url}")
        app.run(host="127.0.0.1", port=port, debug=False, threaded=True)
