import os
import io
from ipaddress import ip_address
import re
import time
import uuid
import tempfile
from pathlib import Path
import base64
import zipfile
import subprocess
from urllib.parse import urlsplit
from flask import Flask, g, has_request_context, request, jsonify, send_from_directory, send_file, Response

from config import load_settings, read_user_settings, resolve_data_dir, save_settings, get_tool_status
from engines import project_store as store
from engines.web_project import WebProject, local_file
from engines.slicer import slice_comic_image
from engines.video_frames import extract_video_frames
from engines.inpaint import inpaint_image
from engines.upscaler import upscale_image, AVAILABLE_MODELS
from engines.typeset_tts import typeset_comic_text, generate_tts_audio, VOICE_PRESETS
from engines.jianying import export_jianying_draft

app = Flask(__name__, static_folder="static", static_url_path="/static")
_WEB_SETTINGS = {"data_dir", "jianying_drafts_dir", "realesrgan_exe", "lama_model_path", "fonts_dir"}
_LOCAL_HOST = re.compile(r"(?:127\.0\.0\.1|localhost|\[::1\])(?::[0-9]{1,5})?", re.IGNORECASE)


def _local_origin(url, *, referer=False):
    parts = urlsplit(url)
    if (parts.scheme not in ("http", "https") or not _LOCAL_HOST.fullmatch(parts.netloc)
            or not referer and (parts.path or parts.query or parts.fragment)
            or parts.port == 0):
        raise ValueError("无效的本机来源")
    return parts.scheme, parts.hostname, parts.port or (443 if parts.scheme == "https" else 80)


@app.before_request
def _local_request():
    """No cross-site reads or form writes. Local non-browser clients may omit Origin."""
    try:
        host = request.environ.get("HTTP_HOST", "")
        if not _LOCAL_HOST.fullmatch(host) or not ip_address(request.remote_addr or "").is_loopback:
            raise ValueError
        local = _local_origin(f"{request.scheme}://{host}")
        if request.headers.get("Sec-Fetch-Site") not in (None, "none", "same-origin"):
            raise ValueError
        for header in ("Origin", "Referer"):
            if header in request.headers and _local_origin(request.headers[header], referer=header == "Referer") != local:
                raise ValueError
    except ValueError:
        return jsonify(error="仅允许本机同源访问。"), 403


@app.after_request
def _protect_local_data(response):
    response.headers["Cross-Origin-Resource-Policy"] = "same-origin"
    response.headers["X-Frame-Options"] = "SAMEORIGIN"
    response.headers["X-Content-Type-Options"] = "nosniff"
    if request.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store"
    return response


def _web_settings(settings):
    public = {k: settings[k] for k in _WEB_SETTINGS if isinstance(settings.get(k), str)}
    if type(settings.get("port")) is int and 0 < settings["port"] <= 65535:
        public["port"] = settings["port"]
    return public


def _projects_root():
    if has_request_context() and hasattr(g, "project_root"):
        return g.project_root
    root = Path(load_settings()["data_dir"]) / "projects"
    if not root.is_dir():
        raise FileNotFoundError("作品库不可用，请检查数据目录或重新连接磁盘。")
    if has_request_context():
        g.project_root = root
    return root


def _initialize_library():
    # Only the first launch with no configured path may provision a new library.
    if "data_dir" not in read_user_settings():
        library = Path(load_settings()["data_dir"])
        library.mkdir(exist_ok=True)
        (library / "projects").mkdir(exist_ok=True)
    return _projects_root()


def _project_dir(pid):
    return str(store.project_directory(_projects_root(), pid))


def _load_project(pid):
    expected = request.headers.get("If-Match") if has_request_context() else None
    if expected is not None:
        expected = expected.strip('"')
    try:
        return WebProject(_projects_root(), pid, expected)
    except FileNotFoundError:
        if expected:
            raise store.ProjectConflict("工程已移走或删除，请刷新页面。") from None
        return None


def _save_project(proj):
    return proj.save("网页编辑")


def _project_response(project, **values):
    return jsonify(project=project, revision=project.revision, **values)


def _catalog(root):
    failures, revisions = {}, {}
    projects = store.list_projects(root, failures=failures, revisions=revisions)
    if not projects and not failures:
        store.ensure_first_project(root, "我的第一个漫剧项目")
        projects = store.list_projects(root, failures=failures, revisions=revisions)
    return projects, revisions, failures


def _ensure_default_project():
    root = _initialize_library()
    return [WebProject(root, p["id"]) for p in _catalog(root)[0]]


def _add_panel_record(proj, image_path=None, text="", duration=3.5, insert_index=None):
    return proj.add_panel(image_path, text, duration, insert_index)


