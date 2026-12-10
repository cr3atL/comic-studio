"""Build the local review tables from recorded widgets and native-window observations."""
import argparse
from collections import Counter
import json
from pathlib import Path


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


ENTRY = {
    "_AutoScrollConfigDialog":"auto-scroll", "EraserDialog":"eraser", "_EpisodePickerDialog":"episodes",
    "SliceReviewDialog":"slice-review", "_ZoomPreviewDialog":"slice-preview", "TranslatorSettingsDialog":"lobby-translator",
    "_add_current_bookmark":"bookmark-name", "_bookmark_ctx_menu":"bookmark-menu", "_on_inspect":"translate-start",
    "_open_save_chapter_menu":"save-chapter-menu","_on_chapter_export_done":"saved-chapter","_menu":"lobby-menu2",
    "_name_input":"lobby-new","_confirm_archive":"lobby-remove","_standalone_audio_trim":"lobby-trim",
    "_edit_subject":"board-framing","_pick_keyframe":"board-keyframe","_pick_simple":"board-effect",
    "_new_project":"board-new-project","_rename_project":"board-rename-project","_batch_upscale":"board-upscale",
    "_trim_master_audio_dialog":"board-trim","_import_srt_subtitles":"subtitle-mode","_batch_generate_tts":"board-tts",
    "_smart_direct_dialog":"board-director","_export_jianying_dialog":"board-jianying",
    "_import_jianying_draft_dialog":"board-import-draft","_open_export_extra_menu":"board-export-menu",
    "_generate_cover_dialog":"board-cover","_export_mp4_dialog":"board-mp4","_dialog":"release-notes",
    "SnipOverlay":"snip","SmartSnapOverlay":"snap","QMainWindow":"lobby-library","QToolTip.showText":"card-tooltip",
    "menu.addMenu":"board-effect-sub12","self.createStandardContextMenu":"board-script-context",
}
LABELS={
    "board-keyframe":"运镜","board-effect":"特效","board-transition":"转场","board-sfx":"音效",
    "board-framing":"预览取景与指定主体","board-upscale":"批量超分","board-trim":"音频剪气口",
    "board-director":"智能编排","board-jianying":"导出剪映草稿","board-tts":"选择配音音色",
    "board-cover":"生成封面","board-mp4":"导出 MP4","board-import-draft":"导入剪映草稿",
    "board-new-project":"工程菜单 → 新建工程","board-rename-project":"工程菜单 → 重命名",
    "board-cleanup":"去白边清气泡确认","lobby-new":"新建作品","lobby-add":"作品卡 → 新增分集",
    "lobby-rename":"重命名作品","lobby-remove":"移除作品确认","episode-add":"选集 → 新增",
    "episode-rename":"选集 → 重命名","episode-remove":"选集 → 移除确认",
}


def cell(value):
    return str(value).replace("|","｜").replace("\n"," ").strip()


def make_table(head, rows):
    lines=["| "+" | ".join(head)+" |","| "+" | ".join("---" for _ in head)+" |"]
    for row in rows:
        lines.append("| "+" | ".join(cell(v) for v in row)+" |")
    return "\n".join(lines)+"\n"


def write(path,title,intro,table):
    path.write_text("# "+title+"\n\n"+intro+"\n\n"+table,encoding="utf-8")


def record_entry(site,windows,native):
    file,line,method,op=site["file"],site["line"],site["kind"],site["scope"].split(".")[-1]
    if method.startswith("QFileDialog."):
        r=native[(file,line)]
        return r["evidence"],r["screenshot"]
    if method.startswith("QMessageBox."):
        key=f"template-{file[:-3]}-{line}"
        direct=next((r for r in windows.values() if not r["key"].startswith("template-")
                     and any(fr.startswith(f"{file}:{line} ") for fr in r["stack"])),None)
        if direct: return "业务分支实开",direct["screenshot"]
        return "Qt 消息模板实开，动态消息用示例参数",windows[key]["screenshot"]
    if method in ("QDesktopServices.openUrl","os.startfile"):
        return "系统文件管理器或默认浏览器，调用处静态核对",""
    if method=="QDialog" and not op: key=ENTRY[site["call"]]
    elif method=="QMenu" and op=="__init__": key="logs-menu0" if file=="main_app.py" else "board-menu1"
    elif method=="TranslatorSettingsDialog": key="browser-translator" if file=="browser_pane.py" else "lobby-translator"
    else: key=ENTRY.get(method) or ENTRY.get(op)
    if key not in windows:
        raise ValueError(f"缺少窗口证据 {site} {key}")
    return ("实际控件叠加在原页面" if method in ("SnipOverlay","SmartSnapOverlay") else "实开"),windows[key]["screenshot"]


