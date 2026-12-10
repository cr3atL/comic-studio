"""Per-tab reading positions shared by the Chrome and Qt browser hosts."""
import json
import math
from pathlib import Path

from PyQt6 import sip
from PyQt6.QtCore import QTimer, QUrl


# The document and a large scrollable reader inside a SPA are both valid viewports.
_SCROLLER = """
const doc = document.scrollingElement || document.documentElement;
let sc = doc, range = doc.scrollHeight - innerHeight;
for (const el of document.querySelectorAll('main,section,article,div')) {
  if (el.clientWidth < innerWidth*.45 || el.clientHeight < innerHeight*.45) continue;
  const r = el.scrollHeight-el.clientHeight;
  if (r > range+100 && /auto|scroll/.test(getComputedStyle(el).overflowY)) { sc=el; range=r; }
}
const edge = sc===doc ? 0 : sc.getBoundingClientRect().top + sc.clientTop;
const images = Array.from(sc.querySelectorAll('img')).filter(i=>i.clientWidth>=80);
const src = i=>i.dataset.src || i.currentSrc || i.src || '';
"""
_READ = "(()=>{" + _SCROLLER + """
const i = images.find(i=>i.getBoundingClientRect().bottom>edge);
return {x:sc.scrollLeft, y:sc.scrollTop, src:i?src(i):'', index:i?images.indexOf(i):-1,
        offset:i?edge-i.getBoundingClientRect().top:0, url:location.href};
})()
"""
WATCH_READING_INPUT = """
if (!window.__comicReadRestore) {
  const state={manual:false}; window.__comicReadRestore=state;
  const stop=e=>{if(e.isTrusted)state.manual=true;};
  for(const name of ['wheel','touchstart','pointerdown']) addEventListener(name,stop,{capture:true,passive:true});
  addEventListener('keydown',e=>{if(['Home','End','PageDown','PageUp','ArrowDown','ArrowUp',' '].includes(e.key))stop(e);},true);
}
"""
_RESTORE = "(p=>{" + _SCROLLER + WATCH_READING_INPUT + """
if (window.__comicReadRestore.manual) return 'manual';
let i = p.src ? images.find(i=>src(i)===p.src) : null;
if (!i && p.index>=0) i=images[Math.min(p.index,images.length-1)];
let target=p.y||0;
if (i && i.complete && i.naturalWidth)
  target=sc.scrollTop+i.getBoundingClientRect().top-edge+(p.offset||0);
sc.scrollTo({left:p.x||0,top:target,behavior:'instant'});
if (i && p.src && src(i)===p.src && (!i.complete || !i.naturalWidth)) return 'unavailable';
return Math.abs(sc.scrollTop-target)<=2 && (!p.src || (i && src(i)===p.src && i.complete))
  ? 'found' : 'waiting';
})"""


def project_directory(data_dir, project_id):
    root = (Path(data_dir) / "projects").resolve()
    if not project_id or Path(project_id).name != project_id or project_id in (".", ".."):
        raise ValueError("无效的分集工程 ID")
    project = (root / project_id).resolve()
    if project.parent != root:
        raise ValueError("工程目录超出数据目录")
    return project


def zoom_value(value):
    try:
        n = float(value)
        return max(.3, min(2.5, n)) if math.isfinite(n) else 1.
    except (TypeError, ValueError, OverflowError):
        return 1.


def coordinate(value):
    if isinstance(value, int) or (isinstance(value, float) and math.isfinite(value)):
        return max(-2147483647, min(2147483647, int(value)))
    return 0


def encode_path(filename, project):
    path = Path(filename).resolve()
    if project and path.is_relative_to(project):
        return {"relative": path.relative_to(project).as_posix()}
    return {"absolute": str(path)}


def decode_path(value, project):
    if not isinstance(value, dict):
        return None
    if project and isinstance(value.get("relative"), str):
        try:
            path = (project / value["relative"]).resolve()
        except (OSError, ValueError):
            return None
        if path.is_relative_to(project):
            return str(path)
    if isinstance(value.get("absolute"), str) and "\0" not in value["absolute"] and Path(value["absolute"]).is_absolute():
        return value["absolute"]
    return None


def snapshot(pane, callback):
    tabs = [pane.tabs.widget(i) for i in range(pane.tabs.count())]
    state = {"tabs": [], "active": pane.tabs.currentIndex()}
    pending = []
    for tab in tabs:
        if hasattr(tab, "image_paths"):
            state["tabs"].append(tab.snapshot_position(pane.project_dir))
            continue
        record = dict(getattr(tab, "_workspace_record", {}))
        url = tab.url() if not getattr(tab, "_restore_pending", False) else QUrl(record.get("url", ""))
        if url.isEmpty():
            url = QUrl(record.get("url", "about:blank"))
        if record.get("url") and QUrl(record["url"]) != url:
            record.pop("position", None)
        record.update(kind="web", url=url.toString(), zoom=tab.zoomFactor())
        if url.isLocalFile():
            record["file"] = encode_path(url.toLocalFile(), pane.project_dir)
        else:
            record.pop("file", None)
        state["tabs"].append(record)
        if getattr(tab, "_workspace_loaded", False) and not getattr(tab, "_restore_pending", False):
            pending.append((tab, record))

    waiting = {id(tab) for tab, _ in pending}
    finished = False

    def finish():
        nonlocal finished
        if not finished and not pane._workspace_closed:
            finished = True
            callback(state)

    def received(tab, record, pos):
        if finished or pane._workspace_closed:
            return
        if isinstance(pos, dict) and QUrl(pos.get("url", "")) == QUrl(record["url"]):
            record["position"] = pos
            if not sip.isdeleted(tab):
                tab._workspace_record = dict(record)
        waiting.discard(id(tab))
        if not waiting:
            finish()

    if not pending:
        finish()
        return
    for tab, record in pending:
        tab.page().runJavaScript(_READ, lambda pos, t=tab, r=record: received(t, r, pos))
    QTimer.singleShot(1500, finish)


def restore_web(pane, tab):
    record = getattr(tab, "_workspace_record", {})
    pos = record.get("position")
    if not isinstance(pos, dict) or not tab._restore_pending:
        return
    script = _RESTORE + "(" + json.dumps(pos, ensure_ascii=True) + ")"
    url = tab.url()
    generation = getattr(tab, "_restore_token", 0) + 1
    tab._restore_token = generation

    def attempt(remaining):
        if (pane._workspace_closed or sip.isdeleted(tab) or generation != tab._restore_token
                or not tab._restore_pending or tab.url() != url):
            return

        def done(result):
            if pane._workspace_closed or sip.isdeleted(tab) or generation != tab._restore_token:
                return
            if result == "manual":
                tab._restore_pending = False
            elif remaining and result != "found":
                QTimer.singleShot(250, lambda: attempt(remaining - 1))
            elif result == "found":
                # Allow layout shifts from late images before accepting the settled anchor.
                if remaining > 22:
                    QTimer.singleShot(250, lambda: attempt(remaining - 1))
                else:
                    tab._restore_pending = False
            elif result == "unavailable":
                QTimer.singleShot(2000, lambda: attempt(0))
            else:
                # A changed chapter may have only the fallback coordinate. A later
                # user scroll should still take precedence over this saved anchor.
                tab._restore_pending = False
        tab.page().runJavaScript(script, done)
    attempt(26)