def _scratch():
    if not hasattr(g, "web_scratch"):
        g.web_scratch = tempfile.TemporaryDirectory(prefix="comic-web-")
    return Path(g.web_scratch.name)


@app.teardown_request
def _clear_scratch(error):
    scratch = g.pop("web_scratch", None)
    if scratch is not None:
        scratch.cleanup()


@app.errorhandler(store.ProjectConflict)
def _conflict(exc):
    return jsonify(error=str(exc)), 409


@app.errorhandler(ValueError)
def _invalid(exc):
    return jsonify(error=str(exc)), 400


@app.errorhandler(OSError)
def _io_error(exc):
    return jsonify(error=str(exc)), 500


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
    status = get_tool_status()
    st = {k: v for k, v in status.items() if isinstance(v, bool) and k.endswith("_ready")}
    st["fonts"] = status.get("fonts", [])
    st["jianying_dir_exists"] = bool(status.get("jianying_dir_exists"))
    st["settings"] = _web_settings(status["settings"])
    st["upscale_models"] = AVAILABLE_MODELS
    st["voices"] = VOICE_PRESETS
    return jsonify(st)


@app.route("/api/settings", methods=["POST"])
def api_settings():
    data = request.get_json(force=True)
    if not isinstance(data, dict):
        return jsonify(error="设置格式无效。"), 400
    data = _web_settings(data)
    if not data:
        return jsonify(error="没有可保存的设置。"), 400
    if "data_dir" in data:
        directory = Path(resolve_data_dir(data["data_dir"]))
        if not (directory / "projects").is_dir():
            return jsonify(error="请选择包含 projects 的现有作品库。"), 400
        if directory == Path(load_settings()["data_dir"]):
            data.pop("data_dir")
    cfg = save_settings(data)
    return jsonify({"ok": True, "settings": _web_settings(cfg)})


@app.route("/api/projects", methods=["GET"])
def api_list_projects():
    projects, revisions, failures = _catalog(_projects_root())
    return jsonify(projects=projects, revisions=revisions, failures=failures)


@app.route("/api/projects", methods=["POST"])
def api_create_project():
    data = request.get_json(force=True) or {}
    name = (data.get("name") or "").strip() or f"漫剧项目_{time.strftime('%m%d_%H%M')}"
    root = _projects_root()
    created = store.create_project(root, name, require_existing=True, empty=True)
    return _project_response(WebProject(root, created["id"]), ok=True)


@app.route("/api/projects/<pid>", methods=["DELETE"])
def api_delete_project(pid):
    proj = _load_project(pid)
    if proj is None:
        return jsonify({"error": "项目不存在"}), 404
    store.archive_projects(proj.root, [pid], expected_revisions={pid: proj.revision})
    return jsonify(ok=True)


@app.route("/api/projects/restore", methods=["POST"])
def api_restore_projects():
    count = store.restore_latest(_projects_root())
    return jsonify(ok=True, count=count)


@app.route("/api/projects/<pid>/upload", methods=["POST"])
def api_upload_panels(pid):
    proj = _load_project(pid)
    if not proj:
        return jsonify({"error": "项目不存在"}), 404
    files = request.files.getlist("files")
    if not files:
        return jsonify({"error": "请选择至少一张图片"}), 400
    img_dir = _scratch()
    added = []
    for f in files:
        ext = os.path.splitext(f.filename or "")[1].lower()
        if ext not in (".png", ".jpg", ".jpeg", ".webp", ".bmp"):
            continue
        dst = os.path.join(img_dir, f"img_{uuid.uuid4().hex[:8]}{ext}")
        f.save(dst)
        added.append(_add_panel_record(proj, dst))
    _save_project(proj)
    return _project_response(proj, ok=True, added=len(added))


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
        return _project_response(proj, ok=True)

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
    return _project_response(proj, ok=True, panel=panel)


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
    return _project_response(proj, ok=True, panel=panel)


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

    img_dir = _scratch()
    dst = img_dir / "capture.png"
    dst.write_bytes(raw)
    if panel_id:
        panel = _find_panel(proj, panel_id)
        if not panel:
            return jsonify(error="分镜已移走，请刷新页面。"), 409
        proj.replace_image(panel, dst)
    else:
        panel = _add_panel_record(proj, image_path=dst)
    _save_project(proj)
    return _project_response(proj, ok=True, panel=panel)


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
    return _project_response(proj, ok=True, count=len(lines))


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
    return _project_response(proj, ok=True)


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
            if p.get("image_rel") or p.get("image_path"):
                ip = str(proj.source_image(p))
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
    if (not isinstance(order, list) or any(not isinstance(i, str) or i not in by_id for i in order)
            or len(order) != len(set(order))):
        return jsonify(error="分镜顺序不完整或包含重复编号。"), 400
    new_panels = [by_id[i] for i in order]
    for p in proj["panels"]:
        if p["id"] not in order:
            new_panels.append(p)
    proj["panels"] = new_panels
    _save_project(proj)
    return _project_response(proj, ok=True)