def sheet(out,source,items):
    from PIL import Image,ImageDraw,ImageFont
    directory=out/"缩略索引"
    directory.mkdir(exist_ok=True)
    font=ImageFont.truetype("C:/Windows/Fonts/msyh.ttc",13)
    sheets=[]
    for offset in range(0,len(items),12):
        group=items[offset:offset+12]
        canvas=Image.new("RGB",(1440,((len(group)+2)//3)*245),"#d7dde0")
        draw=ImageDraw.Draw(canvas)
        for i,r in enumerate(group):
            x,y=(i%3)*480,(i//3)*245
            with Image.open(source/r["screenshot"]) as src:
                src.thumbnail((462,209))
                canvas.paste(src,(x+(480-src.width)//2,y+4+(209-src.height)//2))
            draw.text((x+8,y+215),r["key"],font=font,fill="#1e293b")
        path=directory/f"窗口-{len(sheets)+1:02d}.jpg"
        canvas.save(path,quality=88)
        sheets.append(f"[{len(sheets)+1}](缩略索引/{path.name})")
    return sheets


def report(out,run):
    source=out/run
    windows={r["key"]:r for r in read(source/"windows.json")}
    native={(r["file"],r["line"]):r for r in read(source/"native.json")}
    assert not read(source/"errors.json")
    assert all((source/r["screenshot"]).is_file() for r in (*windows.values(),*native.values()))
    full=read(source/"calls.json")
    external="独立入口"
    ex=read(out/external/"external.json")
    def link(folder,name):
        return f"[截图]({folder}/{name})" if name else "系统外部窗口"
    sites=[]
    for s in full:
        evidence,shot=record_entry(s,windows,native)
        theme="深" if s["file"] in ("lobby_pane.py","update_controller.py") else "浅"
        if s["file"]=="translator_dialog.py": theme="大厅深 / 工作台浅"
        if s["kind"]=="QMainWindow": theme="大厅深 / 工作台浅"
        if s["kind"] in ("SnipOverlay","SmartSnapOverlay"): theme="内容遮罩"
        if s["kind"].startswith("QFileDialog.") or "系统" in evidence: theme="由系统绘制"
        sites.append((f"{s['file']}:{s['line']}",s["scope"] or s["call"],s["kind"],
                      s.get("caption",s["call"][:72]),theme,evidence,link(run,shot)))
    write(out/"调用点清单.md","Qt 窗口调用点清单",
          f"共 {len(full)} 个类声明、构造、菜单或对话框调用位置。行号对应本轮 [源码 SHA-256]({run}/environment.json)。"
          "同一个构造器可能被多条入口路径复用。标准消息框逐调用位置复用原类型、父控件和消息文本，动态值取验收样本。"
          "标为模板实开的行只验证该窗的显示，业务异常本身未逐一注入。",
          make_table(["文件及行","入口方法或类","类型","标题或调用","预期","实测范围","证据"],sites))
    details=[]
    for k,r in windows.items():
        if k.startswith("template-"): continue
        result="已渲染"
        if r["expected"]=="深" and min(bytes.fromhex(r["colors"][0][0][1:]))>165:
            result="偏差：弹层主背景为 "+r["colors"][0][0]
        route=LABELS.get(k,r["route"])
        details.append((route,r["title"][:50] or r["widget"],r["expected"],r["size"],
                        f"{r['colors'][0][0]} / {r['colors'][1][0]}" if len(r["colors"])>1 else r["colors"][0][0],
                        result,link(run,r["screenshot"])))
    sheets=sheet(out,source,[r for r in windows.values() if not r["key"].startswith("template-")])
    write(out/"逐窗截图.md","逐窗截图与控件状态",
          "表中颜色为实际截图中取样最多的两个颜色，包含选中高亮、漫画内容和工具按钮。"
          f" [控件原始记录]({run}/windows.json) 包含尺寸、控件名、Tab 后的焦点、只读与禁用、字体宽度和调色板。"
          "焦点局部截图以同名的 `-focus.png` 结尾。缩略索引 "+" · ".join(sheets)+"。",
          make_table(["入口与状态","窗口或控件","预期","逻辑像素","常见像素","观察","证据"],details))
    write(out/"系统与旧网页.md","Windows 原生窗口、独立启动器与旧版 Flask",
          "Windows 文件选择器由系统绘制。按原调用的标题、打开／保存／目录模式与过滤器实开，核对所属 PID 和 Win32 窗口类后取消。"
          "保存标题条避开最近文件等个人信息。独立 Flask 由实际 WSGI 应用提供，使用临时项目，通过 Qt WebEngine 加载并点击原页面的导航。",
          make_table(["来源","入口／模式","观察","证据"],
                     [(f"{f}:{ln}",v["title"],v["method"]+" · "+v["win32_class"],link(run,v["screenshot"])) for (f,ln),v in native.items()]
                     +[(r["kind"],r.get("key","启动失败"),r.get("body_background") or r.get("widget") or r.get("win32_class"),link(external,r["screenshot"])) for r in ex]))
    print(dict(positions=len(full),rendered=len(windows),native=len(native),external=len(ex),
               templates=sum(k.startswith("template-") for k in windows),classes=Counter(r["widget"] for r in windows.values())))


if __name__=="__main__":
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--out",type=Path,required=True)
    ap.add_argument("--run",default="终验100")
    opts=ap.parse_args()
    report(opts.out.resolve(),opts.run)