@app.route("/api/projects/<pid>/panels/<panel_id>/revert", methods=["POST"])
def api_revert_panel(pid, panel_id):
    proj = _load_project(pid)
    if not proj:
        return jsonify({"error": "项目不存在"}), 404
    panel = _find_panel(proj, panel_id)
    if not panel or not panel.get("backup_rel"):
        return jsonify({"error": "该分镜没有可还原的原始备份"}), 400
    backup_path = local_file(proj.directory, panel["backup_rel"])
    proj.replace_image(panel, backup_path, derived=True)
    _save_project(proj)
    return _project_response(proj, ok=True, panel=panel)


@app.route("/api/media/<pid>/<path:relpath>")
def api_media(pid, relpath):
    try:
        return send_file(local_file(_project_dir(pid), relpath))
    except (OSError, ValueError):
        return jsonify({"error": "文件不存在"}), 404


@app.route("/api/slice", methods=["POST"])
def api_slice():
    pid = request.form.get("project_id")
    proj = _load_project(pid)
    if not proj:
        return jsonify({"error": "项目不存在"}), 404
    f = request.files.get("file")
    if not f:
        return jsonify({"error": "请上传需要切分的漫画长图"}), 400

    tmp_dir = img_dir = str(_scratch())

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
        return _project_response(proj, ok=True, count=len(slices))
    except store.ProjectConflict:
        raise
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

    tmp_dir = img_dir = str(_scratch())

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
            panel = _add_panel_record(proj, fr["path"])
            fr.update(path=panel["image_path"], filename=Path(panel["image_path"]).name)
        _save_project(proj)
        return _project_response(proj, ok=True, summary=res)
    except store.ProjectConflict:
        raise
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
        target = _scratch() / "inpaint.png"
        inpaint_image(
            str(proj.source_image(panel)),
            mask_bytes,
            str(target),
            model_path=cfg["lama_model_path"],
            engine=engine,
        )
        proj.replace_image(panel, target, derived=True)
        _save_project(proj)
        return _project_response(proj, ok=True, panel=panel)
    except store.ProjectConflict:
        raise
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
        if not panel or not (panel.get("image_rel") or panel.get("image_path")):
            continue
        try:
            target = _scratch() / f"up_{uuid.uuid4().hex}.png"
            upscale_image(
                str(proj.source_image(panel)),
                str(target),
                exe_path=cfg["realesrgan_exe"],
                models_dir=cfg["realesrgan_models"],
                model_name=model_name,
                scale=scale,
            )
            proj.replace_image(panel, target, derived=True)
            done += 1
        except Exception as e:
            errors.append(f"{panel_id}: {e}")

    _save_project(proj)
    return _project_response(proj, ok=not errors, done=done, errors=errors)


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
        target = _scratch() / "typeset.png"
        typeset_comic_text(
            str(proj.source_image(panel)),
            str(target),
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
        proj.replace_image(panel, target, derived=True)
        _save_project(proj)
        return _project_response(proj, ok=True, panel=panel)
    except store.ProjectConflict:
        raise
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
    audio_dir = _scratch()

    done = 0
    errors = []
    for panel_id in panel_ids:
        panel = _find_panel(proj, panel_id)
        if not panel or not (panel.get("text") or "").strip():
            continue
        try:
            out_mp3 = str(audio_dir / f"{uuid.uuid4().hex}.mp3")
            res = generate_tts_audio(
                panel["text"],
                out_mp3,
                python_exe=cfg["edge_tts_python"],
                voice=voice,
                rate=rate,
                pitch=pitch,
            )
            proj.replace_audio(panel, res)
            done += 1
        except Exception as e:
            errors.append(f"{panel_id}: {e}")

    _save_project(proj)
    return _project_response(proj, ok=not errors, done=done, errors=errors)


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
            up_dir = _scratch()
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
    except store.ProjectConflict:
        raise
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/open-folder", methods=["POST"])
def api_open_folder():
    data = request.get_json(force=True) or {}
    path = data.get("path", "")
    if (os.name == "nt" and isinstance(path, str) and re.match(r"^[A-Za-z]:[\\/]", path)
            and os.path.isdir(path)):
        subprocess.Popen(["explorer", os.path.normpath(path)])
        return jsonify({"ok": True})
    return jsonify({"error": "目录不存在"}), 404


if __name__ == "__main__":
    import socket
    import threading
    import webbrowser

    _initialize_library()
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
