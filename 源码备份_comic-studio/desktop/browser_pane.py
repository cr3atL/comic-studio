import os
import io
import json
import base64
import mmap
import math
from pathlib import Path
import re
import shutil
import tempfile
import subprocess
import time
import zlib
import numpy as np
from PIL import Image
from PyQt6.QtCore import Qt, QUrl, QRect, QPoint, QTimer, QThread, pyqtSignal, QSize
from PyQt6.QtGui import QPainter, QColor, QPen, QPixmap, QImage, QFont, QCursor, QDesktopServices
from PyQt6 import sip
from PyQt6.QtWidgets import (
    QApplication,
    QWidget,
    QSizePolicy,
    QVBoxLayout,
    QLayout,
    QHBoxLayout,
    QLineEdit,
    QPushButton,
    QTabWidget,
    QLabel,
    QFileDialog,
    QScrollArea,
    QDialog,
    QFormLayout,
    QComboBox,
    QDoubleSpinBox,
    QSpinBox,
    QCheckBox,
    QDialogButtonBox,
    QMessageBox,
    QInputDialog,
    QMenu,
    QFrame,
    QProgressBar,
)
from PyQt6.QtWebEngineWidgets import QWebEngineView
from PyQt6.QtWebEngineCore import (
    QWebEngineProfile,
    QWebEnginePage,
    QWebEngineScript,
    QWebEngineSettings,
    QWebEngineUrlRequestInterceptor,
    QWebEngineDownloadRequest,
)
from diagnostics import LOGGER

from engines.slicer import (
    SENSITIVITY_PRESETS,
    detect_visible_panels,
    find_panel_at_point,
    slice_long_comic_array,
    stitch_scroll_frames_to_file,
)
from engines.manhwa_translator import (
    get_preset_by_id,
    load_translator_config,
    save_translator_config,
    translate_manhwa_image,
    translate_chapter_images_fast,
)
from engines.chapter_exporter import (
    DEFAULT_EXPORT_DIR,
    extract_ordered_images_from_complete_html,
    export_chapter_package_from_images,
    export_chapter_package_from_scroll_frames,
)
from desktop.slice_review_dialog import SliceReviewDialog
from desktop.translator_dialog import TranslatorSettingsDialog
from desktop.ui_icons import make_icon
from desktop import browser_workspace
from desktop.chrome_pipe import installed_chrome
from desktop.chrome_view import ChromeSession, ChromeView

WEB_VIEWS = (QWebEngineView, ChromeView)
DEFAULT_PAGE = "https://www.kuaikanmanhua.com/"


def _is_bili_manga(url):
    # B 漫翻页时，Chrome 工作区会更新页码但从第 4 页起画布可能一直空白。
    # 首页、目录和阅读页共用分集内的 Qt 会话，保证弹窗和登录状态一致。
    address = QUrl(url or "")
    return (address.scheme() in ("http", "https")
            and address.host().rstrip(".").lower() == "manga.bilibili.com")


_BROWSER_STYLE = """
QWidget#browserPane, QFrame#addressBar, QFrame#toolBar {background:#fff;color:#263442;}
QFrame#addressBar, QFrame#toolBar {border:0;border-bottom:1px solid #d8dfe5;}
QFrame#translatorBar {background:#f6f8fa;border:1px solid #dce2e7;border-radius:5px;}
QFrame[browserActivity="true"] {background:#f6f8fa;border:1px solid #dce2e7;border-radius:5px;}
QFrame[browserActivity="true"] QLabel {color:#344652;font-weight:600;}
QPushButton[activityAction="stop"] {color:#8b3035;border-color:#dcbdc0;}
QPushButton[activityAction="stop"]:hover {background:#fbefef;}
QPushButton[activityAction="save"] {color:#185746;border-color:#8ebcae;}
QPushButton[activityAction="save"]:hover {background:#e0f1eb;}
QPushButton {background:#fff;color:#283744;border:1px solid #ccd5dc;border-radius:5px;
             font-size:12px;padding:0 7px;}
QPushButton:hover {background:#edf3f6;border-color:#9eafbd;}
QPushButton:checked {background:#e0f1eb;color:#185746;border-color:#8ebcae;}
QPushButton:pressed {background:#dce9ed;}
QPushButton:focus, QLineEdit:focus {border:2px solid #287f77;}
QPushButton:disabled {color:#65717a;background:#f1f3f5;border-color:#d9dfe3;}
QPushButton[iconOnly="true"] {padding:0;}
QLineEdit {background:#f7f9fa;color:#24333f;border:1px solid #cbd4da;border-radius:5px;padding:0 8px;}
QLabel {color:#475569;border:0;}
QTabWidget::pane {background:#fff;border:1px solid #d8dfe5;}
QTabBar::tab {color:#50606c;background:#f4f6f8;border:1px solid #d8dfe5;border-bottom:0;
              padding:4px 9px;border-top-left-radius:5px;border-top-right-radius:5px;}
QTabBar::tab:selected {background:#fff;color:#214e50;border-top:2px solid #378b81;}
QTabBar::tab:focus {border-color:#287f77;}
QMenu {background:#fff;color:#24333f;border:1px solid #cbd4da;padding:3px;}
QMenu::item:selected {background:#ddeee9;color:#174d40;}
"""


def _qpixmap_to_rgb_array(pixmap: QPixmap) -> np.ndarray:
    """高安全、兼容任意宽度的 QPixmap -> RGB uint8 numpy 数组（正确处理 32-bit 行对齐填充）。"""
    qimg = pixmap.toImage().convertToFormat(QImage.Format.Format_RGB888)
    w, h = qimg.width(), qimg.height()
    if w <= 0 or h <= 0:
        return np.zeros((1, 1, 3), dtype=np.uint8)
    bpl = qimg.bytesPerLine()
    ptr = qimg.constBits()
    ptr.setsize(h * bpl)
    buf = np.frombuffer(ptr, dtype=np.uint8).reshape((h, bpl))
    # 必须强制 copy=True，防止 qimg 离开作用域释放 C++ 缓冲区导致悬空指针崩溃
    return np.array(buf[:, : w * 3].reshape((h, w, 3)), dtype=np.uint8, copy=True)


_JS_CAPTURE_BOUNDS = r"""
(function(scroller, isDoc) {
  var viewport = document.compatMode === 'BackCompat' ? document.body : document.documentElement;
  var left = 0, top = 0;
  var right = Math.min(window.innerWidth, (viewport && viewport.clientWidth) || window.innerWidth);
  var bottom = Math.min(window.innerHeight, (viewport && viewport.clientHeight) || window.innerHeight);
  if (!isDoc && scroller && scroller.isConnected) {
    var rect = scroller.getBoundingClientRect();
    var innerLeft = rect.left + scroller.clientLeft;
    var innerTop = rect.top + scroller.clientTop;
    left = Math.max(left, innerLeft);
    top = Math.max(top, innerTop);
    right = Math.min(right, innerLeft + scroller.clientWidth);
    bottom = Math.min(bottom, innerTop + scroller.clientHeight);
  }
  return {left: left, top: top, right: right, bottom: bottom};
})
"""

_JS_CAPTURE_SCROLLBARS = r"""
(function(hide) {
  var id = 'comicstudio-scroll-capture-style';
  var style = document.getElementById(id);
  if (!hide) {
    if (style) style.remove();
  } else if (!style && document.documentElement) {
    style = document.createElement('style');
    style.id = id;
    style.textContent = '* { scrollbar-width: none !important; }' +
      '*::-webkit-scrollbar { display: none !important; }';
    document.documentElement.appendChild(style);
  }
})
"""

_JS_INSPECT_PAGE = r"""
(function() {
  var vw = window.innerWidth || document.documentElement.clientWidth || 1;
  var vh = window.innerHeight || document.documentElement.clientHeight || 1;

  // 1. 寻找真正的垂直滚动容器（兼容普通页面与 SPA 内部容器滚动）
  var docEl = document.scrollingElement || document.documentElement || document.body;
  var viewport = document.compatMode === 'BackCompat' ? document.body : document.documentElement;
  var contentWidth = Math.min(vw, (viewport && viewport.clientWidth) || vw);
  var contentHeight = Math.min(vh, (viewport && viewport.clientHeight) || vh);
  var best = docEl;
  var bestRange = Math.max(0, (docEl.scrollHeight || 0) - contentHeight);
  var bestIsDoc = true;

  try {
    var all = document.querySelectorAll('div, main, section, article');
    for (var i = 0; i < all.length && i < 600; i++) {
      var el = all[i];
      var r = el.getBoundingClientRect();
      if (r.width < vw * 0.45 || r.height < vh * 0.45) continue;
      var range = el.scrollHeight - el.clientHeight;
      if (range <= 120) continue;
      var st = window.getComputedStyle(el);
      if (st.overflowY === 'auto' || st.overflowY === 'scroll') {
        if (range > bestRange + 150) {
          best = el;
          bestRange = range;
          bestIsDoc = false;
        }
      }
    }
  } catch (e) {}

  window.__csScroller = best;
  window.__csScrollerIsDoc = bestIsDoc;

  var captureBounds = __CAPTURE_BOUNDS__(best, bestIsDoc);

  // 2. 检测顶部与底部固定悬浮栏（fixed / sticky），确定干净安全采集区 [safeTop, safeBottom]
  var safeTop = 0;
  var safeBottom = vh;
  try {
    var nodes = document.querySelectorAll('header, nav, footer, div, section, aside');
    for (var j = 0; j < nodes.length && j < 800; j++) {
      var n = nodes[j];
      var cs = window.getComputedStyle(n);
      if (cs.display === 'none' || cs.visibility === 'hidden' || parseFloat(cs.opacity) < 0.05) continue;
      if (cs.position !== 'fixed' && cs.position !== 'sticky') continue;
      var nr = n.getBoundingClientRect();
      if (nr.width < vw * 0.35 || nr.height < 14 || nr.height > vh * 0.32) continue;
      if (nr.top <= 16 && nr.bottom > safeTop && nr.bottom < vh * 0.38) {
        safeTop = Math.max(safeTop, Math.ceil(nr.bottom) + 4);
      } else if (nr.bottom >= vh - 16 && nr.top < safeBottom && nr.top > vh * 0.62) {
        safeBottom = Math.min(safeBottom, Math.floor(nr.top) - 4);
      }
    }
  } catch (e) {}
  if (safeBottom - safeTop < Math.max(220, vh * 0.42)) {
    safeTop = 0;
    safeBottom = vh;
  }

  // 3. 检测漫画主栏 X 坐标（仅统计大图 img / canvas，按高度加权聚簇，天然免疫横幅广告与侧栏小广告）
  var buckets = {};
  try {
    var media = document.querySelectorAll('img, canvas');
    for (var k = 0; k < media.length && k < 600; k++) {
      var m = media[k];
      var mr = m.getBoundingClientRect();
      if (mr.width < 320 || mr.height < 200) continue;
      if (mr.right <= 0 || mr.left >= vw) continue;
      var l = Math.max(0, Math.floor(mr.left));
      var rr = Math.min(vw, Math.ceil(mr.right));
      var bw = rr - l;
      if (bw < Math.min(300, vw * 0.5)) continue;
      // 以 24px 量化 [left, right] 分桶，累计高度权重，最重的一组一定是漫画主体条漫
      var key = (Math.round(l / 24) * 24) + ':' + (Math.round(rr / 24) * 24);
      if (!buckets[key]) buckets[key] = {w: 0, lSum: 0, rSum: 0, rawL: 0, rawR: 0};
      var weight = mr.height * bw;
      buckets[key].w += weight;
      buckets[key].lSum += l * weight;
      buckets[key].rSum += rr * weight;
      buckets[key].rawL += mr.left * weight;
      buckets[key].rawR += mr.right * weight;
    }
  } catch (e) {}

  var colLeft = 0, colRight = vw, hasCol = false, rawLeft = 0, rawRight = vw;
  var bestKey = null, bestW = 0;
  for (var bk in buckets) {
    if (buckets[bk].w > bestW) {
      bestW = buckets[bk].w;
      bestKey = bk;
    }
  }
  if (bestKey && bestW > 0) {
    colLeft = Math.floor(buckets[bestKey].lSum / bestW);
    colRight = Math.ceil(buckets[bestKey].rSum / bestW);
    rawLeft = buckets[bestKey].rawL / bestW;
    rawRight = buckets[bestKey].rawR / bestW;
    if (colRight - colLeft >= Math.min(300, vw * 0.5)) hasCol = true;
  }

  var curTop = bestIsDoc ? (window.pageYOffset || best.scrollTop || 0) : (best.scrollTop || 0);
  var sHeight = best.scrollHeight || vh;
  var cHeight = bestIsDoc ? contentHeight : (best.clientHeight || contentHeight);

  return {
    vw: vw,
    vh: vh,
    scrollTop: curTop,
    scrollHeight: sHeight,
    clientHeight: cHeight,
    safeTop: safeTop,
    safeBottom: safeBottom,
    colLeft: colLeft,
    colRight: colRight,
    rawLeft: rawLeft,
    rawRight: rawRight,
    contentViewport: contentWidth,
    captureBounds: captureBounds,
    hasCol: hasCol
  };
})();
""".replace("__CAPTURE_BOUNDS__", _JS_CAPTURE_BOUNDS)

_JS_IMAGE_PENDING = r"""
(function(im) {
  var src = im.currentSrc || im.src || '';
  if (!src || !im.complete || im.naturalWidth <= 2) return true;
  var lazy = im.dataset.src || im.dataset.original || im.dataset.lazySrc;
  if (!lazy || im.naturalWidth >= 180) return false;
  try { return new URL(lazy, im.baseURI).href !== src; }
  catch (e) { return false; }
})
"""

_JS_CHECK_IMAGES = r"""
(function(safeTop, safeBottom, capture) {
  var pending = 0, visible = 0;
  var bottom = capture ? __CAPTURE_BOUNDS__(
    window.__csScroller, window.__csScrollerIsDoc !== false
  ).bottom : null;
  if (bottom !== null) safeBottom = Math.min(safeBottom, bottom);
  try {
    var imgs = document.querySelectorAll('img');
    for (var i = 0; i < imgs.length; i++) {
      var im = imgs[i];
      var r = im.getBoundingClientRect();
      if (r.bottom < safeTop - 40 || r.top > safeBottom + 40) continue;
      if (r.width < 120 && r.height < 120) continue;
      visible++;
      if (__IMAGE_PENDING__(im)) {
        pending++;
      }
    }
  } catch (e) {}
  return {pending: pending, visible: visible, captureBottom: bottom};
})
""".replace("__CAPTURE_BOUNDS__", _JS_CAPTURE_BOUNDS).replace("__IMAGE_PENDING__", _JS_IMAGE_PENDING)

_JS_SCROLL_BY = r"""
(function(stepPx) {
  var el = window.__csScroller || document.scrollingElement || document.documentElement || document.body;
  var isDoc = (window.__csScrollerIsDoc !== false);
  var before = isDoc ? (window.pageYOffset || el.scrollTop || 0) : (el.scrollTop || 0);
  var target = before + stepPx;
  if (isDoc) {
    try { window.scrollTo({top: target, left: window.pageXOffset || 0, behavior: 'instant'}); }
    catch (e) { window.scrollTo(window.pageXOffset || 0, target); }
    if (el) el.scrollTop = target;
  } else {
    el.scrollTop = target;
  }
  var after = isDoc ? (window.pageYOffset || el.scrollTop || 0) : (el.scrollTop || 0);
  var sH = el.scrollHeight || 1;
  var viewport = document.compatMode === 'BackCompat' ? document.body : document.documentElement;
  var cH = isDoc ? ((viewport && viewport.clientHeight) || window.innerHeight || 1) : (el.clientHeight || 1);
  return {
    before: before,
    after: after,
    delta: after - before,
    scrollHeight: sH,
    clientHeight: cH,
    atBottom: (after + cH >= sH - 3)
  };
})
"""

_JS_SCROLL_TOP = r"""
(function() {
  var el = window.__csScroller || document.scrollingElement || document.documentElement || document.body;
  var isDoc = (window.__csScrollerIsDoc !== false);
  if (isDoc) {
    try { window.scrollTo({top: 0, left: 0, behavior: 'instant'}); }
    catch (e) { window.scrollTo(0, 0); }
    if (el) el.scrollTop = 0;
  } else {
    el.scrollTop = 0;
  }
  return true;
})();
"""

_JS_KANFAN_ANCHOR = r"""
(function() {
  var el = window.__csScroller || document.scrollingElement || document.documentElement || document.body;
  var isDoc = (window.__csScrollerIsDoc !== false);
  var anchorX = 0, anchorY = 0;
  if (isDoc) {
    var bodySt = window.getComputedStyle(document.body);
    if (bodySt && bodySt.position && bodySt.position !== 'static') {
      var br = document.body.getBoundingClientRect();
      anchorX = -br.left;
      anchorY = -br.top;
    } else {
      anchorX = window.pageXOffset || document.documentElement.scrollLeft || 0;
      anchorY = window.pageYOffset || document.documentElement.scrollTop || 0;
    }
  } else {
    var er = el.getBoundingClientRect();
    anchorX = (el.scrollLeft || 0) - er.left;
    anchorY = (el.scrollTop || 0) - er.top;
  }
  var curTop = isDoc ? (window.pageYOffset || el.scrollTop || 0) : (el.scrollTop || 0);
  return {
    isDoc: isDoc,
    anchorX: anchorX,
    anchorY: anchorY,
    scrollTop: curTop,
    vh: window.innerHeight || document.documentElement.clientHeight || 600
  };
})();
"""

_JS_KANFAN_POLL_SCROLL = r"""
(function() {
  var el = window.__csScroller || document.scrollingElement || document.documentElement || document.body;
  var isDoc = (window.__csScrollerIsDoc !== false);
  var curTop = isDoc ? (window.pageYOffset || el.scrollTop || 0) : (el.scrollTop || 0);
  var vh = window.innerHeight || document.documentElement.clientHeight || 600;
  var layer = document.getElementById('__mc_kanfan_layer');
  return {
    scrollTop: curTop,
    vh: vh,
    hasLayer: !!layer
  };
})();
"""

_JS_KANFAN_SET_VISIBLE = r"""
(function(vis) {
  var layer = document.getElementById('__mc_kanfan_layer');
  if (layer) {
    layer.style.visibility = vis ? 'visible' : 'hidden';
  }
  return !!layer;
})
"""

_JS_KANFAN_CLEAR = r"""
(function() {
  var layer = document.getElementById('__mc_kanfan_layer');
  if (layer && layer.parentNode) layer.parentNode.removeChild(layer);
  return true;
})();
"""

_JS_KANFAN_RENDER = r"""
(function(items, isDoc, visible) {
  if (!Array.isArray(items) || items.length === 0) {
    var cur = document.getElementById('__mc_kanfan_layer');
    return cur ? cur.children.length : 0;
  }
  var host = isDoc ? document.body : (window.__csScroller || document.body);
  if (!host) return 0;
  if (!isDoc) {
    var hst = window.getComputedStyle(host);
    if (!hst || hst.position === 'static') {
      host.style.position = 'relative';
    }
  }

  var layer = document.getElementById('__mc_kanfan_layer');
  if (!layer) {
    layer = document.createElement('div');
    layer.id = '__mc_kanfan_layer';
    layer.style.cssText =
      'position:absolute;top:0;left:0;width:0;height:0;overflow:visible;pointer-events:none;z-index:2147483640;';
    host.appendChild(layer);
  }
  layer.style.visibility = visible ? 'visible' : 'hidden';

  // 注入一次性样式，美化悬停看原文体验
  if (!document.getElementById('__mc_kanfan_style')) {
    var sty = document.createElement('style');
    sty.id = '__mc_kanfan_style';
    sty.textContent =
      '.__mc_kf_b{position:absolute;box-sizing:border-box;display:flex;align-items:center;justify-content:center;' +
      'text-align:center;line-height:1.28;padding:4px 6px;font-family:"Microsoft YaHei","PingFang SC",sans-serif;' +
      'font-weight:700;word-break:break-word;overflow-wrap:anywhere;pointer-events:auto;cursor:default;' +
      'transition:opacity 0.12s,box-shadow 0.12s;user-select:text;}' +
      '.__mc_kf_b:hover{box-shadow:0 0 0 2px #0ea5e9,0 4px 12px rgba(0,0,0,0.22)!important;z-index:2147483645!important;}';
    (document.head || document.documentElement).appendChild(sty);
  }

  for (var i = 0; i < items.length; i++) {
    var it = items[i];
    var x = Math.round(it.x), y = Math.round(it.y);
    var w = Math.max(46, Math.round(it.w)), h = Math.max(26, Math.round(it.h));
    var x2 = x + w, y2 = y + h;
    var cx = x + w * 0.5, cy = y + h * 0.5;

    // 去重检查：避免滚屏重叠区出现双层重复中文气泡
    var existing = layer.children;
    var dupNode = null;
    for (var j = 0; j < existing.length; j++) {
      var n = existing[j];
      var ex = parseFloat(n.dataset.x || '0'), ey = parseFloat(n.dataset.y || '0');
      var ew = parseFloat(n.dataset.w || '1'), eh = parseFloat(n.dataset.h || '1');
      var ix = Math.max(0, Math.min(x2, ex + ew) - Math.max(x, ex));
      var iy = Math.max(0, Math.min(y2, ey + eh) - Math.max(y, ey));
      var inter = ix * iy;
      var minArea = Math.max(1, Math.min(w * h, ew * eh));
      var dist = Math.hypot(cx - (ex + ew * 0.5), cy - (ey + eh * 0.5));
      if ((inter / minArea) > 0.36 || dist < 34) {
        dupNode = n;
        break;
      }
    }
    if (dupNode) continue;

    var zh = String(it.zh || '').trim();
    if (!zh) continue;
    var src = String(it.src || '').trim();
    var btype = String(it.type || 'speech');

    // 按气泡面积与字数自适应最佳字号，确保贴合原气泡且清晰易读
    var chars = Math.max(1, zh.length);
    var fs = Math.floor(Math.sqrt((w * h * 0.58) / chars));
    fs = Math.max(11, Math.min(18, fs));

    var div = document.createElement('div');
    div.className = '__mc_kf_b';
    div.dataset.x = String(x);
    div.dataset.y = String(y);
    div.dataset.w = String(w);
    div.dataset.h = String(h);
    div.textContent = zh;
    div.title = (src ? ('原文：' + src + '\n译文：' + zh) : zh) + '\n（双击可单独隐藏此条译文）';

    var theme = 'background:rgba(255,255,255,0.95);color:#0f172a;border:1.5px solid rgba(15,23,42,0.18);border-radius:12px;box-shadow:0 2px 7px rgba(0,0,0,0.12);';
    if (btype === 'narration') {
      theme = 'background:rgba(254,249,195,0.96);color:#1e293b;border:1.5px solid #ca8a04;border-radius:4px;box-shadow:0 2px 6px rgba(0,0,0,0.12);';
    } else if (btype === 'sfx') {
      theme = 'background:rgba(15,23,42,0.88);color:#fef08a;border:1px solid #f59e0b;border-radius:6px;box-shadow:0 2px 6px rgba(0,0,0,0.22);';
    } else if (btype === 'thought') {
      theme = 'background:rgba(241,245,249,0.95);color:#334155;border:1.5px dashed #64748b;border-radius:14px;box-shadow:0 2px 6px rgba(0,0,0,0.10);';
    }

    div.style.cssText =
      'left:' + x + 'px;top:' + y + 'px;width:' + w + 'px;min-height:' + h + 'px;font-size:' + fs + 'px;' + theme;
    div.ondblclick = function(ev) {
      ev.stopPropagation();
      this.style.display = 'none';
    };
    layer.appendChild(div);
  }
  return layer.children.length;
})
"""


_JS_CHAPTER_IMAGES = r"""
(function(colLeft, colRight, hasCol, copyPixels) {
  var el = window.__csScroller || document.scrollingElement || document.documentElement || document.body;
  var isDoc = (window.__csScrollerIsDoc !== false);
  var anchorX = 0, anchorY = 0;
  if (isDoc) {
    var bodySt = window.getComputedStyle(document.body);
    if (bodySt && bodySt.position && bodySt.position !== 'static') {
      var br = document.body.getBoundingClientRect();
      anchorX = -br.left; anchorY = -br.top;
    } else {
      anchorX = window.pageXOffset || document.documentElement.scrollLeft || 0;
      anchorY = window.pageYOffset || document.documentElement.scrollTop || 0;
    }
  } else {
    var er = el.getBoundingClientRect();
    anchorX = (el.scrollLeft || 0) - er.left;
    anchorY = (el.scrollTop || 0) - er.top;
  }
  var imgs = document.querySelectorAll('img');
  var out = [];
  var pending = 0;
  for (var i = 0; i < imgs.length; i++) {
    var im = imgs[i];
    var r = im.getBoundingClientRect();
    if (r.width < Math.min(300, innerWidth * 0.55) || r.height < 60) continue;
    if (hasCol ? (r.right < colLeft + 40 || r.left > colRight - 40)
               : (r.right <= innerWidth * 0.25 || r.left >= innerWidth * 0.75)) continue;
    if (__IMAGE_PENDING__(im) || im.naturalWidth < 180 || im.naturalHeight < 40) {
      pending++;
      continue;
    }
    try {
      var url = im.currentSrc || im.src;
      if (copyPixels && url && !url.startsWith('data:')) {
        var c = document.createElement('canvas');
        c.width = im.naturalWidth;
        c.height = im.naturalHeight;
        c.getContext('2d').drawImage(im, 0, 0);
        url = c.toDataURL();
      }
      if (!url || url === 'data:,') {
        pending++;
        continue;
      }
      out.push({
        x: anchorX + r.left,
        y: anchorY + r.top,
        w: r.width,
        h: r.height,
        url: url
      });
    } catch (e) {
      pending++;
    }
  }
  return {isDoc: isDoc, items: out, pending: pending};
})
""".replace("__IMAGE_PENDING__", _JS_IMAGE_PENDING)


def _read_chapter_image(url, connection):
    if url.startswith("data:") and ";base64," in url:
        return base64.b64decode(url.split(",", 1)[1], validate=True)
    if connection is not None:
        pipe, session, frame, _ = connection
        resource = pipe.call("Page.getResourceContent", {"frameId": frame, "url": url}, session)
        if resource.get("base64Encoded"):
            return base64.b64decode(resource["content"], validate=True)
    raise ValueError("无法读取漫画原图")


def _check_chapter_resource_context(connection):
    if connection is not None:
        pipe, session, frame, loader = connection
        current = pipe.call("Page.getFrameTree", session=session)["frameTree"]["frame"]
        if (current["id"], current.get("loaderId")) != (frame, loader):
            raise OSError("漫画页面已更换")


class _KanfanTranslateWorker(QThread):
    finished_ok = pyqtSignal(int, dict)
    failed = pyqtSignal(int, str)

    def __init__(self, req_id, pil_img, cfg, context_lines):
        super().__init__()
        self.req_id = req_id
        self.pil_img = pil_img
        self.cfg = dict(cfg)
        self.context_lines = list(context_lines or [])

    def run(self):
        try:
            res = translate_manhwa_image(self.pil_img, self.cfg, context_lines=self.context_lines)
            self.finished_ok.emit(self.req_id, res)
        except Exception as e:
            LOGGER.exception("Viewport translation failed; request=%s", self.req_id)
            self.failed.emit(self.req_id, str(e))


class _KanfanChapterBatchWorker(QThread):
    """🚀 整话极速离线流式翻译线程：本地 C++ OCR 扫完后，每 20 格一批流式回调铺上页面！"""
    status_update = pyqtSignal(str)
    batch_ready = pyqtSignal(list, int, int)
    originals_unavailable = pyqtSignal()
    finished_ok = pyqtSignal(dict)
    failed = pyqtSignal(str)

    def __init__(self, entries, cfg, connection=None):
        super().__init__()
        self.entries = entries
        self.cfg = dict(cfg)
        self.connection = connection
        self._stop_flag = False

    def request_stop(self):
        self._stop_flag = True

    def run(self):
        LOGGER.info("Chapter translation started; image_count=%d", len(self.entries))
        try:
            if self.entries and "url" in self.entries[0]:
                try:
                    _check_chapter_resource_context(self.connection)
                    originals = []
                    for entry in self.entries:
                        if self._stop_flag:
                            return
                        raw = _read_chapter_image(entry["url"], self.connection)
                        with Image.open(io.BytesIO(raw)) as im:
                            originals.append({**entry, "pil": im.copy()})
                    _check_chapter_resource_context(self.connection)
                    self.entries = originals
                except (KeyError, OSError, ValueError):
                    if not self._stop_flag:
                        self.originals_unavailable.emit()
                    return
            if (self.cfg.get("kind") or "local_fast").lower() == "local_fast":
                res = translate_chapter_images_fast(
                    self.entries, self.cfg, on_batch_ready=self.batch_ready.emit,
                    on_status=self.status_update.emit, should_stop=lambda: self._stop_flag, batch_size=10,
                )
            else:
                res = self._translate_with_vision()
            if not self._stop_flag:
                local = res.pop("entries_bubbles", {})
                res["packed_entries"] = [{**{key: ent[key] for key in ("pil", "x", "y", "w", "h")},
                                          "bubbles": local.get(i, [])}
                                         for i, ent in enumerate(self.entries)]
                self.finished_ok.emit(res)
        except Exception as e:
            LOGGER.exception("Chapter translation failed")
            self.failed.emit(str(e))

    def _translate_with_vision(self):
        started = time.monotonic()
        local = {}
        context = []
        done = 0
        for idx, entry in enumerate(self.entries):
            if self._stop_flag:
                break
            self.status_update.emit(f"正在翻译第 {idx + 1}/{len(self.entries)} 张")
            image = entry["pil"]
            res = translate_manhwa_image(image, self.cfg, context_lines=context[-10:])
            page_boxes = []
            local[idx] = pixel_boxes = []
            for bubble in res.get("bubbles") or []:
                zh = (bubble.get("zh") or "").strip()
                if not zh:
                    continue
                x, y = bubble["left"] / 1000, bubble["top"] / 1000
                w = (bubble["right"] - bubble["left"]) / 1000
                h = (bubble["bottom"] - bubble["top"]) / 1000
                pixel_boxes.append({**bubble, "lx": x * image.width, "ly": y * image.height,
                                    "lw": w * image.width, "lh": h * image.height})
                page_boxes.append({**bubble, "x": entry["x"] + x * entry["w"], "y": entry["y"] + y * entry["h"],
                                   "w": w * entry["w"], "h": h * entry["h"]})
                context.append(zh)
            done += len(page_boxes)
            self.batch_ready.emit(page_boxes, done, done)
        return {"entries_bubbles": local, "total_bubbles": done, "elapsed_sec": round(time.monotonic() - started, 2)}


class _ChapterExportWorker(QThread):
    """后台异步打包整话原图 + AI 3栏高清读图页，不卡顿主界面。"""

    finished_ok = pyqtSignal(dict)
    need_scroll_fallback = pyqtSignal(str)
    failed = pyqtSignal(str)

    def __init__(self, mode, payload, output_root, chapter_title, source_url="", cleanup_dir="",
                 expected_images=0):
        super().__init__()
        self.mode = mode
        self.payload = payload
        self.output_root = output_root
        self.chapter_title = chapter_title
        self.source_url = source_url
        self.cleanup_dir = cleanup_dir
        self.expected_images = expected_images

    def run(self):
        LOGGER.info("Chapter export started; mode=%s expected_images=%d",
                    self.mode, self.expected_images)
        try:
            if self.mode == "complete_html":
                html_path = self.payload
                imgs = extract_ordered_images_from_complete_html(html_path)
                if not imgs or len(imgs) < self.expected_images:
                    LOGGER.warning("HTML chapter capture incomplete; expected=%d extracted=%d",
                                   self.expected_images, len(imgs))
                    self.need_scroll_fallback.emit(
                        f"网页直出仅提取到 {len(imgs)} 张大图（可能是防保存/懒加载未滑到底），自动切换滚屏存整话"
                    )
                    return
                res = export_chapter_package_from_images(
                    imgs,
                    output_root=self.output_root,
                    chapter_title=self.chapter_title,
                    source_url=self.source_url,
                    mode="complete_html",
                )
                self.finished_ok.emit(res)
            elif self.mode == "chrome_images":
                connection, urls = self.payload
                paths = []
                try:
                    _check_chapter_resource_context(connection)
                    for i, url in enumerate(urls):
                        path = Path(self.cleanup_dir) / str(i)
                        path.write_bytes(_read_chapter_image(url, connection))
                        with Image.open(path) as img:
                            img.verify()
                        paths.append(path)
                    _check_chapter_resource_context(connection)
                except (KeyError, OSError, ValueError):
                    self.need_scroll_fallback.emit("Chrome 中的原图未齐，改用滚屏存整话")
                    return
                self.finished_ok.emit(export_chapter_package_from_images(
                    paths, self.output_root, self.chapter_title, self.source_url, mode=self.mode))
            elif self.mode == "translated_ai":
                from engines.chapter_exporter import export_translated_chapter_for_ai

                self.finished_ok.emit(export_translated_chapter_for_ai(
                    self.payload, self.output_root, self.chapter_title, self.source_url))
            elif self.mode == "local_images":
                res = export_chapter_package_from_images(
                    self.payload,
                    output_root=self.output_root,
                    chapter_title=self.chapter_title,
                    source_url=self.source_url,
                    mode="local_images",
                )
                self.finished_ok.emit(res)
            elif self.mode in ("scroll_capture", "scroll_translated"):
                paths, deltas, scale_y, metadata = self.payload
                res = export_chapter_package_from_scroll_frames(
                    paths, deltas, scale_y, output_root=self.output_root,
                    chapter_title=self.chapter_title, source_url=self.source_url,
                    mode=self.mode, capture_metadata=metadata,
                )
                self.finished_ok.emit(res)
            else:
                self.failed.emit(f"未知的整话导出模式：{self.mode}")
        except Exception as e:
            LOGGER.exception("Chapter export failed; mode=%s", self.mode)
            self.failed.emit(str(e))
        finally:
            if self.cleanup_dir and os.path.isdir(self.cleanup_dir):
                shutil.rmtree(self.cleanup_dir, ignore_errors=True)


def _freeze_tabs(tabs):
    frame = tabs.grab()
    view = tabs.currentWidget()
    area = QRect()
    page = None
    if isinstance(view, ChromeView):
        page = view.grab()
        if page.isNull():
            return QPixmap(), None, area
        area = QRect(view.mapTo(tabs, QPoint()), view.size())
        painter = QPainter(frame)
        painter.drawPixmap(area, page)
        painter.end()
    return frame, page, area


class _CaptureOverlay(QWidget):
    captured = pyqtSignal(QPixmap)
    cancelled = pyqtSignal()

    def __init__(self, target_widget):
        super().__init__(target_widget)
        self.target_widget = target_widget
        self._return_focus = None
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.hide()

    def _show_capture(self):
        self._return_focus = QApplication.focusWidget()
        self.show()
        self.raise_()
        self.setFocus(Qt.FocusReason.OtherFocusReason)

    def dismiss(self):
        # Hiding the focused overlay triggers Qt's Tab traversal. WebEngine then
        # focuses an HTML control (often the chapter footer) and scrolls to it.
        previous, self._return_focus = self._return_focus, None
        if self.hasFocus():
            if (previous is not None and previous is not self and not sip.isdeleted(previous)
                    and previous.isVisible() and previous.isEnabled() and previous.window() is self.window()):
                previous.setFocus(Qt.FocusReason.OtherFocusReason)
            if self.hasFocus():
                self.clearFocus()
        self.hide()

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape:
            self.dismiss()
            self.cancelled.emit()


class SnipOverlay(_CaptureOverlay):
    """覆盖在左侧浏览区上的零闪烁高清框选截图蒙版（冻结帧，丝滑 60fps 拖拽）"""

    def __init__(self, target_widget):
        super().__init__(target_widget)
        self.setCursor(Qt.CursorShape.CrossCursor)
        self.frozen_pixmap = QPixmap()
        self.origin = QPoint()
        self.current = QPoint()
        self.dragging = False

    def activate(self):
        # 激活瞬间冻结当前浏览器画面，拖拽时完全零卡顿、零重绘闪烁
        self.frozen_pixmap, self.page_frame, self.page_area = _freeze_tabs(self.target_widget)
        self.setGeometry(self.target_widget.rect())
        self.origin = QPoint()
        self.current = QPoint()
        self.dragging = False
        self._show_capture()

    def paintEvent(self, event):
        p = QPainter(self)
        if not self.frozen_pixmap.isNull():
            p.drawPixmap(self.rect(), self.frozen_pixmap)
        p.fillRect(self.rect(), QColor(15, 23, 42, 85))
        if self.dragging:
            r = QRect(self.origin, self.current).normalized()
            if r.width() > 2 and r.height() > 2 and not self.frozen_pixmap.isNull():
                dpr = self.frozen_pixmap.devicePixelRatio()
                src_r = QRect(
                    int(r.x() * dpr),
                    int(r.y() * dpr),
                    int(r.width() * dpr),
                    int(r.height() * dpr),
                )
                p.drawPixmap(r, self.frozen_pixmap, src_r)
            pen = QPen(QColor("#10b981"), 2)
            p.setPen(pen)
            p.drawRect(r)

            label = f" {r.width()} × {r.height()} "
            tag_rect = QRect(r.left(), max(4, r.top() - 24), 104, 20)
            p.fillRect(tag_rect, QColor(15, 23, 42, 220))
            p.setPen(QColor("#ffffff"))
            p.drawText(tag_rect, Qt.AlignmentFlag.AlignCenter, label)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.dragging = True
            self.origin = event.position().toPoint()
            self.current = self.origin
            self.update()
        elif event.button() == Qt.MouseButton.RightButton:
            self.dismiss()
            self.cancelled.emit()

    def mouseMoveEvent(self, event):
        if self.dragging:
            self.current = event.position().toPoint()
            self.update()

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self.dragging:
            self.dragging = False
            self.current = event.position().toPoint()
            r = QRect(self.origin, self.current).normalized()
            self.dismiss()
            if r.width() >= 12 and r.height() >= 12 and not self.frozen_pixmap.isNull():
                source = self.frozen_pixmap
                if self.page_frame is not None and self.page_area.contains(r):
                    # Convert relative to the actual renderer, so fractional Windows
                    # scaling never rounds the tab frame into the selected pixels.
                    source = self.page_frame
                    r.translate(-self.page_area.topLeft())
                dpr = source.devicePixelRatio()
                src_r = QRect(
                    int(r.x() * dpr),
                    int(r.y() * dpr),
                    int(r.width() * dpr),
                    int(r.height() * dpr),
                )
                pix = source.copy(src_r)
                pix.setDevicePixelRatio(1.0)
                self.captured.emit(pix)
            else:
                self.cancelled.emit()


class SmartSnapOverlay(_CaptureOverlay):
    """
    🎯 F3 智能吸格点截蒙版：
    - 激活瞬间冻结当前浏览器画面并自动识别当前屏幕内所有漫画分镜格（~0.1s）
    - 鼠标移动即 60fps 实时吸附所在分镜格，左键单击一下直接截进右侧分镜表，无需拉框！
    - 按住左键拖拽 >= 8px 时自动切换为自定义框选（想截人物局部特写随时拖）
    - 按住 Shift + 点击可连拍当前屏多格不退出；右键 / ESC 退出
    """

    def __init__(self, target_widget):
        super().__init__(target_widget)
        self.setMouseTracking(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.frozen_pixmap = QPixmap()
        self.dpr = 1.0
        self.boxes_phys = []       # 检测到的所有分镜格（物理像素坐标）
        self.hovered_box = None    # 当前鼠标吸附的格（物理像素坐标）
        self.captured_boxes = []   # 连拍模式下已截取过的格（用于视觉打勾反馈）
        self.press_pos = QPoint()
        self.cur_pos = QPoint()
        self.mouse_down = False
        self.custom_dragging = False

    def activate(self, content_rect_logical=None, col_hint_phys=None):
        """
        content_rect_logical: QRect，当前激活内容区在 target_widget 内的逻辑区域（排除顶部标签栏）。
        col_hint_phys: 可选 (x1, x2) 漫画主栏在 content_rect 内的物理像素参考。
        """
        self.frozen_pixmap, _, _ = _freeze_tabs(self.target_widget)
        self.dpr = float(self.frozen_pixmap.devicePixelRatio() or 1.0)
        self.setGeometry(self.target_widget.rect())
        self.captured_boxes = []
        self.mouse_down = False
        self.custom_dragging = False
        self.hovered_box = None

        arr = _qpixmap_to_rgb_array(self.frozen_pixmap)
        fh, fw = arr.shape[:2]

        if content_rect_logical is not None and not content_rect_logical.isEmpty():
            ox = max(0, int(round(content_rect_logical.x() * self.dpr)))
            oy = max(0, int(round(content_rect_logical.y() * self.dpr)))
            ow = min(fw - ox, int(round(content_rect_logical.width() * self.dpr)))
            oh = min(fh - oy, int(round(content_rect_logical.height() * self.dpr)))
        else:
            ox, oy, ow, oh = 0, 0, fw, fh

        if ow >= 60 and oh >= 60:
            sub = arr[oy : oy + oh, ox : ox + ow]
            raw_boxes = detect_visible_panels(sub, col_hint=col_hint_phys, sensitivity="standard", split_side_by_side=True)
            self.boxes_phys = [(x1 + ox, y1 + oy, x2 + ox, y2 + oy) for (x1, y1, x2, y2) in raw_boxes]
        else:
            self.boxes_phys = []

        # 立刻根据当前鼠标所在位置预选吸附格
        local_mouse = self.mapFromGlobal(self.cursor().pos())
        self.cur_pos = local_mouse
        self._update_hover(local_mouse)

        self._show_capture()
        self.update()

    def _phys_to_logical_rect(self, b):
        x1, y1, x2, y2 = b
        return QRect(
            int(round(x1 / self.dpr)),
            int(round(y1 / self.dpr)),
            max(1, int(round((x2 - x1) / self.dpr))),
            max(1, int(round((y2 - y1) / self.dpr))),
        )

    def _update_hover(self, pos):
        px = int(round(pos.x() * self.dpr))
        py = int(round(pos.y() * self.dpr))
        self.hovered_box = find_panel_at_point(self.boxes_phys, px, py)

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        if not self.frozen_pixmap.isNull():
            p.drawPixmap(self.rect(), self.frozen_pixmap)
        p.fillRect(self.rect(), QColor(15, 23, 42, 105))

        # 1. 淡淡虚线标出当前屏已识别到的所有分镜格轮廓
        dash_pen = QPen(QColor(255, 255, 255, 110), 1, Qt.PenStyle.DashLine)
        p.setPen(dash_pen)
        for b in self.boxes_phys:
            p.drawRect(self._phys_to_logical_rect(b))

        # 2. 连拍时标出已截过的格
        for cb in self.captured_boxes:
            lr = self._phys_to_logical_rect(cb)
            p.fillRect(lr, QColor(16, 185, 129, 38))
            p.setPen(QPen(QColor("#34d399"), 1.5))
            p.drawRect(lr)
            badge = QRect(lr.left() + 6, lr.top() + 6, 56, 20)
            p.fillRect(badge, QColor(5, 150, 105, 225))
            p.setPen(QColor("#ffffff"))
            p.drawText(badge, Qt.AlignmentFlag.AlignCenter, "✓ 已截")

        # 3. 高亮当前吸附格或自定义拖拽框
        if self.custom_dragging:
            r = QRect(self.press_pos, self.cur_pos).normalized()
            if r.width() > 2 and r.height() > 2 and not self.frozen_pixmap.isNull():
                src_r = QRect(
                    int(round(r.x() * self.dpr)),
                    int(round(r.y() * self.dpr)),
                    int(round(r.width() * self.dpr)),
                    int(round(r.height() * self.dpr)),
                )
                p.drawPixmap(r, self.frozen_pixmap, src_r)
            p.setPen(QPen(QColor("#38bdf8"), 2.5))
            p.drawRect(r)
            label = f" ✂ 自定义 {int(r.width() * self.dpr)}×{int(r.height() * self.dpr)} "
            tag_rect = QRect(r.left(), max(34, r.top() - 24), 165, 22)
            p.fillRect(tag_rect, QColor(2, 132, 199, 235))
            p.setPen(QColor("#ffffff"))
            p.drawText(tag_rect, Qt.AlignmentFlag.AlignCenter, label)
        elif self.hovered_box is not None:
            x1, y1, x2, y2 = self.hovered_box
            lr = self._phys_to_logical_rect(self.hovered_box)
            src_r = QRect(x1, y1, x2 - x1, y2 - y1)
            p.drawPixmap(lr, self.frozen_pixmap, src_r)
            p.setPen(QPen(QColor("#10b981"), 3))
            p.drawRect(lr)

            pw, ph = x2 - x1, y2 - y1
            label = f" 🎯 {pw}×{ph} · 点一下即截 "
            tag_w = 178
            tag_y = lr.top() - 25 if lr.top() >= 58 else lr.top() + 6
            tag_rect = QRect(max(6, min(self.width() - tag_w - 6, lr.left())), tag_y, tag_w, 22)
            p.fillRect(tag_rect, QColor(5, 150, 105, 238))
            p.setPen(QColor("#ffffff"))
            p.drawText(tag_rect, Qt.AlignmentFlag.AlignCenter, label)

        # 4. 顶部悬浮引导条
        hud_rect = QRect(8, 6, self.width() - 16, 26)
        p.fillRect(hud_rect, QColor(15, 23, 42, 220))
        p.setPen(QColor("#e2e8f0"))
        f = QFont("Microsoft YaHei", 9)
        f.setBold(True)
        p.setFont(f)
        hud_txt = (
            f"🎯 智能吸格已识别 {len(self.boxes_phys)} 格：左键点一下即截 ｜ 按住拖框可自定义 ｜ "
            f"Shift+点击连拍不退出 ｜ 右键/ESC退出"
        )
        p.drawText(hud_rect, Qt.AlignmentFlag.AlignCenter, hud_txt)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.mouse_down = True
            self.custom_dragging = False
            self.press_pos = event.position().toPoint()
            self.cur_pos = self.press_pos
            self._update_hover(self.cur_pos)
            self.update()
        elif event.button() == Qt.MouseButton.RightButton:
            self.dismiss()
            self.cancelled.emit()

    def mouseMoveEvent(self, event):
        pos = event.position().toPoint()
        self.cur_pos = pos
        if self.mouse_down:
            if not self.custom_dragging and (pos - self.press_pos).manhattanLength() >= 10:
                self.custom_dragging = True
                self.setCursor(Qt.CursorShape.CrossCursor)
        else:
            self._update_hover(pos)
        self.update()

    def mouseReleaseEvent(self, event):
        if event.button() != Qt.MouseButton.LeftButton or not self.mouse_down:
            return
        self.mouse_down = False
        keep_open = bool(event.modifiers() & Qt.KeyboardModifier.ShiftModifier)
        src_r = None
        snapped_box = None

        if self.custom_dragging:
            self.custom_dragging = False
            self.setCursor(Qt.CursorShape.PointingHandCursor)
            r = QRect(self.press_pos, event.position().toPoint()).normalized()
            if r.width() >= 12 and r.height() >= 12:
                src_r = QRect(
                    int(round(r.x() * self.dpr)),
                    int(round(r.y() * self.dpr)),
                    int(round(r.width() * self.dpr)),
                    int(round(r.height() * self.dpr)),
                )
        elif self.hovered_box is not None:
            x1, y1, x2, y2 = self.hovered_box
            src_r = QRect(x1, y1, x2 - x1, y2 - y1)
            snapped_box = self.hovered_box

        if src_r is not None and not self.frozen_pixmap.isNull():
            pix = self.frozen_pixmap.copy(src_r)
            pix.setDevicePixelRatio(1.0)
            if not keep_open:
                self.dismiss()
            else:
                if snapped_box is not None:
                    self.captured_boxes.append(snapped_box)
                self.update()
            self.captured.emit(pix)
        elif not keep_open:
            self.dismiss()
            self.cancelled.emit()


class _AutoScrollConfigDialog(QDialog):
    """自动滚屏切分整话参数弹窗（默认参数即最优，点一下即可开跑）"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("📸 网页自动滚屏切分整话")
        self.resize(430, 260)

        lay = QVBoxLayout(self)
        tip = QLabel(
            "请先在左侧浏览器正常打开已解锁的漫画章节。\n"
            "开跑后可随时点击顶部「⏹ 停止并立即切图」（例如看到底部评论区或推荐页出现时立即停）。"
        )
        tip.setWordWrap(True)
        tip.setStyleSheet(
            "background:#f0f9ff;color:#0369a1;border:1px solid #bae6fd;border-radius:5px;padding:8px;font-size:11.5px;"
        )
        lay.addWidget(tip)

        form = QFormLayout()
        form.setSpacing(8)

        self.cmb_start = QComboBox()
        self.cmb_start.addItem("从本章开头滚到底（推荐）", "top")
        self.cmb_start.addItem("从当前阅读位置往下滚", "current")
        form.addRow("起始位置：", self.cmb_start)

        self.cmb_sens = QComboBox()
        for key in ("standard", "loose", "fine"):
            self.cmb_sens.addItem(SENSITIVITY_PRESETS[key]["label"], key)
        form.addRow("默认切分精细度：", self.cmb_sens)

        self.spn_delay = QDoubleSpinBox()
        self.spn_delay.setRange(0.25, 3.0)
        self.spn_delay.setSingleStep(0.1)
        self.spn_delay.setValue(0.55)
        self.spn_delay.setSuffix(" 秒/屏")
        self.spn_delay.setToolTip("网站图床较慢时可调大到 0.9~1.2 秒；程序同时会自动等待当前屏图片加载完")
        form.addRow("每屏加载等待：", self.spn_delay)

        self.spn_max = QSpinBox()
        self.spn_max.setRange(0, 1000)
        self.spn_max.setSpecialValueText("不限，滚到本话底部")
        self.spn_max.setSuffix(" 屏")
        form.addRow("最多抓取上限：", self.spn_max)

        self.chk_avoid_fixed = QCheckBox("自动避开顶部/底部固定导航栏与悬浮广告条")
        self.chk_avoid_fixed.setChecked(True)
        form.addRow("", self.chk_avoid_fixed)

        self.chk_auto_import = QCheckBox("切完自动把推荐分镜导入右侧工作台")
        self.chk_auto_import.setChecked(True)
        self.chk_auto_import.setToolTip("取消勾选可先预览、筛选，再导入右侧工作台")
        form.addRow("", self.chk_auto_import)

        lay.addLayout(form)

        btns = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        btns.button(QDialogButtonBox.StandardButton.Ok).setText("🚀 开始自动滚屏")
        btns.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        btns.accepted.connect(self.accept)
        btns.rejected.connect(self.reject)
        lay.addWidget(btns)

    def get_options(self):
        return {
            "from_top": self.cmb_start.currentData() == "top",
            "sensitivity": self.cmb_sens.currentData() or "standard",
            "delay_ms": int(round(self.spn_delay.value() * 1000)),
            "max_screens": int(self.spn_max.value()),
            "avoid_fixed": self.chk_avoid_fixed.isChecked(),
            "auto_import": self.chk_auto_import.isChecked(),
        }


_SAFE_AD_HOSTS = (
    "doubleclick.net", "googlesyndication.com", "google-analytics.com",
    "googletagmanager.com", "adservice.google", "adnxs.com", "pubmatic.com",
    "rubiconproject.com", "openx.net", "criteo.com", "taboola.com",
    "outbrain.com", "mgid.com", "propellerads", "popads.net", "popcash.net",
    "exoclick.com", "juicyads.com", "trafficjunky", "adsterra", "monetag",
    "hilltopads", "clickadu", "mc.yandex", "hotjar.com", "clarity.ms",
    "histats.com", "statcounter.com", "adskeeper", "revcontent.com",
    "pubfuture", "mediavine", "adthrive", "venatusmedia", "nitropay",
    "freestar", "snigel", "setupad", "aniview", "primis.tech",
    "connatix", "vidazoo", "casalemedia", "bidswitch", "sharethrough",
)


class _ComicAdBlocker(QWebEngineUrlRequestInterceptor):
    """轻量级安全广告/追踪脚本拦截器：减少第三方漫画站弹窗与卡顿，绝不干扰正常正文和站点校验。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.enabled = True

    def interceptRequest(self, info):
        if not self.enabled:
            return
        host = (info.requestUrl().host() or "").lower()
        if not host:
            return
        for ad in _SAFE_AD_HOSTS:
            if ad in host:
                info.block(True)
                return


class _ComicWebPage(QWebEnginePage):
    def __init__(self, profile, browser_pane, parent=None):
        super().__init__(profile, parent)
        self.browser_pane = browser_pane
        watch = QWebEngineScript()
        watch.setName("ComicStudio reading input")
        watch.setWorldId(QWebEngineScript.ScriptWorldId.MainWorld)
        watch.setInjectionPoint(QWebEngineScript.InjectionPoint.DocumentCreation)
        watch.setSourceCode(browser_workspace.WATCH_READING_INPUT)
        self.scripts().insert(watch)

    def createWindow(self, win_type):
        # 网页里点击新标签打开链接时，直接在左侧多标签栏新建标签页
        # Qt 必须拿到同一 profile 的 QWebEnginePage，即使其他标签在使用 Chrome。
        new_view = self.browser_pane.add_web_tab(switch=True, use_qt=True)
        return new_view.page()


class _LocalComicTab(QScrollArea):
    """本地漫画图片滚动阅读标签页"""

    def __init__(self, image_paths):
        super().__init__()
        self.image_paths = list(image_paths)
        self.setWidgetResizable(True)
        self.setStyleSheet("QScrollArea {background:#f4f6f8;border:none;}")
        self.container = QWidget()
        self.vbox = QVBoxLayout(self.container)
        self.vbox.setContentsMargins(0, 0, 0, 0)
        self.vbox.setSpacing(2)
        self.vbox.setAlignment(Qt.AlignmentFlag.AlignTop)
        self.vbox.setSizeConstraint(QLayout.SizeConstraint.SetMinimumSize)
        self.labels = []
        self.pixmaps = []
        self.zoom = 1.0

        for path in image_paths:
            pm = QPixmap(path)
            lbl = QLabel()
            lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            if pm.isNull():
                lbl.setText(f"图片暂不可用 · {os.path.basename(path)}")
                lbl.setToolTip(path)
            else:
                lbl.setPixmap(pm)
            lbl.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
            self.vbox.addWidget(lbl, 0, Qt.AlignmentFlag.AlignHCenter)
            self.labels.append(lbl)
            self.pixmaps.append(pm)

        self.setWidget(self.container)

    def set_zoom(self, factor):
        self.zoom = max(0.3, min(2.5, factor))
        for lbl, pm in zip(self.labels, self.pixmaps):
            if pm.isNull():
                continue
            w = max(80, int(pm.width() * self.zoom))
            scaled = pm.scaledToWidth(w, Qt.TransformationMode.SmoothTransformation)
            lbl.setPixmap(scaled)
            lbl.setFixedSize(scaled.deviceIndependentSize().toSize())

    def snapshot_position(self, project):
        y = self.verticalScrollBar().value()
        index = next((i for i, label in enumerate(self.labels)
                      if label.y() + label.height() > y), max(0, len(self.labels) - 1))
        if hasattr(self, "_pending_position"):
            index, offset = self._pending_position
        else:
            offset = y - self.labels[index].y() if self.labels else 0
        return {"kind": "local", "images": [browser_workspace.encode_path(p, project) for p in self.image_paths],
                "index": index, "offset": offset, "x": self.horizontalScrollBar().value(), "zoom": self.zoom}

    def restore_position(self, record):
        if not self.labels:
            return
        self.set_zoom(browser_workspace.zoom_value(record.get("zoom")))
        index = min(len(self.labels)-1, max(0, browser_workspace.coordinate(record.get("index"))))
        self._pending_position = (index, browser_workspace.coordinate(record.get("offset")))
        self._restore_x = browser_workspace.coordinate(record.get("x"))
        QTimer.singleShot(0, self._place_image_if_alive)

    def _place_image(self):
        if not hasattr(self, "_pending_position") or not self.isVisible():
            return
        index, offset = self._pending_position
        self.container.layout().activate()
        self.horizontalScrollBar().setValue(self._restore_x)
        self.verticalScrollBar().setValue(self.labels[index].y() + offset)
        if not self.pixmaps[index].isNull():
            del self._pending_position

    def showEvent(self, event):
        super().showEvent(event)
        QTimer.singleShot(0, self._place_image_if_alive)

    def _place_image_if_alive(self):
        if not sip.isdeleted(self):
            self._place_image()

    def wheelEvent(self, event):
        if hasattr(self, "_pending_position"):
            del self._pending_position
        super().wheelEvent(event)


class BrowserPane(QWidget):
    """左半屏：内置多标签漫画浏览器 + 本地漫画阅读 + 框选截图(F2) + 智能吸格(F3) + 自动滚屏整话切格"""

    screenshot_captured = pyqtSignal(QPixmap)
    status_message = pyqtSignal(str)

    def __init__(self, profile_dir, parent=None, *, import_batch, data_dir=None, project_id=None):
        super().__init__(parent)
        self.setObjectName("browserPane")
        self.setStyleSheet(_BROWSER_STYLE)
        self._import_batch = import_batch
        self._workspace_closed = False
        self._active_downloads = set()
        self._data_dir = os.path.abspath(data_dir or os.path.dirname(os.path.abspath(profile_dir)))
        self.project_dir = browser_workspace.project_directory(self._data_dir, project_id) if project_id else None
        prefs = Path(self._data_dir) / "browser_profile" if self.project_dir else Path(profile_dir)
        prefs.mkdir(parents=True, exist_ok=True)
        self.profile_dir = str(prefs)
        self.bookmarks_file = str(prefs / "custom_bookmarks.json")
        self.custom_bookmarks = self._load_custom_bookmarks()
        self.chrome = None
        self.profile = None
        runtime = Path(self._data_dir) / "browser_profiles" / project_id if self.project_dir else prefs
        self._qt_dir = runtime / "qt" if self.project_dir else runtime
        self._qt_profile_name = "ComicStudio_" + (project_id or "Legacy")
        notice = ""
        if os.name == "nt" and self.project_dir and os.environ.get("COMICSTUDIO_BROWSER", "chrome").lower() != "qt":
            try:
                self.chrome = ChromeSession(runtime / "chrome", self)
                self.chrome.popup.connect(lambda target: self.add_web_tab(target=target))
                self.chrome.status.connect(self.status_message)
            except (OSError, RuntimeError) as exc:
                notice = f"Chrome 暂不可用，已使用兼容浏览器。{exc}"
        if not self.chrome:
            self._ensure_qt_profile()
        if self.project_dir and not notice:
            marker = runtime / ("chrome" if self.chrome else "qt") / ".workspace-created"
            if not marker.exists():
                marker.parent.mkdir(parents=True, exist_ok=True)
                marker.touch()
                notice = "此分集使用独立浏览会话，需要登录的网站请在本分集登录。"
        if notice:
            QTimer.singleShot(0, lambda: self.status_message.emit(notice) if not self._workspace_closed else None)

        # 自动滚屏状态（支持 "slice" 切格入表 / "export" 滚屏存整话 / "export_translated" 带译文存整话）
        self._scroll_active = False
        self._scroll_mode = "slice"
        self._scroll_view = None
        self._scroll_opts = {}
        self._scroll_meta = {}
        self._scroll_frames = []
        self._scroll_deltas = []
        self._scroll_scale_y = 1.0
        self._scroll_img_wait_ms = 0

        # 💾 存整话（方案 A：有序原图 + AI读图页）状态
        self._export_cfg_file = str(prefs / "chapter_export_cfg.json")
        self._export_dir = self._load_export_dir()
        self._ch_export_busy = False
        self._chapter_preload = None
        self._translated_chapter = None
        self._ch_export_worker = None
        self._ch_export_origin = None
        self._ch_save_ctx = None
        self._ch_save_timeout = QTimer(self)
        self._ch_save_timeout.setSingleShot(True)
        self._ch_save_timeout.timeout.connect(self._on_chapter_html_save_timeout)

        # 🌐 漫创看翻（生肉韩漫实时覆盖翻译）状态
        self._kanfan_cfg = load_translator_config(self._data_dir)
        self._kanfan_enabled = False
        self._kanfan_visible = True
        self._kanfan_busy = False
        self._kanfan_req_seq = 0
        self._kanfan_req_ctx = {}
        self._kanfan_worker = None
        self._kanfan_bands_by_url = {}      # {url: [(doc_y1, doc_y2), ...]}
        self._kanfan_context_lines = []     # 同章滚动上下文记忆，保证人称与剧情连贯
        self._kanfan_last_url = ""
        self._kanfan_last_poll_y = None
        self._kanfan_stable_ticks = 0

        self._kanfan_watch_timer = QTimer(self)
        self._kanfan_watch_timer.setInterval(280)
        self._kanfan_watch_timer.timeout.connect(self._poll_kanfan_scroll)

        # 🚀 一键译整话状态（支持极速批量流水线与传统逐屏模式）
        self._kf_chap_active = False
        self._kf_chap_job = None
        self._kf_chap_start_y = 0.0
        self._kf_chap_meta = {}
        self._kf_chap_screens = 0
        self._kf_chap_bubbles = 0
        self._kf_chap_img_wait_ms = 0
        self._kf_chap_max_screens = 75
        self._kf_chap_fast_entries = []
        self._kf_chap_is_doc = True
        self._kf_chap_batch_worker = None
        self._kf_chap_fast_collecting = False

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # 地址栏与右侧工作台顶栏等高。
        top_bar_frame = QFrame()
        top_bar_frame.setObjectName("addressBar")
        top_bar_frame.setFixedHeight(46)
        bar = QHBoxLayout(top_bar_frame)
        bar.setContentsMargins(8, 0, 8, 0)
        bar.setSpacing(5)

        self.btn_back = QPushButton()
        self.btn_fwd = QPushButton()
        self.btn_reload = QPushButton()
        for b, ico_nm, tip in (
            (self.btn_back, "arrow_left", "后退"),
            (self.btn_fwd, "arrow_right", "前进"),
            (self.btn_reload, "refresh", "刷新页面"),
        ):
            b.setIcon(make_icon(ico_nm, "#475569", 14, 1.9))
            b.setIconSize(QSize(14, 14))
            b.setFixedSize(28, 28)
            b.setProperty("iconOnly", True)
            b.setAccessibleName(tip)
            b.setToolTip(tip)
            b.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))

        self.url_edit = QLineEdit()
        self.url_edit.setAccessibleName("漫画网址")
        self.url_edit.setPlaceholderText("输入任意漫画/韩漫网址按回车打开...")
        self.url_edit.setFixedHeight(28)

        self.btn_go = QPushButton("打开")
        self.btn_go.setFixedHeight(28)
        self.btn_go.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))

        self.btn_snip = QPushButton(" 框选")
        self.btn_snip.setIcon(make_icon("scissors", "#0369a1", 13, 1.9))
        self.btn_snip.setIconSize(QSize(13, 13))
        self.btn_snip.setFixedHeight(28)
        self.btn_snip.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        self.btn_snip.setToolTip("自由拖框截图（快捷键 F1 / F2 / Alt+S）")

        self.btn_snap = QPushButton(" 吸格")
        self.btn_snap.setIcon(make_icon("target", "#047857", 13, 1.9))
        self.btn_snap.setIconSize(QSize(13, 13))
        self.btn_snap.setFixedHeight(28)
        self.btn_snap.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        self.btn_snap.setToolTip("边看边截极速版：鼠标指哪格自动吸边，左键即截（Shift+点击连拍，快捷键 F3）")

        self.btn_autoscroll = QPushButton(" 切整话")
        self.btn_autoscroll.setIcon(make_icon("camera", "#6d28d9", 13, 1.9))
        self.btn_autoscroll.setIconSize(QSize(13, 13))
        self.btn_autoscroll.setFixedHeight(28)
        self.btn_autoscroll.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        self.btn_autoscroll.setToolTip("自动滚屏拼接并切格，可直接导入右表或先筛选")

        self.btn_save_chapter = QPushButton(" 存整话")
        self.btn_save_chapter.setIcon(make_icon("save", "#92400e", 13, 1.9))
        self.btn_save_chapter.setIconSize(QSize(13, 13))
        self.btn_save_chapter.setFixedHeight(28)
        self.btn_save_chapter.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        self.btn_save_chapter.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.btn_save_chapter.customContextMenuRequested.connect(self._open_save_chapter_menu)
        self._refresh_save_chapter_tooltip()

        self.btn_zoom_out = QPushButton()
        self.lbl_zoom = QLabel("100%")
        self.btn_zoom_in = QPushButton()
        for zb, zico in ((self.btn_zoom_out, "minus"), (self.btn_zoom_in, "plus")):
            name = "缩小" if zico == "minus" else "放大"
            zb.setProperty("iconOnly", True)
            zb.setAccessibleName(name)
            zb.setToolTip(name)
            zb.setIcon(make_icon(zico, "#475569", 12, 2.0))
            zb.setIconSize(QSize(12, 12))
            zb.setFixedSize(24, 26)
            zb.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))

        bar.addWidget(self.btn_back)
        bar.addWidget(self.btn_fwd)
        bar.addWidget(self.btn_reload)
        bar.addWidget(self.url_edit, 1)
        bar.addWidget(self.btn_go)
        bar.addWidget(self.btn_snip)
        bar.addWidget(self.btn_snap)
        bar.addWidget(self.btn_autoscroll)
        bar.addWidget(self.btn_save_chapter)
        bar.addWidget(self.btn_zoom_out)
        bar.addWidget(self.lbl_zoom)
        bar.addWidget(self.btn_zoom_in)
        root.addWidget(top_bar_frame)

        # 快捷漫画站书签栏 + 翻译条容器
        sub_bars = QFrame()
        sub_bars.setObjectName("toolBar")
        sb_lay = QVBoxLayout(sub_bars)
        sb_lay.setContentsMargins(8, 6, 8, 6)
        sb_lay.setSpacing(5)

        self.bm_bar_wrap = QWidget()
        self.bm_bar = QHBoxLayout(self.bm_bar_wrap)
        self.bm_bar.setContentsMargins(0, 0, 0, 0)
        self.bm_bar.setSpacing(4)
        sb_lay.addWidget(self.bm_bar_wrap)
        self._rebuild_bookmark_bar()

        # 漫创看翻 · 生肉实时自动翻译控制条（精致冰蓝矢量胶囊）
        self.kanfan_bar = QFrame()
        self.kanfan_bar.setObjectName("translatorBar")
        kf_lay = QHBoxLayout(self.kanfan_bar)
        kf_lay.setContentsMargins(6, 3, 6, 3)
        kf_lay.setSpacing(5)

        self.btn_kanfan_toggle = QPushButton(" 看翻翻译:关")
        self.btn_kanfan_toggle.setIcon(make_icon("globe", "#0284c7", 13, 1.85))
        self.btn_kanfan_toggle.setIconSize(QSize(13, 13))
        self.btn_kanfan_toggle.setCheckable(True)
        self.btn_kanfan_toggle.setFixedHeight(25)
        self.btn_kanfan_toggle.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        self.btn_kanfan_toggle.setToolTip("开启后自动翻译当前生肉漫画，并随你滚屏自动翻译后续画面")
        self.btn_kanfan_toggle.toggled.connect(self._on_kanfan_toggled)

        self.btn_kanfan_once = QPushButton(" 译本屏")
        self.btn_kanfan_once.setIcon(make_icon("zap", "#0284c7", 13, 1.85))
        self.btn_kanfan_once.setIconSize(QSize(13, 13))
        self.btn_kanfan_once.setFixedHeight(25)
        self.btn_kanfan_once.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        self.btn_kanfan_once.setToolTip("立即高精度翻译当前屏幕内的韩文/外文气泡（快捷键 F4）")
        self.btn_kanfan_once.clicked.connect(lambda: self.translate_current_screen(force=True))

        self.btn_kanfan_chapter = QPushButton(" 译整话")
        self.btn_kanfan_chapter.setIcon(make_icon("rocket", "#4338ca", 13, 1.9))
        self.btn_kanfan_chapter.setIconSize(QSize(13, 13))
        self.btn_kanfan_chapter.setFixedHeight(25)
        self.btn_kanfan_chapter.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        self.btn_kanfan_chapter.setToolTip("一键并发翻译整话所有外文气泡，译完自动回顶看熟肉")
        self.btn_kanfan_chapter.clicked.connect(lambda: self.start_kanfan_chapter(None))

        self.btn_kanfan_export_ai = QPushButton(" 译整话存给 AI")
        self.btn_kanfan_export_ai.setIcon(make_icon("upload", "#4338ca", 13, 1.9))
        self.btn_kanfan_export_ai.setIconSize(QSize(13, 13))
        self.btn_kanfan_export_ai.setFixedHeight(25)
        self.btn_kanfan_export_ai.setToolTip("导出原图、译文图、AI 读图页和中文台词")
        self.btn_kanfan_export_ai.clicked.connect(self.start_translate_and_export_ai)

        self.btn_kanfan_vis = QPushButton(" 译文:显")
        self.btn_kanfan_vis.setIcon(make_icon("eye", "#475569", 13, 1.8))
        self.btn_kanfan_vis.setIconSize(QSize(13, 13))
        self.btn_kanfan_vis.setCheckable(True)
        self.btn_kanfan_vis.setChecked(True)
        self.btn_kanfan_vis.setFixedHeight(25)
        self.btn_kanfan_vis.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        self.btn_kanfan_vis.setToolTip("一键显示/隐藏网页上的中文气泡覆盖层，随时对比生肉原图")
        self.btn_kanfan_vis.toggled.connect(self._on_kanfan_vis_toggled)

        self.btn_kanfan_clear = QPushButton(" 清译文")
        self.btn_kanfan_clear.setIcon(make_icon("broom", "#64748b", 13, 1.8))
        self.btn_kanfan_clear.setIconSize(QSize(13, 13))
        self.btn_kanfan_clear.setFixedHeight(25)
        self.btn_kanfan_clear.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        self.btn_kanfan_clear.setToolTip("清空当前网页译文覆盖层并重置上下文缓存")
        self.btn_kanfan_clear.clicked.connect(self.clear_kanfan_overlays)

        self.btn_kanfan_cfg = QPushButton(" 设置")
        self.btn_kanfan_cfg.setIcon(make_icon("settings", "#475569", 13, 1.8))
        self.btn_kanfan_cfg.setIconSize(QSize(13, 13))
        self.btn_kanfan_cfg.setFixedHeight(25)
        self.btn_kanfan_cfg.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        self.btn_kanfan_cfg.setToolTip("切换本地离线 OCR+Ollama / 云端大模型、配置固定人名词表与精度实测")
        self.btn_kanfan_cfg.clicked.connect(self.open_translator_settings)

        self.lbl_kanfan_status = QLabel("")
        self.lbl_kanfan_status.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)

        kf_lay.addWidget(self.btn_kanfan_toggle)
        kf_lay.addWidget(self.btn_kanfan_once)
        kf_lay.addWidget(self.btn_kanfan_chapter)
        kf_lay.addWidget(self.btn_kanfan_export_ai)
        kf_lay.addWidget(self.btn_kanfan_vis)
        kf_lay.addWidget(self.btn_kanfan_clear)
        kf_lay.addWidget(self.btn_kanfan_cfg)
        kf_lay.addWidget(self.lbl_kanfan_status, 1)
        sb_lay.addWidget(self.kanfan_bar)
        root.addWidget(sub_bars)
        self._refresh_kanfan_ui()

        # 🚀 一键译整话实时进度条（默认隐藏）
        self.kf_chap_banner = QFrame()
        self.kf_chap_banner.setProperty("browserActivity", True)
        kcb_lay = QHBoxLayout(self.kf_chap_banner)
        kcb_lay.setContentsMargins(8, 4, 8, 4)
        kcb_lay.setSpacing(8)
        self.lbl_kf_chap_progress = QLabel("🚀 正在准备一键翻译整话...")
        self.btn_stop_kf_chap = QPushButton("⏹ 停止并回到开头")
        self.btn_stop_kf_chap.setFixedHeight(24)
        self.btn_stop_kf_chap.setProperty("activityAction", "stop")
        self.btn_stop_kf_chap.clicked.connect(self._stop_translation_at_current_screen)
        kcb_lay.addWidget(self.lbl_kf_chap_progress, 1)
        kcb_lay.addWidget(self.btn_stop_kf_chap)
        self.kf_chap_banner.hide()
        root.addWidget(self.kf_chap_banner)

        # 自动滚屏实时状态条（默认隐藏）
        self.scroll_banner = QFrame()
        self.scroll_banner.setProperty("browserActivity", True)
        sb_lay = QHBoxLayout(self.scroll_banner)
        sb_lay.setContentsMargins(8, 4, 8, 4)
        sb_lay.setSpacing(8)
        self.lbl_scroll_progress = QLabel("📸 自动滚屏准备中...")
        self.btn_stop_and_slice = QPushButton("⏹ 停止并立即切图")
        self.btn_stop_and_slice.setFixedHeight(24)
        self.btn_stop_and_slice.setProperty("activityAction", "save")
        self.btn_cancel_scroll = QPushButton("✖ 取消")
        self.btn_cancel_scroll.setFixedHeight(24)
        self.btn_cancel_scroll.setProperty("activityAction", "stop")
        self.btn_stop_and_slice.clicked.connect(lambda: self._finish_auto_scroll(cancelled=False))
        self.btn_cancel_scroll.clicked.connect(lambda: self._finish_auto_scroll(cancelled=True))
        sb_lay.addWidget(self.lbl_scroll_progress, 1)
        sb_lay.addWidget(self.btn_stop_and_slice)
        sb_lay.addWidget(self.btn_cancel_scroll)
        self.scroll_banner.hide()
        root.addWidget(self.scroll_banner)

        # 3px 细蓝网页实时加载进度条（加载完成自动隐藏，避免用户以为卡死）
        self.load_bar = QProgressBar()
        self.load_bar.setFixedHeight(3)
        self.load_bar.setRange(0, 100)
        self.load_bar.setTextVisible(False)
        self.load_bar.setStyleSheet(
            "QProgressBar{background:transparent;border:none;}"
            "QProgressBar::chunk{background:#0ea5e9;border-radius:1px;}"
        )
        self.load_bar.hide()
        root.addWidget(self.load_bar)

        # 多标签页容器
        self.tabs = QTabWidget()
        self.tabs.setTabsClosable(True)
        self.tabs.setMovable(True)
        self.tabs.tabCloseRequested.connect(self._close_tab)
        self.tabs.currentChanged.connect(self._on_tab_changed)
        root.addWidget(self.tabs, 1)

        # 截图蒙版（F2 自由框选 & F3 智能吸格点截）
        self.snip_overlay = SnipOverlay(self.tabs)
        self.snip_overlay.captured.connect(self.screenshot_captured.emit)

        self.snap_overlay = SmartSnapOverlay(self.tabs)
        self.snap_overlay.captured.connect(self.screenshot_captured.emit)

        # 绑定导航事件
        self.btn_back.clicked.connect(self._go_back)
        self.btn_fwd.clicked.connect(self._go_fwd)
        self.btn_reload.clicked.connect(self._reload)
        self.btn_go.clicked.connect(self._navigate_from_bar)
        self.url_edit.returnPressed.connect(self._navigate_from_bar)
        self.btn_snip.clicked.connect(self.start_snip)
        self.btn_snap.clicked.connect(self.start_smart_snap)
        self.btn_autoscroll.clicked.connect(self.start_auto_scroll_capture)
        self.btn_save_chapter.clicked.connect(self.start_save_chapter)
        self.btn_zoom_in.clicked.connect(lambda: self._adjust_zoom(0.1))
        self.btn_zoom_out.clicked.connect(lambda: self._adjust_zoom(-0.1))

        # 默认打开快看漫画主页
        if not self.project_dir:
            self.add_web_tab(DEFAULT_PAGE)

    # ---------- Custom Bookmarks ----------
    def _load_custom_bookmarks(self):
        if os.path.isfile(self.bookmarks_file):
            try:
                with open(self.bookmarks_file, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, list):
                    return [b for b in data if isinstance(b, dict) and b.get("url")]
            except Exception:
                pass
        return []

    def _save_custom_bookmarks(self):
        try:
            with open(self.bookmarks_file, "w", encoding="utf-8") as f:
                json.dump(self.custom_bookmarks, f, ensure_ascii=False, indent=2)
        except Exception:
            pass

    def _rebuild_bookmark_bar(self):
        while self.bm_bar.count():
            it = self.bm_bar.takeAt(0)
            w = it.widget()
            if w is not None:
                w.deleteLater()

        defaults = [
            ("快看", "https://www.kuaikanmanhua.com/"),
            ("B漫", "https://manga.bilibili.com/"),
            ("腾讯", "https://ac.qq.com/"),
            ("百度", "https://www.baidu.com/"),
        ]
        for title, url in defaults:
            btn = QPushButton(title)
            btn.setFixedHeight(22)
            btn.clicked.connect(lambda _, u=url: self.open_url_in_current_or_new(u))
            self.bm_bar.addWidget(btn)

        for idx, bm in enumerate(self.custom_bookmarks):
            btn = QPushButton(f"★ {bm['title'][:8]}")
            btn.setFixedHeight(22)
            btn.setToolTip(f"{bm['url']}\n（右键可删除此书签）")
            btn.clicked.connect(lambda _, u=bm["url"]: self.open_url_in_current_or_new(u))
            btn.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
            btn.customContextMenuRequested.connect(lambda pos, i=idx, b=btn: self._bookmark_ctx_menu(i, b, pos))
            self.bm_bar.addWidget(btn)

        btn_pin = QPushButton("收藏此站")
        btn_pin.setFixedHeight(22)
        btn_pin.setToolTip("把当前打开的韩漫/条漫网址固定到书签栏，下次一点就进")
        btn_pin.clicked.connect(self._add_current_bookmark)
        self.bm_bar.addWidget(btn_pin)

        btn_local = QPushButton("本地漫画")
        btn_local.setFixedHeight(22)
        btn_local.clicked.connect(self.open_local_comic_tab)
        self.bm_bar.addWidget(btn_local)

        btn_new_tab = QPushButton("+ 新标签")
        btn_new_tab.setFixedHeight(22)
        btn_new_tab.clicked.connect(lambda: self.add_web_tab("https://www.baidu.com/", switch=True))
        self.bm_bar.addWidget(btn_new_tab)
        if os.name == "nt" and not installed_chrome():
            install = QPushButton("安装 Chrome")
            install.setFixedHeight(22)
            install.setToolTip("打开 Google Chrome 官方下载页")
            install.clicked.connect(lambda: QDesktopServices.openUrl(QUrl("https://www.google.com/chrome/")))
            self.bm_bar.addWidget(install)
        self.bm_bar.addStretch()

    def _add_current_bookmark(self):
        w = self.tabs.currentWidget()
        if not isinstance(w, WEB_VIEWS):
            QMessageBox.information(self, "提示", "当前不是网页标签，无法收藏网址")
            return
        url = w.url().toString().strip()
        if not url.startswith(("http://", "https://")):
            return
        default_name = (w.title() or url.split("/")[2])[:10]
        name, ok = QInputDialog.getText(self, "收藏常用漫画站", "给这个网站起个简称：", text=default_name)
        if not ok or not name.strip():
            return
        self.custom_bookmarks.append({"title": name.strip(), "url": url})
        self._save_custom_bookmarks()
        self._rebuild_bookmark_bar()
        self.status_message.emit(f"⭐ 已收藏网站「{name.strip()}」到书签栏")

    def _bookmark_ctx_menu(self, idx, btn, pos):
        menu = QMenu(self)
        act_del = menu.addAction("删除此收藏书签")
        chosen = menu.exec(btn.mapToGlobal(pos))
        if chosen == act_del and 0 <= idx < len(self.custom_bookmarks):
            self.custom_bookmarks.pop(idx)
            self._save_custom_bookmarks()
            self._rebuild_bookmark_bar()

    # ---------- Tabs & Navigation ----------
    def _ensure_qt_profile(self):
        if self.profile is not None:
            return
        self.profile = QWebEngineProfile(self._qt_profile_name, self)
        self.profile.setPersistentStoragePath(str(self._qt_dir))
        self.profile.setCachePath(str(self._qt_dir / "cache"))
        self.profile.setPersistentCookiesPolicy(QWebEngineProfile.PersistentCookiesPolicy.ForcePersistentCookies)
        self._ad_blocker = _ComicAdBlocker(self)
        self.profile.setUrlRequestInterceptor(self._ad_blocker)
        settings = self.profile.settings()
        settings.setAttribute(QWebEngineSettings.WebAttribute.JavascriptCanOpenWindows, False)
        settings.setAttribute(QWebEngineSettings.WebAttribute.AutoLoadImages, True)
        settings.setAttribute(QWebEngineSettings.WebAttribute.LocalStorageEnabled, True)
        self.profile.downloadRequested.connect(self._on_profile_download_requested)

    def add_web_tab(self, url=None, switch=True, *, target=None, use_qt=False):
        if self.chrome and not use_qt and not _is_bili_manga(url):
            view = ChromeView(self.chrome, target, blocked_hosts=_SAFE_AD_HOSTS)
        else:
            self._ensure_qt_profile()
            view = QWebEngineView()
            page = _ComicWebPage(self.profile, self, view)
            view.setPage(page)
        view._workspace_loaded = False
        view._chapter_document = object()
        view._restore_pending = False
        view._workspace_record = {}
        idx = self.tabs.addTab(view, "加载中...")
        if switch:
            self.tabs.setCurrentIndex(idx)

        view.titleChanged.connect(lambda t, v=view: self._set_tab_title(v, t))
        view.urlChanged.connect(lambda u, v=view: self._on_url_changed(v, u))
        view.loadStarted.connect(lambda v=view: self._on_web_load_started(v))
        view.loadProgress.connect(lambda p, v=view: self._on_web_load_progress(v, p))
        view.loadFinished.connect(lambda ok, v=view: self._on_web_load_finished(v, ok))

        if url:
            view.setUrl(QUrl(url))
        elif target:
            # Chrome 弹窗可能在信号连接前已完成首次导航。
            self._on_url_changed(view, view.url())
        return view

    def snapshot_workspace(self, callback):
        browser_workspace.snapshot(self, callback)

    def owned_process_ids(self):
        if self.chrome and not self.chrome.closed and self.chrome.pipe.process.poll() is None:
            return [self.chrome.pipe.process.pid]
        return []

    def restore_workspace(self, state):
        if self._workspace_closed:
            return
        for idx in reversed(range(self.tabs.count())):
            self._dispose_tab(idx)
        state = state if isinstance(state, dict) else {}
        records = state.get("tabs")
        for record in records if isinstance(records, list) else []:
            if not isinstance(record, dict):
                continue
            if record.get("kind") == "local":
                if not isinstance(record.get("images"), list):
                    continue
                files = [browser_workspace.decode_path(p, self.project_dir) for p in record["images"]]
                files = [p for p in files if p]
                if files:
                    tab = self._add_local_files(files)
                    tab.restore_position(record)
                continue
            raw = record.get("url")
            url = QUrl(raw if isinstance(raw, str) and raw else "about:blank")
            path = browser_workspace.decode_path(record.get("file"), self.project_dir)
            if path:
                url = QUrl.fromLocalFile(path)
            if url.scheme().lower() not in ("https", "http", "file", "about"):
                continue
            view = self.add_web_tab(switch=False, use_qt=_is_bili_manga(url))
            view._workspace_record = dict(record, url=url.toString())
            view._restore_pending = bool(record.get("position"))
            view.setZoomFactor(browser_workspace.zoom_value(record.get("zoom")))
            view.setUrl(url)
        if self.tabs.count():
            active = state.get("active", 0)
            self.tabs.setCurrentIndex(min(max(0, active if isinstance(active, int) else 0), self.tabs.count()-1))
        else:
            self.add_web_tab(DEFAULT_PAGE)

    def close_workspace(self):
        if self._workspace_closed:
            return
        self._workspace_closed = True
        self._translated_chapter = None
        self._kanfan_watch_timer.stop()
        self._ch_save_timeout.stop()
        self._kanfan_enabled = False
        self.cancel_active_capture_if_any()
        self._cancel_chapter_html_save()
        for idx in reversed(range(self.tabs.count())):
            self._dispose_tab(idx)
        if self.chrome:
            self.chrome.close()
        if self.profile:
            sip.delete(self.profile)
            self.profile = None

    def _dispose_tab(self, idx):
        view = self.tabs.widget(idx)
        self.tabs.removeTab(idx)
        if isinstance(view, ChromeView):
            view.dispose()
        sip.delete(view)

    def open_url_in_current_or_new(self, url):
        w = self.tabs.currentWidget()
        use_qt = not self.chrome or _is_bili_manga(url)
        if isinstance(w, QWebEngineView if use_qt else ChromeView):
            w._restore_pending = False
            w.setUrl(QUrl(url))
        else:
            # 跨浏览器打开新标签，保留原页面的历史与阅读位置。
            self.add_web_tab(url, switch=True)

    def open_local_comic_tab(self):
        files, _ = QFileDialog.getOpenFileNames(
            self, "选择本地漫画图片（可多选）", "", "图片文件 (*.png *.jpg *.jpeg *.webp *.bmp)"
        )
        if not files:
            return
        files.sort()
        self._add_local_files(files)

    def _add_local_files(self, files):
        tab = _LocalComicTab(files)
        title = f"本地:{os.path.basename(files[0])}"
        idx = self.tabs.addTab(tab, title[:16])
        self.tabs.setCurrentIndex(idx)
        return tab

    # ---------- 🌐 漫创看翻（生肉韩漫实时覆盖翻译引擎） ----------
    def _kanfan_is_configured(self):
        kind = (self._kanfan_cfg.get("kind") or "local_fast").lower()
        if kind in ("ollama", "local_fast"):
            return bool((self._kanfan_cfg.get("model") or "").strip())
        return bool((self._kanfan_cfg.get("api_key") or "").strip() and (self._kanfan_cfg.get("base_url") or "").strip())

    def _refresh_kanfan_ui(self):
        if self._kanfan_enabled:
            self.btn_kanfan_toggle.setText(" 看翻:开")
            self.btn_kanfan_toggle.setIcon(make_icon("globe", "#0369a1", 13, 1.9))
        else:
            self.btn_kanfan_toggle.setText(" 看翻:关")
            self.btn_kanfan_toggle.setIcon(make_icon("globe", "#0369a1", 13, 1.9))

        self.btn_kanfan_vis.setText(" 译文:显" if self._kanfan_visible else " 译文:隐")
        preset = get_preset_by_id(self._kanfan_cfg.get("preset_id"))
        short_model = (self._kanfan_cfg.get("model") or preset["model"])[:22]
        kind = (self._kanfan_cfg.get("kind") or "local_fast").lower()
        mode_tag = "极速本机" if kind == "local_fast" else ("本机视觉" if kind == "ollama" else "云端")
        if not self._kanfan_busy:
            if self._kanfan_is_configured():
                self.lbl_kanfan_status.setText(f"{mode_tag} · {short_model}")
            else:
                self.lbl_kanfan_status.setText("点击「设置」配置本机 Ollama 或云端 Key")

    def reload_translator_settings(self):
        self._translated_chapter = None
        self._kanfan_cfg = load_translator_config(self._data_dir)
        self._refresh_kanfan_ui()

    def open_translator_settings(self):
        dlg = TranslatorSettingsDialog(self._kanfan_cfg, self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            self._translated_chapter = None
            self._kanfan_cfg = save_translator_config(self._data_dir, dlg.build_config())
            self._refresh_kanfan_ui()
            self.status_message.emit(f"🌐 看翻翻译引擎已更新：{self._kanfan_cfg.get('model')}")
            return True
        return False

    def _on_kanfan_toggled(self, checked):
        if checked:
            if not self._kanfan_is_configured():
                ok = self.open_translator_settings()
                if not ok or not self._kanfan_is_configured():
                    self.btn_kanfan_toggle.blockSignals(True)
                    self.btn_kanfan_toggle.setChecked(False)
                    self.btn_kanfan_toggle.blockSignals(False)
                    self._kanfan_enabled = False
                    self._refresh_kanfan_ui()
                    return
            self._kanfan_enabled = True
            self._kanfan_visible = True
            self.btn_kanfan_vis.blockSignals(True)
            self.btn_kanfan_vis.setChecked(True)
            self.btn_kanfan_vis.blockSignals(False)
            self._refresh_kanfan_ui()
            if self._kanfan_cfg.get("auto_translate_on_scroll", True):
                self._kanfan_watch_timer.start()
            self.translate_current_screen(force=False)
            self.status_message.emit("🌐 漫创看翻已开启：正在高精度翻译当前生肉画面，后续滚屏将自动跟译")
        else:
            self._kanfan_enabled = False
            self._kanfan_watch_timer.stop()
            self._refresh_kanfan_ui()
            self.status_message.emit("🌐 漫创看翻已关闭（已有译文仍保留，可点「🧹 清译文」清除）")

    def _on_kanfan_vis_toggled(self, visible):
        self._kanfan_visible = bool(visible)
        self._refresh_kanfan_ui()
        w = self.tabs.currentWidget()
        if isinstance(w, WEB_VIEWS):
            w.page().runJavaScript(f"({_JS_KANFAN_SET_VISIBLE})({'true' if visible else 'false'});")

    def clear_kanfan_overlays(self):
        w = self.tabs.currentWidget()
        if isinstance(w, WEB_VIEWS):
            if self._cached_translation(w):
                self._translated_chapter = None
            url = w.url().toString()
            self._kanfan_bands_by_url.pop(url, None)
            w.page().runJavaScript(_JS_KANFAN_CLEAR)
        self._kanfan_context_lines = []
        self._refresh_kanfan_ui()
        self.status_message.emit("🧹 已清空当前网页翻译覆盖层与上下文缓存")

    def _on_web_load_started(self, view):
        view._workspace_loaded = False
        self._chapter_document_left(view)
        if view is self.tabs.currentWidget():
            self.load_bar.setValue(8)
            self.load_bar.show()

    def _on_web_load_progress(self, view, pct):
        if view is self.tabs.currentWidget():
            if 0 < pct < 100:
                self.load_bar.setValue(pct)
                self.load_bar.show()
            else:
                self.load_bar.hide()

    def _on_web_load_finished(self, view, ok):
        if self._workspace_closed or sip.isdeleted(view):
            return
        view._workspace_loaded = ok
        if ok and isinstance(view, QWebEngineView) and _is_bili_manga(view.url()):
            self._watch_bili_reader(view)
        if ok and view._restore_pending:
            browser_workspace.restore_web(self, view)
        if view is self.tabs.currentWidget():
            self.load_bar.hide()
        if not ok or view is not self.tabs.currentWidget():
            return
        url = view.url().toString()
        self._kanfan_bands_by_url.pop(url, None)
        self._kanfan_last_poll_y = None
        self._kanfan_stable_ticks = 0
        if self._kanfan_enabled and url.startswith(("http://", "https://", "file://")):
            QTimer.singleShot(700, lambda v=view, u=url: self._auto_translate_after_load(v, u))

    def _watch_bili_reader(self, view):
        # 阅读器异步加载索引，网页本身可能已经报告加载成功。只重试明确的索引错误。
        url = view.url()
        if not re.fullmatch(r"/mc[0-9]+/[0-9]+/?", url.path()):
            return
        if getattr(view, "_bili_retried_path", None) == url.path():
            return
        document = view._chapter_document

        def current():
            return (not self._workspace_closed and not sip.isdeleted(view)
                    and view._chapter_document is document and view.url() == url)

        def checked(state):
            if not current():
                return
            if state == "index_error":
                view._bili_retried_path = url.path()
                LOGGER.info("Bilibili reader image index failed; retrying once")
                view.reload()
            elif state == "waiting":
                delay = next(delays, None)
                if delay is not None:
                    QTimer.singleShot(delay, check)

        def check():
            if current():
                view.page().runJavaScript("""(() => {
                    const text = document.body?.innerText.slice(0, 300) || '';
                    if (text.includes('漫画图片索引载入失败') && text.includes('重试')) return 'index_error';
                    return document.querySelector('.manga-reader canvas') ? 'ready' : 'waiting';
                })()""", checked)

        delays = iter((500, 1000, 2000, 4000, 8000))
        check()

    def _auto_translate_after_load(self, view, expected_url):
        if self._workspace_closed or sip.isdeleted(view) or not self.isVisible() or not self._kanfan_enabled or self._scroll_active or self._kanfan_busy:
            return
        if view is self.tabs.currentWidget() and view.url().toString() == expected_url:
            self.translate_current_screen(force=False)

    def _band_uncovered_ratio(self, url, y1, y2):
        h = max(1.0, float(y2 - y1))
        bands = self._kanfan_bands_by_url.get(url) or []
        if not bands:
            return 1.0
        # 计算已翻译区间对 [y1, y2] 的并集覆盖长度
        segs = []
        for b1, b2 in bands:
            lo, hi = max(float(y1), float(b1)), min(float(y2), float(b2))
            if hi > lo:
                segs.append((lo, hi))
        if not segs:
            return 1.0
        segs.sort()
        covered = 0.0
        cur_l, cur_r = segs[0]
        for l, r in segs[1:]:
            if l <= cur_r:
                cur_r = max(cur_r, r)
            else:
                covered += cur_r - cur_l
                cur_l, cur_r = l, r
        covered += cur_r - cur_l
        return max(0.0, 1.0 - covered / h)

    def _poll_kanfan_scroll(self):
        if not self.isVisible() or not self._kanfan_enabled or self._kanfan_busy or self._scroll_active or self._kf_chap_active:
            return
        if not self._kanfan_cfg.get("auto_translate_on_scroll", True):
            return
        w = self.tabs.currentWidget()
        if not isinstance(w, WEB_VIEWS):
            return
        url = w.url().toString()
        if not url.startswith(("http://", "https://", "file://")):
            return

        def _on_poll(info):
            if not self.isVisible() or not isinstance(info, dict) or not self._kanfan_enabled or self._kanfan_busy or self._scroll_active:
                return
            cur_y = float(info.get("scrollTop", 0))
            vh = max(200.0, float(info.get("vh", 600)))
            if self._kanfan_last_poll_y is None or abs(cur_y - self._kanfan_last_poll_y) > 8.0:
                self._kanfan_last_poll_y = cur_y
                self._kanfan_stable_ticks = 0
                return
            self._kanfan_stable_ticks += 1
            # 停止滚动约 0.5~0.9 秒后检查新画面覆盖率
            if self._kanfan_stable_ticks >= 1:
                uncovered = self._band_uncovered_ratio(url, cur_y, cur_y + vh)
                if uncovered >= 0.42:
                    self._kanfan_stable_ticks = -999  # 防止重复触发，直到下一次滚动或本次结束
                    self.translate_current_screen(force=False)

        w.page().runJavaScript(_JS_KANFAN_POLL_SCROLL, _on_poll)

    def _with_clean_raw_page(self, view, callback):
        """
        如果开启了「截图自动隐藏译文层」且译文层正显示，
        先隐藏译文层 65ms 等 Chromium 重绘出干净生肉画面，执行完 callback 后立刻恢复显示。
        """
        need_hide = (
            isinstance(view, WEB_VIEWS)
            and bool(self._kanfan_cfg.get("hide_overlay_on_capture", True))
            and self._kanfan_visible
        )
        if not need_hide:
            callback()
            return

        view.page().runJavaScript(f"({_JS_KANFAN_SET_VISIBLE})(false);")

        def _do():
            if self._workspace_closed or sip.isdeleted(view) or self.tabs.currentWidget() is not view:
                return
            try:
                callback()
            finally:
                if self._kanfan_visible:
                    view.page().runJavaScript(f"({_JS_KANFAN_SET_VISIBLE})(true);")

        QTimer.singleShot(65, _do)

    def translate_current_screen(self, force=True):
        """对当前左侧网页视口执行一次高精度视觉翻译，并将中文气泡精准覆盖到对应页面坐标。"""
        if self._kanfan_busy or self._scroll_active or self._kf_chap_active or self._ch_export_busy:
            return
        w = self.tabs.currentWidget()
        if not isinstance(w, WEB_VIEWS):
            if force:
                QMessageBox.information(self, "提示", "当前标签页不是漫画网页，请切换到生肉漫画网页再翻译。")
            return
        if not self._kanfan_is_configured():
            if force:
                ok = self.open_translator_settings()
                if not ok or not self._kanfan_is_configured():
                    return
            else:
                return

        self._kanfan_busy = True
        self.btn_kanfan_once.setEnabled(False)
        self.lbl_kanfan_status.setText("⏳ 高精度识别翻译中...")
        target_url = w.url().toString()

        # 先查询页面安全视口、漫画主栏与锚点原点
        def _on_meta(meta):
            if not isinstance(meta, dict) or meta.get("vh", 0) <= 0:
                self._kanfan_finish_busy("读取页面视口失败")
                return

            def _on_anchor(anchor):
                if not isinstance(anchor, dict):
                    self._kanfan_finish_busy("读取页面坐标失败")
                    return
                # 抓图前先瞬间隐藏已有译文层，避免重叠区已有中文干扰模型读原韩文
                w.page().runJavaScript(f"({_JS_KANFAN_SET_VISIBLE})(false);")
                QTimer.singleShot(60, lambda: self._kanfan_grab_and_dispatch(w, target_url, meta, anchor))

            w.page().runJavaScript(_JS_KANFAN_ANCHOR, _on_anchor)

        w.page().runJavaScript(_JS_INSPECT_PAGE, _on_meta)

    def _kanfan_grab_and_dispatch(self, view, target_url, meta, anchor):
        try:
            pix = view.grab()
        finally:
            if self._kanfan_visible:
                view.page().runJavaScript(f"({_JS_KANFAN_SET_VISIBLE})(true);")

        if pix.isNull():
            self._kanfan_finish_busy("截屏失败")
            return

        arr = _qpixmap_to_rgb_array(pix)
        ph, pw = arr.shape[:2]
        vw = max(1.0, float(meta.get("vw", view.width())))
        vh = max(1.0, float(meta.get("vh", view.height())))
        scale_x = pw / vw
        scale_y = ph / vh

        # 精确裁剪掉顶部/底部固定导航栏与两侧网页黑边，只把纯粹漫画区域送给视觉模型（极大提升识别与定位精度！）
        crop_top_css = float(meta.get("safeTop", 0))
        crop_bot_css = float(meta.get("safeBottom", vh))
        if meta.get("hasCol"):
            crop_left_css = float(meta.get("colLeft", 0))
            crop_right_css = float(meta.get("colRight", vw))
        else:
            crop_left_css = 0.0
            crop_right_css = max(60.0, vw - 16.0)

        x1 = max(0, min(pw - 40, int(round(crop_left_css * scale_x))))
        x2 = max(x1 + 40, min(pw, int(round(crop_right_css * scale_x))))
        y1 = max(0, min(ph - 40, int(round(crop_top_css * scale_y))))
        y2 = max(y1 + 40, min(ph, int(round(crop_bot_css * scale_y))))

        crop_pil = Image.fromarray(arr[y1:y2, x1:x2], mode="RGB")

        self._kanfan_req_seq += 1
        req_id = self._kanfan_req_seq
        self._kanfan_req_ctx[req_id] = {
            "view": view,
            "url": target_url,
            "isDoc": bool(anchor.get("isDoc", True)),
            "anchorX": float(anchor.get("anchorX", 0)),
            "anchorY": float(anchor.get("anchorY", 0)),
            "scrollTop": float(anchor.get("scrollTop", 0)),
            "cropLeftCss": crop_left_css,
            "cropTopCss": crop_top_css,
            "cropWCss": max(1.0, crop_right_css - crop_left_css),
            "cropHCss": max(1.0, crop_bot_css - crop_top_css),
        }

        # 跨站点时重置滚动剧情上下文（同站跨话保留连贯性）
        if self._kanfan_last_url and target_url.split("/")[2:3] != self._kanfan_last_url.split("/")[2:3]:
            self._kanfan_context_lines = []
        self._kanfan_last_url = target_url

        self._kanfan_worker = _KanfanTranslateWorker(req_id, crop_pil, self._kanfan_cfg, self._kanfan_context_lines)
        self._kanfan_worker.finished_ok.connect(self._on_kanfan_result)
        self._kanfan_worker.failed.connect(self._on_kanfan_error)
        self._kanfan_worker.start()

    def _on_kanfan_result(self, req_id, res):
        ctx = self._kanfan_req_ctx.pop(req_id, None)
        if ctx is None:
            self._kanfan_finish_busy()
            return
        view = ctx["view"]
        url = ctx["url"]

        # 记录已翻译区间，避免反复重复翻译同一屏
        band_y1 = ctx["scrollTop"] + ctx["cropTopCss"]
        band_y2 = band_y1 + ctx["cropHCss"]
        self._kanfan_bands_by_url.setdefault(url, []).append((band_y1, band_y2))

        bubbles = res.get("bubbles") or []
        elapsed = res.get("elapsed_sec", 0)

        # 若用户已切走网址或关闭了该标签，直接安静丢弃
        if self.tabs.indexOf(view) < 0 or view.url().toString() != url:
            self._kanfan_finish_busy()
            return

        render_items = []
        for b in bubbles:
            vx1 = ctx["cropLeftCss"] + (b["left"] / 1000.0) * ctx["cropWCss"]
            vy1 = ctx["cropTopCss"] + (b["top"] / 1000.0) * ctx["cropHCss"]
            bw = max(46.0, ((b["right"] - b["left"]) / 1000.0) * ctx["cropWCss"])
            bh = max(26.0, ((b["bottom"] - b["top"]) / 1000.0) * ctx["cropHCss"])
            render_items.append(
                {
                    "x": ctx["anchorX"] + vx1,
                    "y": ctx["anchorY"] + vy1,
                    "w": bw,
                    "h": bh,
                    "type": b.get("type", "speech"),
                    "src": b.get("src", ""),
                    "zh": b.get("zh", ""),
                }
            )
            zh_line = b.get("zh", "").strip()
            if zh_line:
                self._kanfan_context_lines.append(zh_line)
        self._kanfan_context_lines = self._kanfan_context_lines[-14:]

        js_items = json.dumps(render_items, ensure_ascii=False)
        is_doc_js = "true" if ctx["isDoc"] else "false"
        vis_js = "true" if self._kanfan_visible else "false"
        view.page().runJavaScript(f"({_JS_KANFAN_RENDER})({js_items}, {is_doc_js}, {vis_js});")

        msg = f"✅ 本屏已译 {len(render_items)} 格 ({elapsed}s)" if render_items else f"本屏无外文气泡 ({elapsed}s)"
        self._kanfan_finish_busy(msg)
        self.status_message.emit(f"🌐 漫创看翻：{msg}（悬停中文气泡可查看原文，双击单条可隐藏）")

    def _on_kanfan_error(self, req_id, err):
        ctx = self._kanfan_req_ctx.pop(req_id, None)
        short = str(err).replace("\n", " ")[:64]
        self._kanfan_finish_busy(f"❌ 翻译失败：{short}")
        self.status_message.emit(f"❌ 漫创看翻出错：{err}")

    def _kanfan_finish_busy(self, status_text=None):
        self._kanfan_busy = False
        self.btn_kanfan_once.setEnabled(not self._kf_chap_active)
        self._kanfan_stable_ticks = 0
        if status_text:
            self.lbl_kanfan_status.setText(status_text)
        else:
            self._refresh_kanfan_ui()

    def _cached_translation(self, view):
        cached = self._translated_chapter
        if cached and cached["view"] is view and view.url().toString() == cached["url"]:
            return cached
        return None

    def _export_chapter_translation(self, cached):
        self._launch_chapter_export_worker(
            "translated_ai", cached["entries"], cached["title"], cached["url"], origin=cached["view"])

    def start_translate_and_export_ai(self):
        if self.has_running_task():
            self.status_message.emit("请等待当前采集、翻译或保存任务完成。")
            return
        view = self.tabs.currentWidget()
        cached = self._cached_translation(view)
        if cached:
            self._export_chapter_translation(cached)
        else:
            self.start_kanfan_chapter(from_top=True, auto_export=True)

    def start_kanfan_chapter(self, from_top=None, *, auto_export=False):
        if self._kf_chap_active:
            self._stop_translation_at_current_screen()
            return
        if self.has_running_task():
            self.status_message.emit("请等待当前采集、翻译或保存任务完成。")
            return
        view = self.tabs.currentWidget()
        if not isinstance(view, WEB_VIEWS):
            QMessageBox.information(self, "译整话", "请先打开要翻译的漫画网页。")
            return
        if not self._kanfan_is_configured():
            if not self.open_translator_settings() or not self._kanfan_is_configured():
                return
        if not view._workspace_loaded or self.tabs.currentWidget() is not view:
            self.status_message.emit("请在章节加载完成后重试。")
            return

        job = self._kf_chap_job = {"view": view, "url": view.url().toString(), "auto_export": auto_export}
        self._kf_chap_active = True
        self._kf_chap_screens = 0
        self._kf_chap_bubbles = 0
        self._kf_chap_fast_entries = []
        self._kf_chap_start_y = None
        self.btn_kanfan_chapter.setText(" 停止译整话")
        for btn in (self.btn_kanfan_once, self.btn_kanfan_export_ai, self.btn_autoscroll,
                    self.btn_save_chapter, self.btn_snip, self.btn_snap, self.btn_kanfan_clear, self.btn_kanfan_cfg):
            btn.setEnabled(False)
        self.lbl_kf_chap_progress.setText("正在识别章节")
        self.kf_chap_banner.show()

        def inspected(meta):
            if self._kf_chap_job is not job:
                return
            if not isinstance(meta, dict) or meta.get("vh", 0) <= 0:
                self._on_kf_chap_batch_failed("无法读取网页滚动信息")
                return
            cur_y = float(meta.get("scrollTop", 0))
            go_top = from_top
            if go_top is None and cur_y >= 300:
                box = QMessageBox(self)
                box.setWindowTitle("译整话")
                box.setText("选择翻译起点")
                begin = box.addButton("从章节开头", QMessageBox.ButtonRole.AcceptRole)
                here = box.addButton("从当前位置", QMessageBox.ButtonRole.ActionRole)
                box.addButton("取消", QMessageBox.ButtonRole.RejectRole)
                box.exec()
                if self._kf_chap_job is not job:
                    return
                choice = box.clickedButton()
                if choice not in (begin, here):
                    self.stop_kanfan_chapter(return_to_start=False)
                    return
                go_top = choice is begin
            elif go_top is None:
                go_top = True

            self._translated_chapter = None
            self._kf_chap_meta = meta
            self._kf_chap_start_y = 0 if go_top or cur_y <= 2 else cur_y
            self._kanfan_visible = True
            self.btn_kanfan_vis.setChecked(True)
            if self._kf_chap_start_y:
                self._start_kf_chapter_scroll()
            else:
                self._start_chapter_preload(
                    view, meta, lambda result: self._on_kf_chapter_images(job, result),
                    copy_pixels=not isinstance(view, ChromeView), restore_y=0)

        view.page().runJavaScript(_JS_INSPECT_PAGE, inspected)

    def _on_kf_chapter_images(self, job, result):
        if self._kf_chap_job is not job:
            return
        view = job["view"]
        if result and result.get("limit"):
            self._on_kf_chap_batch_failed("章节未能在预加载时限内读取完整")
        elif result and result.get("items") and not result["pending"]:
            self._kf_chap_is_doc = result["isDoc"]
            self._kf_chap_screens = len(result["items"])
            self._launch_kf_chap_batch_worker(result["items"], connection=self._chapter_connection(view))
        else:
            self._start_kf_chapter_scroll()

    def _start_kf_chapter_scroll(self):
        job = self._kf_chap_job
        if job is None:
            return
        view = job["view"]
        self._kf_chap_fast_collecting = True
        self._kf_chap_img_wait_ms = 0
        self.lbl_kf_chap_progress.setText("正在滚动采集章节")
        view.page().runJavaScript(f"({_JS_KANFAN_SET_VISIBLE})(false);")
        self._restore_chapter_scroll(view, self._kf_chap_start_y,
                                     lambda _: QTimer.singleShot(180, lambda: self._kf_fast_collect_wait(job)))

    def _kf_fast_collect_wait(self, job):
        if self._kf_chap_job is not job or not self._kf_chap_fast_collecting:
            return
        meta = self._kf_chap_meta
        safe_top = int(meta.get("safeTop", 0))
        safe_bot = int(meta.get("safeBottom", meta.get("vh", 800)))
        js = f"({_JS_CHECK_IMAGES})({safe_top}, {safe_bot});"
        job["view"].page().runJavaScript(js, lambda info: self._on_kf_fast_collect_checked(job, info))

    def _on_kf_fast_collect_checked(self, job, info):
        if self._kf_chap_job is not job or not self._kf_chap_fast_collecting:
            return
        pending = int((info or {}).get("pending", 0)) if isinstance(info, dict) else 0
        if pending and self._kf_chap_img_wait_ms < 1600:
            self._kf_chap_img_wait_ms += 180
            QTimer.singleShot(180, lambda: self._kf_fast_collect_wait(job))
            return
        if pending:
            job["partial"] = True
        self._kf_chap_img_wait_ms = 0
        job["view"].page().runJavaScript(_JS_KANFAN_ANCHOR, lambda anchor: self._on_kf_fast_collect_grab(job, anchor))

    def _on_kf_fast_collect_grab(self, job, anchor):
        if self._kf_chap_job is not job or not self._kf_chap_fast_collecting:
            return
        view = job["view"]
        meta = self._kf_chap_meta
        pix = view.grab()
        if not isinstance(anchor, dict) or pix.isNull():
            self._on_kf_chap_batch_failed("无法采集漫画画面")
            return
        self._kf_chap_is_doc = bool(anchor.get("isDoc", True))
        arr = _qpixmap_to_rgb_array(pix)
        ph, pw = arr.shape[:2]
        vw = max(1.0, float(meta.get("vw", view.width())))
        vh = max(1.0, float(meta.get("vh", view.height())))
        sx, sy = pw / vw, ph / vh
        top = float(meta.get("safeTop", 0))
        bottom = float(meta.get("safeBottom", vh))
        left = float(meta.get("colLeft", 0)) if meta.get("hasCol") else 0.0
        right = float(meta.get("colRight", vw)) if meta.get("hasCol") else max(60.0, vw - 16.0)
        x1, x2 = max(0, round(left * sx)), min(pw, round(right * sx))
        y1, y2 = max(0, round(top * sy)), min(ph, round(bottom * sy))
        if x2 <= x1 or y2 <= y1:
            self._on_kf_chap_batch_failed("漫画采集区域为空")
            return
        self._kf_chap_fast_entries.append({
            "pil": Image.fromarray(arr[y1:y2, x1:x2]),
            "x": float(anchor.get("anchorX", 0)) + x1 / sx,
            "y": float(anchor.get("anchorY", 0)) + y1 / sy,
            "w": (x2 - x1) / sx,
            "h": (y2 - y1) / sy,
        })
        self._kf_chap_screens = len(self._kf_chap_fast_entries)
        step = max(1, round((bottom - top) * 0.84))
        view.page().runJavaScript(f"({_JS_SCROLL_BY})({step});", lambda res: self._on_kf_fast_collect_scrolled(job, res))

    def _on_kf_fast_collect_scrolled(self, job, res):
        if self._kf_chap_job is not job or not self._kf_chap_fast_collecting:
            return
        if not isinstance(res, dict):
            self._on_kf_chap_batch_failed("无法读取漫画滚动位置")
            return
        if res["delta"] <= 2:
            self._finish_kf_fast_collect(complete=res["atBottom"])
        elif self._kf_chap_screens >= self._kf_chap_max_screens:
            self._finish_kf_fast_collect(complete=False)
        else:
            pct = min(100, round((res["after"] + res["clientHeight"]) / res["scrollHeight"] * 100))
            self.lbl_kf_chap_progress.setText(f"正在采集第 {self._kf_chap_screens + 1} 屏 · {pct}%")
            QTimer.singleShot(160, lambda: self._kf_fast_collect_wait(job))

    def _stop_translation_at_current_screen(self):
        if self._kf_chap_fast_collecting and self._kf_chap_fast_entries and not self._kf_chap_job["auto_export"]:
            self._finish_kf_fast_collect(complete=False)
        else:
            self.stop_kanfan_chapter()

    def _finish_kf_fast_collect(self, *, complete):
        self._kf_chap_fast_collecting = False
        entries, self._kf_chap_fast_entries = self._kf_chap_fast_entries, []
        job = self._kf_chap_job
        job["partial"] = job.get("partial", False) or not complete
        if not entries or (job["partial"] and job["auto_export"]):
            self._on_kf_chap_batch_failed("未能采集完整章节，请确认图片加载后重试")
            return
        self._restore_chapter_scroll(job["view"], self._kf_chap_start_y)
        self._launch_kf_chap_batch_worker(entries)

    def _launch_kf_chap_batch_worker(self, entries, connection=None):
        job = self._kf_chap_job
        if job is None:
            return
        self.lbl_kf_chap_progress.setText("正在识别并翻译")
        worker = _KanfanChapterBatchWorker(entries, self._kanfan_cfg, connection)
        self._kf_chap_batch_worker = worker
        worker.status_update.connect(self._on_kf_chap_status)
        worker.batch_ready.connect(self._on_kf_chap_batch_ready)
        worker.finished_ok.connect(self._on_kf_chap_batch_done)
        worker.failed.connect(self._on_kf_chap_batch_failed)
        worker.originals_unavailable.connect(self._on_kf_originals_unavailable)
        worker.finished.connect(self._release_kf_worker_entries)
        worker.start()

    def _on_kf_chap_status(self, message):
        if self._kf_chap_job and self.sender() is self._kf_chap_batch_worker:
            self.lbl_kf_chap_progress.setText(message)

    def _on_kf_originals_unavailable(self):
        if self._kf_chap_job and self.sender() is self._kf_chap_batch_worker:
            self._start_kf_chapter_scroll()

    def _release_kf_worker_entries(self):
        self.sender().entries = []

    def _on_kf_chap_batch_ready(self, render_items, done_cnt, total_cnt):
        job = self._kf_chap_job
        if job is None or self.sender() is not self._kf_chap_batch_worker:
            return
        view, url = job["view"], job["url"]
        self._kf_chap_bubbles = done_cnt
        js_items = json.dumps(render_items, ensure_ascii=False)
        is_doc = "true" if self._kf_chap_is_doc else "false"
        visible = "true" if self._kanfan_visible else "false"
        view.page().runJavaScript(f"({_JS_KANFAN_RENDER})({js_items}, {is_doc}, {visible});")
        if render_items:
            y_min = min(it["y"] for it in render_items)
            y_max = max(it["y"] + it["h"] for it in render_items)
            self._kanfan_bands_by_url.setdefault(url, []).append((y_min, y_max))
        self.lbl_kf_chap_progress.setText(f"正在翻译 · {done_cnt}/{total_cnt} 个气泡")

    def _on_kf_chap_batch_done(self, res):
        job = self._kf_chap_job
        if job is None or self.sender() is not self._kf_chap_batch_worker:
            return
        entries = res["packed_entries"]
        cached = None
        if not self._kf_chap_start_y and not job.get("partial") and any(ent["bubbles"] for ent in entries):
            cached = {"view": job["view"], "url": job["url"], "title": job["view"].title(), "entries": entries}
            self._translated_chapter = cached
        self._kf_chap_bubbles = res.get("total_bubbles", self._kf_chap_bubbles)
        self.stop_kanfan_chapter(finished=True)
        if job["auto_export"]:
            if cached:
                self._export_chapter_translation(cached)
            else:
                self.status_message.emit("本章未识别到可导出的译文。")

    def _on_kf_chap_batch_failed(self, err):
        sender = self.sender()
        if self._kf_chap_job is None or (
            isinstance(sender, _KanfanChapterBatchWorker) and sender is not self._kf_chap_batch_worker
        ):
            return
        self.stop_kanfan_chapter()
        QMessageBox.warning(self, "整话翻译失败", err)

    def stop_kanfan_chapter(self, return_to_start=True, finished=False):
        job, self._kf_chap_job = self._kf_chap_job, None
        if job is None:
            return
        self._kf_chap_active = False
        self._kf_chap_fast_collecting = False
        self._kf_chap_fast_entries = []
        if not finished and self._kf_chap_batch_worker is not None:
            self._kf_chap_batch_worker.request_stop()
        preloading = self._chapter_preload
        if preloading and preloading["view"] is job["view"]:
            self._cancel_chapter_preload(restore=return_to_start)
        self.kf_chap_banner.hide()
        self.btn_kanfan_chapter.setText(" 译整话")
        for btn in (self.btn_kanfan_once, self.btn_autoscroll, self.btn_snip, self.btn_snap,
                    self.btn_kanfan_clear, self.btn_kanfan_cfg):
            btn.setEnabled(True)
        self._reset_chapter_export_ui()
        view = job["view"]
        if not self._workspace_closed and not sip.isdeleted(view) and view.url().toString() == job["url"]:
            visible = "true" if self._kanfan_visible else "false"
            view.page().runJavaScript(f"({_JS_KANFAN_SET_VISIBLE})({visible});")
            if return_to_start and not preloading and self._kf_chap_start_y is not None:
                self._restore_chapter_scroll(view, self._kf_chap_start_y)
        if finished:
            prefix = "已翻译选定画面" if self._kf_chap_start_y or job.get("partial") else "整话翻译完成"
            self.lbl_kanfan_status.setText(f"{prefix} · {self._kf_chap_bubbles} 个气泡")
        else:
            self.lbl_kanfan_status.setText("已停止整话翻译")
        self.status_message.emit(self.lbl_kanfan_status.text())

    # ---------- Mode 1: Free Snip (F1 / F2) ----------
    def start_snip(self):
        if self.tabs.count() == 0 or self._scroll_active or self._chapter_preload or self._kf_chap_active:
            return
        if self.snip_overlay.isVisible():
            return
        self.snap_overlay.dismiss()
        w = self.tabs.currentWidget()
        self._with_clean_raw_page(w, self.snip_overlay.activate)

    # ---------- Mode 2: Smart Panel-Snap Click Capture (F3) ----------
    def start_smart_snap(self):
        if self.tabs.count() == 0 or self._scroll_active or self._chapter_preload or self._kf_chap_active:
            return
        if self.snap_overlay.isVisible():
            return
        self.snip_overlay.dismiss()
        w = self.tabs.currentWidget()
        if w is None:
            return
        content_rect = QRect(w.mapTo(self.tabs, QPoint(0, 0)), w.size())

        if isinstance(w, WEB_VIEWS):
            # 快速向网页读取漫画主栏列宽参考（超时自动回退纯视觉检测）
            done = {"fired": False}

            def _launch(col_hint_phys=None):
                if done["fired"] or self._workspace_closed or sip.isdeleted(w) or self.tabs.currentWidget() is not w:
                    return
                done["fired"] = True

                def _do_activate():
                    self.snap_overlay.activate(content_rect_logical=content_rect, col_hint_phys=col_hint_phys)
                    self.status_message.emit(
                        f"🎯 智能吸格已开启（识别 {len(self.snap_overlay.boxes_phys)} 格）：点一下直接入表，按住拖框可自定义，Shift+点击连拍"
                    )

                self._with_clean_raw_page(w, _do_activate)

            def _on_js(info):
                hint = None
                try:
                    if isinstance(info, dict) and info.get("hasCol") and info.get("vw", 0) > 0:
                        dpr = float(self.devicePixelRatioF() or 1.0)
                        scale_x = (w.width() * dpr) / float(info["vw"])
                        hx1 = int(round(info["colLeft"] * scale_x))
                        hx2 = int(round(info["colRight"] * scale_x))
                        if hx2 - hx1 >= 160:
                            hint = (hx1, hx2)
                except Exception:
                    hint = None
                _launch(hint)

            QTimer.singleShot(180, lambda: _launch(None))
            w.page().runJavaScript(_JS_INSPECT_PAGE, _on_js)
        else:
            self.snap_overlay.activate(content_rect_logical=content_rect, col_hint_phys=None)
            self.status_message.emit(
                f"🎯 智能吸格已开启（本地漫画识别 {len(self.snap_overlay.boxes_phys)} 格）：点一下直接入表，Shift+点击连拍"
            )

    # ---------- Mode 3: Auto-Scroll Chapter Capture + Visual Slice Review ----------
    def start_auto_scroll_capture(self):
        if self._scroll_active:
            self._finish_auto_scroll(cancelled=False)
            return
        if self._ch_export_busy or self._kf_chap_active:
            self.status_message.emit("请等待当前翻译或保存任务完成。")
            return

        w = self.tabs.currentWidget()
        if isinstance(w, _LocalComicTab):
            self._slice_local_comic_tab(w)
            return

        if not isinstance(w, WEB_VIEWS):
            QMessageBox.information(self, "提示", "请先打开要抓取的漫画网页或本地漫画标签页")
            return

        dlg = _AutoScrollConfigDialog(self)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return

        self._scroll_opts = dlg.get_options()
        try:
            self._scroll_cache_dir = tempfile.mkdtemp(prefix=".scroll-cache-", dir=self.profile_dir)
        except OSError as exc:
            LOGGER.exception("Could not create scroll slice screenshot cache")
            QMessageBox.warning(self, "无法开始滚屏切图", str(exc))
            return
        LOGGER.info("Scroll slice started; auto_import=%s from_top=%s limit=%d",
                    self._scroll_opts["auto_import"], self._scroll_opts["from_top"],
                    self._scroll_opts["max_screens"])
        self._scroll_mode = "slice"
        self._scroll_view = w
        self._slice_has_missing_images = False
        self._scroll_active = True
        self._scroll_frames = []
        self._scroll_deltas = []
        self._scroll_img_wait_ms = 0
        self.btn_autoscroll.setEnabled(False)
        self.btn_save_chapter.setEnabled(False)
        self.btn_snip.setEnabled(False)
        self.btn_snap.setEnabled(False)
        self.btn_stop_and_slice.setText("⏹ 停止并立即切图")
        self.scroll_banner.show()
        self.lbl_scroll_progress.setText("📸 正在分析网页滚动容器与漫画主栏...")
        self.status_message.emit("📸 自动滚屏切分已启动：看到本章结束或出现评论区时可随时点「停止并立即切图」")

        # 滚屏抓整话时自动隐藏翻译覆盖层，确保抓下来的都是干净无遮挡的生肉原图
        if self._kanfan_cfg.get("hide_overlay_on_capture", True):
            w.page().runJavaScript(f"({_JS_KANFAN_SET_VISIBLE})(false);")

        self._inspect_scroll_capture(w)

    def _slice_local_comic_tab(self, tab):
        """如果当前是本地漫画标签页，直接把本地图片拼接后弹出智能切格筛选窗！"""
        imgs = []
        for p in getattr(tab, "image_paths", []):
            try:
                imgs.append(Image.open(p).convert("RGB"))
            except Exception:
                continue
        if not imgs:
            QMessageBox.warning(self, "提示", "未找到可读取的本地漫画图片")
            return
        max_w = max(im.width for im in imgs)
        norm = []
        for im in imgs:
            if im.width != max_w:
                im = im.resize((max_w, max(1, int(round(im.height * max_w / im.width)))), Image.Resampling.LANCZOS)
            norm.append(np.asarray(im, dtype=np.uint8))
        stitched = Image.fromarray(np.vstack(norm), mode="RGB") if len(norm) > 1 else Image.fromarray(norm[0], mode="RGB")
        self._apply_scroll_slices(stitched, "standard", "本地漫画拼接切分", auto_import=False)

    def _apply_scroll_slices(self, stitched, sensitivity, title, *, auto_import):
        panels = None
        if auto_import:
            panels = slice_long_comic_array(
                np.asarray(stitched, dtype=np.uint8), sensitivity=sensitivity,
                split_side_by_side=True, auto_trim_sides=True,
            )
            images = [panel["image"] for panel in panels if panel.get("recommended", True)]
            LOGGER.info("Scroll slice completed; panels=%d recommended=%d", len(panels), len(images))
            if images and self._import_batch(images):
                LOGGER.info("Scroll slices automatically imported; count=%d", len(images))
                return
        review = SliceReviewDialog(
            stitched, initial_sensitivity=sensitivity, chapter_title=title, parent=self,
            initial_panels=panels, import_batch=self._import_batch,
        )
        try:
            if review.exec() != QDialog.DialogCode.Accepted:
                self.status_message.emit("已取消导入切格结果")
        finally:
            review.stitched_arr = None
            review.deleteLater()

    def _inspect_scroll_capture(self, view):
        attr = QWebEngineSettings.WebAttribute.ShowScrollBars
        if isinstance(view, QWebEngineView):
            settings = view.page().settings()
            self._scroll_bars_were_visible = settings.testAttribute(attr)
            settings.setAttribute(attr, False)
        view.page().runJavaScript(f"({_JS_CAPTURE_SCROLLBARS})(true);")
        def inspect_when_ready():
            view.page().runJavaScript(_JS_INSPECT_PAGE, self._scroll_callback(self._on_scroll_inspected))

        QTimer.singleShot(100, self._scroll_callback(inspect_when_ready))

    def _scroll_callback(self, callback):
        cache = self._scroll_cache_dir

        def if_current(*args):
            if self._scroll_active and self._scroll_cache_dir == cache:
                callback(*args)

        return if_current

    def _on_scroll_inspected(self, meta):
        if not self._scroll_active or self._scroll_view is None:
            return
        if not isinstance(meta, dict) or meta.get("vh", 0) <= 0:
            self._finish_auto_scroll(cancelled=True)
            QMessageBox.warning(self, "无法识别页面", "未能读取当前网页滚动信息，请等待网页加载完成后再试。")
            return

        self._scroll_meta = meta
        if self._scroll_mode in ("export", "export_translated") and meta.get("hasCol"):
            viewport = float(meta.get("contentViewport", meta["vw"]))
            left = float(meta.get("rawLeft", 0))
            right = float(meta.get("rawRight", viewport))
            required = max(right, right - left)
            if required > viewport + 4 and self._scroll_fit_attempts < 4:
                self._scroll_fit_attempts += 1
                view = self._scroll_view
                zoom = max(0.25, view.zoomFactor() * viewport / required * 0.97)
                if zoom < view.zoomFactor() - 0.01:
                    LOGGER.info("Fitting comic width; viewport=%.0f column=%.0f zoom=%.3f",
                                viewport, required, zoom)
                    view.setZoomFactor(zoom)

                    def inspect_fitted_page():
                        view.page().runJavaScript(_JS_INSPECT_PAGE, self._scroll_callback(self._on_scroll_inspected))

                    QTimer.singleShot(300, self._scroll_callback(inspect_fitted_page))
                    return
            self._scroll_capture_details["column_clipped"] = required > viewport + 4 or left < -4
            self._scroll_capture_details["capture_zoom"] = round(self._scroll_view.zoomFactor(), 3)
            self._scroll_capture_details["column_width_css"] = round(right - left)
            self._scroll_capture_details["viewport_width_css"] = round(viewport)
        bounds = meta["captureBounds"]
        left, top, right, bottom = (bounds[edge] for edge in ("left", "top", "right", "bottom"))
        if meta.get("hasCol"):
            col_left, col_right = max(left, meta["colLeft"]), min(right, meta["colRight"])
            if col_right - col_left >= 60:
                left, right = col_left, col_right
        if self._scroll_opts.get("avoid_fixed"):
            safe_top, safe_bottom = max(top, meta["safeTop"]), min(bottom, meta["safeBottom"])
            if safe_bottom - safe_top >= 40:
                top, bottom = safe_top, safe_bottom
        self._scroll_crop = (left, top, right, bottom)
        LOGGER.info("Scroll frame geometry; mode=%s viewport=%dx%d crop=%s",
                    self._scroll_mode, meta["vw"], meta["vh"], self._scroll_crop)
        capture = self._scroll_callback(self._wait_images_then_capture)
        if self._scroll_opts.get("from_top"):
            self._scroll_view.page().runJavaScript(_JS_SCROLL_TOP, self._scroll_callback(
                lambda _: QTimer.singleShot(self._scroll_opts["delay_ms"], capture)))
        else:
            QTimer.singleShot(250, capture)

    def _wait_images_then_capture(self):
        if not self._scroll_active or self._scroll_view is None:
            return
        _, safe_top, _, safe_bot = self._scroll_crop

        js = f"({_JS_CHECK_IMAGES})({safe_top}, {safe_bot}, true);"
        self._scroll_view.page().runJavaScript(js, self._scroll_callback(self._on_images_checked))

    def _on_images_checked(self, info):
        if not self._scroll_active or self._scroll_view is None:
            return
        pending = int((info or {}).get("pending", 0)) if isinstance(info, dict) else 0
        # 如果当前屏还有图片在懒加载中，最多再等 2.5 秒
        if pending > 0 and self._scroll_img_wait_ms < 2500:
            self._scroll_img_wait_ms += 280
            self.lbl_scroll_progress.setText(
                f"📸 第 {len(self._scroll_frames) + 1} 屏：等待 {pending} 张漫画图加载完..."
            )
            QTimer.singleShot(280, self._scroll_callback(self._wait_images_then_capture))
            return

        if pending and self._scroll_mode in ("export", "export_translated"):
            self._scroll_capture_details["screens_with_pending_images"] += 1
            LOGGER.warning("Scroll captured with pending images; frame=%d pending=%d",
                           len(self._scroll_frames) + 1, pending)
        elif pending and self._scroll_mode == "slice":
            self._slice_has_missing_images = True
        self._scroll_img_wait_ms = 0
        frame_bottom = info.get("captureBottom") if isinstance(info, dict) else None
        self._capture_current_frame(frame_bottom)

    def _capture_current_frame(self, frame_bottom=None):
        if not self._scroll_active or self._scroll_view is None:
            return
        view = self._scroll_view
        meta = self._scroll_meta
        pix = view.grab()
        if pix.isNull():
            self._finish_auto_scroll(reason="screenshot_failed")
            return

        arr = _qpixmap_to_rgb_array(pix)
        ph, pw = arr.shape[:2]
        vw = max(1.0, float(meta.get("vw", view.width())))
        vh = max(1.0, float(meta.get("vh", view.height())))
        scale_x = pw / vw
        scale_y = ph / vh
        self._scroll_scale_y = scale_y

        # CSS 的 client 区域已排除滚动条。裁切时向内取整，避免缩放后保留一行栏边。
        left, top, right, bottom = self._scroll_crop
        if isinstance(frame_bottom, (int, float)):
            bottom = min(bottom, frame_bottom)
        x1, x2 = max(0, math.ceil(left * scale_x)), min(pw, math.floor(right * scale_x))
        y1, y2 = max(0, math.ceil(top * scale_y)), min(ph, math.floor(bottom * scale_y))
        if x2 - x1 < 40 or y2 - y1 < 40:
            LOGGER.warning("Scroll capture viewport too small; crop=%s pixels=(%d,%d,%d,%d)",
                           self._scroll_crop, x1, y1, x2, y2)
            self._finish_auto_scroll(reason="viewport_too_small")
            return

        crop_pil = Image.fromarray(arr[y1:y2, x1:x2], mode="RGB")
        if self._scroll_mode in ("export", "export_translated"):
            if self._scroll_frames and crop_pil.width != self._scroll_capture_details["frame_width"]:
                crop_pil.close()
                self._finish_auto_scroll(reason="viewport_changed")
                return
            self._scroll_capture_details["frame_width"] = crop_pil.width
        path = os.path.join(self._scroll_cache_dir, f"{len(self._scroll_frames):06d}.png")
        try:
            with crop_pil:
                crop_pil.save(path, "PNG", compress_level=1)
        except OSError:
            LOGGER.exception("Could not cache scroll screenshot")
            self._finish_auto_scroll(reason="cache_write_failed")
            return
        self._scroll_frames.append(path)

        max_screens = self._scroll_opts.get("max_screens")
        if max_screens and len(self._scroll_frames) >= max_screens:
            self._finish_auto_scroll(reason="screen_limit")
            return

        # 向下滚动安全高度的 68%（保留 32% 重叠带供像素级无缝拼接）
        safe_h_css = (y2 - y1) / scale_y
        step_css = max(1, round(safe_h_css * 0.68))
        js = f"({_JS_SCROLL_BY})({step_css});"
        view.page().runJavaScript(js, self._scroll_callback(self._on_scrolled_step))

    def _on_scrolled_step(self, res):
        if not self._scroll_active or self._scroll_view is None:
            return
        if not isinstance(res, dict):
            self._finish_auto_scroll(reason="scroll_failed")
            return

        delta = float(res.get("delta", 0))
        after = float(res.get("after", 0))
        s_h = max(1.0, float(res.get("scrollHeight", 1)))
        c_h = max(1.0, float(res.get("clientHeight", 1)))
        pct = min(100, int(round((after + c_h) / s_h * 100)))
        if self._scroll_mode in ("export", "export_translated"):
            self._scroll_capture_details.update(
                page_percent=pct, scroll_top_css=round(after), page_height_css=round(s_h),
            )
            if len(self._scroll_frames) == 1 or len(self._scroll_frames) % 25 == 0:
                LOGGER.debug("Scroll progress; frames=%d percent=%d height=%d",
                             len(self._scroll_frames), pct, round(s_h))

        self.lbl_scroll_progress.setText(
            f"📸 自动滚屏中：已抓 {len(self._scroll_frames)} 屏  |  页面进度约 {pct}%（遇到评论区可随时点停止）"
        )

        # 如果已经滑不动（到底部），停止并立刻拼图切格
        if delta <= 2.0:
            self._finish_auto_scroll(reason="page_bottom" if res.get("atBottom") else "scroll_stalled")
            return

        self._scroll_deltas.append(delta)
        QTimer.singleShot(self._scroll_opts.get("delay_ms", 550), self._scroll_callback(self._wait_images_then_capture))

    def _finish_auto_scroll(self, cancelled=False, reason="manual_stop"):
        if not self._scroll_active:
            return
        self._scroll_active = False
        mode = self._scroll_mode
        is_export = mode in ("export", "export_translated")
        self._scroll_mode = "slice"
        view = self._scroll_view
        self._scroll_view = None
        self.scroll_banner.hide()
        self.btn_stop_and_slice.setText("⏹ 停止并立即切图")
        self.btn_autoscroll.setEnabled(True)
        self.btn_save_chapter.setEnabled(not self._ch_export_busy)
        self.btn_kanfan_export_ai.setEnabled(not self._ch_export_busy)
        self.btn_snip.setEnabled(True)
        self.btn_snap.setEnabled(True)
        if isinstance(view, WEB_VIEWS):
            if isinstance(view, QWebEngineView):
                view.page().settings().setAttribute(QWebEngineSettings.WebAttribute.ShowScrollBars,
                                                    self._scroll_bars_were_visible)
            view.page().runJavaScript(f"({_JS_CAPTURE_SCROLLBARS})(false);")
            if self._kanfan_visible and mode != "export_translated":
                view.page().runJavaScript(f"({_JS_KANFAN_SET_VISIBLE})(true);")

        frames = list(self._scroll_frames)
        cache = self._scroll_cache_dir
        deltas = list(self._scroll_deltas)
        scale_y = self._scroll_scale_y
        sens = self._scroll_opts.get("sensitivity", "standard")
        self._scroll_frames = []
        self._scroll_deltas = []

        if is_export:
            if isinstance(view, WEB_VIEWS):
                view.setZoomFactor(self._scroll_original_zoom)
            details = self._scroll_capture_details
            details.update(frames=len(frames), reason="cancelled" if cancelled else reason)
            details["complete"] = (
                reason == "page_bottom" and not cancelled
                and not details["column_clipped"] and not details["screens_with_pending_images"]
            )
            LOGGER.info("Scroll capture stopped; %s", details)
        else:
            LOGGER.info("Scroll slice capture stopped; frames=%d reason=%s",
                        len(frames), "cancelled" if cancelled else reason)
        if cancelled or not frames:
            shutil.rmtree(cache, ignore_errors=True)
            self.status_message.emit("已取消自动滚屏抓取" if cancelled else "滚屏没有抓到画面，请查看日志。")
            return

        title = view.title() if isinstance(view, WEB_VIEWS) else ""
        url = view.url().toString() if isinstance(view, WEB_VIEWS) else ""

        if is_export:
            exp_mode = "scroll_translated" if mode == "export_translated" else "scroll_capture"
            self._launch_chapter_export_worker(
                mode=exp_mode,
                payload=(frames, deltas, scale_y, details),
                chapter_title=title + ("_译文版" if mode == "export_translated" else ""),
                source_url=url,
                cleanup_dir=cache,
                origin=view,
            )
            return

        self.status_message.emit(f"🧩 正在像素级无缝拼接 {len(frames)} 屏并智能切格，请稍候...")
        try:
            buffer = os.path.join(cache, "stitched.rgb")
            shape = stitch_scroll_frames_to_file(frames, buffer, scroll_deltas_px=deltas, dpr=scale_y)
            LOGGER.info("Scroll frames stitched; width=%d height=%d", shape[1], shape[0])
            with open(buffer, "rb") as rgb, mmap.mmap(rgb.fileno(), 0, access=mmap.ACCESS_READ) as mapped:
                stitched = np.ndarray(shape, dtype=np.uint8, buffer=mapped)
                try:
                    self._apply_scroll_slices(
                        stitched, sens, title,
                        auto_import=bool(self._scroll_opts.get("auto_import")) and not self._slice_has_missing_images
                        and reason in ("page_bottom", "manual_stop", "screen_limit"),
                    )
                finally:
                    del stitched
        except zlib.error:
            LOGGER.exception("Scroll slice could not load a portable component; frames=%d", len(frames))
            QMessageBox.critical(self, "滚屏切图失败", "便携版组件读取失败。请完全退出漫创工坊，再重新打开后重试。")
        except Exception as exc:
            LOGGER.exception("Scroll slice failed; frames=%d", len(frames))
            QMessageBox.critical(self, "滚屏切图失败", f"切图未完成：{exc}\n详情见右下角「日志」。")
        finally:
            shutil.rmtree(cache, ignore_errors=True)

    # ---------- Mode 4: One-Click Save Whole Chapter (Plan A: Raw Ordered + AI Reading Sheets) ----------
    def _load_export_dir(self):
        if os.path.isfile(self._export_cfg_file):
            try:
                with open(self._export_cfg_file, "r", encoding="utf-8") as f:
                    d = (json.load(f) or {}).get("export_dir", "").strip()
                if d:
                    return d
            except Exception:
                pass
        return DEFAULT_EXPORT_DIR

    def _save_export_dir(self, path):
        self._export_dir = (path or DEFAULT_EXPORT_DIR).strip() or DEFAULT_EXPORT_DIR
        try:
            with open(self._export_cfg_file, "w", encoding="utf-8") as f:
                json.dump({"export_dir": self._export_dir}, f, ensure_ascii=False, indent=2)
        except Exception:
            pass
        self._refresh_save_chapter_tooltip()

    def _refresh_save_chapter_tooltip(self):
        self.btn_save_chapter.setToolTip(
            f"自动加载并保存整话（F6 / Ctrl+Shift+S）\n"
            f"右键选择保存方式或目录\n{self._export_dir}"
        )

    def _open_save_chapter_menu(self, pos):
        menu = QMenu(self)
        act_fast = menu.addAction("仅存原图")
        act_scroll = menu.addAction("📸 自动滚屏存整话（全自动滑到底，防保存站通用）")
        act_trans = menu.addAction("🌐 滚屏存整话（保留看翻中文译文气泡）")
        menu.addSeparator()
        act_dir = menu.addAction(f"📁 更换保存目录（当前：{self._export_dir}）")
        act_open = menu.addAction("📂 打开当前保存目录")
        chosen = menu.exec(self.btn_save_chapter.mapToGlobal(pos))
        if chosen == act_fast:
            self.start_save_chapter(force_mode="fast")
        elif chosen == act_scroll:
            self.start_save_chapter(force_mode="scroll")
        elif chosen == act_trans:
            self.start_save_chapter(force_mode="scroll_translated")
        elif chosen == act_dir:
            self._choose_export_dir()
        elif chosen == act_open:
            self._open_export_dir()

    def _choose_export_dir(self):
        start = self._export_dir if os.path.isdir(self._export_dir) else os.path.dirname(self._export_dir)
        chosen = QFileDialog.getExistingDirectory(self, "选择「存整话」默认保存目录", start or "")
        if chosen:
            self._save_export_dir(chosen)
            self.status_message.emit(f"📁 「存整话」默认保存目录已切换为：{self._export_dir}")

    def _open_export_dir(self, path=None):
        target = path or self._export_dir
        os.makedirs(target, exist_ok=True)
        try:
            os.startfile(target)
        except Exception:
            subprocess.Popen(["explorer", target])

    def start_save_chapter(self, force_mode="auto"):
        """一键保存整话（方案 A：01_原图 有序高清图 + 02_AI读图页 3栏清晰拼图）。"""
        if self._ch_export_busy or (self._ch_export_worker and self._ch_export_worker.isRunning()):
            self.status_message.emit("⏳ 正在后台打包整话图片，请稍候几秒...")
            return
        if self._scroll_active:
            self._finish_auto_scroll(cancelled=False)
            return
        if self._kf_chap_active:
            QMessageBox.information(self, "提示", "请先等待「🚀 译整话」完成或点击停止后再保存整话。")
            return
        if self._kanfan_busy:
            self.status_message.emit("请等待当前翻译完成。")
            return

        w = self.tabs.currentWidget()
        if isinstance(w, _LocalComicTab):
            paths = list(getattr(w, "image_paths", []) or [])
            if not paths:
                QMessageBox.warning(self, "提示", "当前本地漫画标签页没有可导出的图片")
                return
            tab_title = self.tabs.tabText(self.tabs.currentIndex()) or "本地漫画"
            self._launch_chapter_export_worker(
                mode="local_images",
                payload=paths,
                chapter_title=tab_title,
                source_url="local",
                origin=w,
            )
            return

        if not isinstance(w, WEB_VIEWS):
            QMessageBox.information(self, "提示", "请先打开要保存的漫画网页或本地漫画标签页")
            return

        if force_mode in ("scroll", "scroll_translated"):
            self._start_scroll_save_chapter(w, keep_translation=(force_mode == "scroll_translated"))
            return

        cached = self._cached_translation(w)
        if force_mode == "auto" and cached:
            box = QMessageBox(self)
            box.setWindowTitle("存整话")
            box.setText("本章已有译文。请选择要保存的版本。")
            translated = box.addButton("原图与译文", QMessageBox.ButtonRole.AcceptRole)
            original = box.addButton("仅原图", QMessageBox.ButtonRole.ActionRole)
            box.addButton("取消", QMessageBox.ButtonRole.RejectRole)
            box.exec()
            choice = box.clickedButton()
            if self.tabs.currentWidget() is not w or self._cached_translation(w) is not cached:
                return
            if choice is translated:
                self._export_chapter_translation(cached)
                return
            if choice is not original:
                return

        if not w._workspace_loaded:
            self.status_message.emit("请在章节加载完成后重试。")
            return
        self._start_raw_chapter_save(w)

    def _start_raw_chapter_save(self, view):
        self._ch_export_busy = True
        self.btn_save_chapter.setEnabled(False)
        self.btn_kanfan_export_ai.setEnabled(False)
        self.btn_save_chapter.setText(" 加载中")
        self._start_chapter_preload(view, None, lambda result: self._save_inspected_chapter(view, result))

    @staticmethod
    def _chapter_connection(view):
        if isinstance(view, ChromeView):
            return view.chapter_resource_context()
        return None

    def _restore_chapter_scroll(self, view, y, callback=None):
        anchor = _JS_KANFAN_ANCHOR.rstrip().removesuffix(";")
        script = f"(() => ({_JS_SCROLL_BY})({float(y)} - {anchor}.scrollTop))();"
        if callback is None:
            view.page().runJavaScript(script)
        else:
            view.page().runJavaScript(script, callback)

    def _start_chapter_preload(self, view, meta, callback, *, copy_pixels=False, restore_y=None):
        task = self._chapter_preload = {
            "view": view, "url": view.url().toString(), "callback": callback,
            "copy_pixels": copy_pixels, "restore_y": restore_y, "steps": 0, "waited": 0,
            "bottom_checked": False, "deadline": time.monotonic() + 120,
        }

        def inspected(info):
            if self._chapter_preload is not task:
                return
            if not isinstance(info, dict) or info.get("vh", 0) <= 0:
                self._complete_chapter_preload(task, None)
                return
            task["meta"] = info
            if restore_y is None:
                task["restore_y"] = info["scrollTop"]
            self.status_message.emit("正在加载整话图片")
            view.page().runJavaScript(_JS_SCROLL_TOP, lambda _: self._schedule_preload(task, 90))

        if meta is None:
            view.page().runJavaScript(_JS_INSPECT_PAGE, inspected)
        else:
            inspected(meta)

    def _schedule_preload(self, task, delay):
        QTimer.singleShot(delay, lambda: self._preload_chapter_step(task))

    def _preload_chapter_step(self, task):
        if self._chapter_preload is not task:
            return
        if task["steps"] >= 500 or time.monotonic() >= task["deadline"]:
            self._complete_chapter_preload(task, {"limit": True})
            return
        view = task["view"]
        meta = task["meta"]
        top, bottom = meta["safeTop"], meta["safeBottom"]
        bounds = meta["captureBounds"]
        top, bottom = max(top, bounds["top"]), min(bottom, bounds["bottom"])
        step = max(1, round((bottom - top) * 0.8))

        def scrolled(info):
            if self._chapter_preload is not task:
                return
            if not isinstance(info, dict):
                self._complete_chapter_preload(task, None)
                return
            if info["delta"] > 2 or not task["bottom_checked"]:
                task["steps"] += 1
                task["bottom_checked"] = info["delta"] <= 2
                self._schedule_preload(task, 240 if task["bottom_checked"] else 90)
                return
            if not info["atBottom"]:
                self._complete_chapter_preload(task, None)
                return
            copy_pixels = "true" if task["copy_pixels"] else "false"
            # Re-measure the comic column after lazy images have acquired their final sizes.
            script = (f"(() => {{const m={_JS_INSPECT_PAGE.rstrip().removesuffix(';')};"
                      f" return ({_JS_CHAPTER_IMAGES})(m.colLeft,m.colRight,m.hasCol,{copy_pixels});}})();")
            view.page().runJavaScript(script, lambda result: self._complete_chapter_preload(task, result))

        def images_checked(info):
            if self._chapter_preload is not task:
                return
            if isinstance(info, dict) and info.get("pending") and task["waited"] < 1620:
                task["waited"] += 180
                self._schedule_preload(task, 180)
                return
            task["waited"] = 0
            view.page().runJavaScript(f"({_JS_SCROLL_BY})({step});", scrolled)

        view.page().runJavaScript(f"({_JS_CHECK_IMAGES})({top}, {bottom});", images_checked)

    def _complete_chapter_preload(self, task, result):
        if self._chapter_preload is not task:
            return

        def restored(_=None):
            if self._chapter_preload is task:
                self._chapter_preload = None
                task["callback"](result if isinstance(result, dict) else None)

        if task["restore_y"] is not None:
            self._restore_chapter_scroll(task["view"], task["restore_y"], restored)
        else:
            restored()

    def _cancel_chapter_preload(self, *, restore=False):
        task, self._chapter_preload = self._chapter_preload, None
        if task is None:
            return
        view = task["view"]
        if (restore and task["restore_y"] is not None and not self._workspace_closed
                and not sip.isdeleted(view) and view.url().toString() == task["url"]):
            self._restore_chapter_scroll(view, task["restore_y"])
        if self._ch_export_busy:
            self._reset_chapter_export_ui()
            self.status_message.emit("已取消整话加载")

    def _save_inspected_chapter(self, w, result):
        if not self._ch_export_busy:
            return
        if not result or result.get("limit"):
            self._reset_chapter_export_ui()
            self.status_message.emit("未能完成章节预加载，请加载页面后重试，或使用滚屏保存。")
            return
        items = result["items"]
        if not items or result["pending"]:
            LOGGER.info("Chapter uses scroll capture; HTML image loading could not be confirmed")
            self._reset_chapter_export_ui()
            self._start_scroll_save_chapter(w)
            return
        tmp_dir = tempfile.mkdtemp(prefix="cs_ch_save_")
        if isinstance(w, ChromeView):
            self._launch_chapter_export_worker(
                mode="chrome_images", payload=(self._chapter_connection(w), [it["url"] for it in items]),
                chapter_title=w.title(), source_url=w.url().toString(), cleanup_dir=tmp_dir, fallback_view=w)
            return
        tmp_html = os.path.join(tmp_dir, "chapter.html")
        self._ch_export_busy = True
        self.btn_save_chapter.setEnabled(False)
        self.btn_save_chapter.setText(" 存图中")
        self._ch_save_ctx = {
            "view": w,
            "tmp_dir": tmp_dir,
            "tmp_html": tmp_html,
            "title": w.title() or "",
            "url": w.url().toString() or "",
            "handled": False,
            "expected_images": len(items),
        }
        self.status_message.emit("💾 正在极速提取当前整话高清原图（复刻 QQ 浏览器整页保存）...")
        self._ch_save_timeout.start(18000)
        try:
            w.page().save(tmp_html, QWebEngineDownloadRequest.SavePageFormat.CompleteHtmlSaveFormat)
        except Exception as e:
            LOGGER.exception("Chromium chapter page save failed")
            self._ch_save_timeout.stop()
            self._ch_save_ctx = None
            shutil.rmtree(tmp_dir, ignore_errors=True)
            self._reset_chapter_export_ui()
            self.status_message.emit(f"⚠️ 网页直出不可用（{e}），自动切换滚屏存整话...")
            self._start_scroll_save_chapter(w, keep_translation=False)

    def _on_profile_download_requested(self, dl):
        if not dl.isSavePageDownload():
            path, _ = QFileDialog.getSaveFileName(self, "保存下载文件", Path(dl.suggestedFileName()).name)
            if path:
                dest = Path(path)
                dl.setDownloadDirectory(str(dest.parent))
                dl.setDownloadFileName(dest.name)
                self._active_downloads.add(dl)
                dl.isFinishedChanged.connect(lambda: self._active_downloads.discard(dl) if dl.isFinished() else None)
                dl.accept()
            else:
                dl.cancel()
            return
        ctx = self._ch_save_ctx
        if not ctx or ctx.get("handled"):
            dl.cancel()
            return
        ctx["dl"] = dl

        def _on_done():
            if not self._ch_save_ctx or self._ch_save_ctx is not ctx or ctx.get("handled"):
                return
            if not dl.isFinished():
                return
            ctx["handled"] = True
            self._ch_save_timeout.stop()
            st = dl.state()
            self._ch_save_ctx = None
            if st == QWebEngineDownloadRequest.DownloadState.DownloadCompleted and os.path.isfile(ctx["tmp_html"]):
                self.status_message.emit("🧩 整页原图已抓取完毕，正在后台排序打包原图与 AI 读图页...")
                self._launch_chapter_export_worker(
                    mode="complete_html",
                    payload=ctx["tmp_html"],
                    chapter_title=ctx["title"],
                    source_url=ctx["url"],
                    cleanup_dir=ctx["tmp_dir"],
                    fallback_view=ctx["view"],
                    expected_images=ctx["expected_images"],
                )
            else:
                shutil.rmtree(ctx["tmp_dir"], ignore_errors=True)
                self._reset_chapter_export_ui()
                self.status_message.emit("⚡ 网页直出未完成，自动切换「滚屏存整话」...")
                self._start_scroll_save_chapter(ctx["view"], keep_translation=False)

        dl.isFinishedChanged.connect(_on_done)
        if dl.state() == QWebEngineDownloadRequest.DownloadState.DownloadRequested:
            dl.accept()
        if dl.isFinished():
            _on_done()

    def _cancel_chapter_html_save(self):
        ctx, self._ch_save_ctx = self._ch_save_ctx, None
        if ctx is None:
            return
        self._ch_save_timeout.stop()
        if ctx.get("dl") is not None and not ctx["dl"].isFinished():
            ctx["dl"].cancel()
        shutil.rmtree(ctx["tmp_dir"], ignore_errors=True)
        self._reset_chapter_export_ui()

    def _on_chapter_html_save_timeout(self):
        ctx = self._ch_save_ctx
        if not ctx or ctx.get("handled"):
            return
        ctx["handled"] = True
        self._ch_save_ctx = None
        if ctx.get("dl") is not None:
            ctx["dl"].cancel()
        shutil.rmtree(ctx["tmp_dir"], ignore_errors=True)
        self._reset_chapter_export_ui()
        LOGGER.warning("Chromium page save timed out; using scroll capture")
        self.status_message.emit("⚡ 网页直出超时，自动切换「滚屏存整话」...")
        self._start_scroll_save_chapter(ctx["view"], keep_translation=False)

    def _start_scroll_save_chapter(self, view, keep_translation=False):
        if not isinstance(view, WEB_VIEWS) or self.tabs.indexOf(view) < 0:
            self._reset_chapter_export_ui()
            return
        try:
            os.makedirs(self._export_dir, exist_ok=True)
            self._scroll_cache_dir = tempfile.mkdtemp(prefix=".scroll-cache-", dir=self._export_dir)
        except OSError as exc:
            LOGGER.exception("Could not create chapter screenshot cache")
            self._reset_chapter_export_ui()
            QMessageBox.warning(self, "无法保存整话", str(exc))
            return
        self._scroll_opts = {
            "from_top": True,
            "avoid_fixed": True,
            "delay_ms": 360,
            "sensitivity": "standard",
        }
        self._scroll_mode = "export_translated" if keep_translation else "export"
        self._scroll_view = view
        self._scroll_active = True
        self._scroll_frames = []
        self._scroll_deltas = []
        self._scroll_img_wait_ms = 0
        self._scroll_fit_attempts = 0
        self._scroll_original_zoom = view.zoomFactor()
        self._scroll_capture_details = {
            "page_percent": 0, "column_clipped": False, "screens_with_pending_images": 0,
        }
        self.btn_autoscroll.setEnabled(False)
        self.btn_save_chapter.setEnabled(False)
        self.btn_kanfan_export_ai.setEnabled(False)
        self.btn_snip.setEnabled(False)
        self.btn_snap.setEnabled(False)
        self.btn_stop_and_slice.setText("⏹ 停止并立即保存")
        self.scroll_banner.show()
        tag = "🌐 滚屏存整话（含译文）" if keep_translation else "💾 自动滚屏存整话"
        self.lbl_scroll_progress.setText(f"{tag}：正在分析页面滚动区...")
        self.status_message.emit(f"{tag}已启动：看到本章结束或出现评论区时可随时点「停止并立即保存」")

        if keep_translation:
            if self._kanfan_visible:
                view.page().runJavaScript(f"({_JS_KANFAN_SET_VISIBLE})(true);")
        else:
            view.page().runJavaScript(f"({_JS_KANFAN_SET_VISIBLE})(false);")

        self._inspect_scroll_capture(view)

    def _launch_chapter_export_worker(
        self,
        mode,
        payload,
        chapter_title,
        source_url="",
        cleanup_dir="",
        fallback_view=None,
        expected_images=0,
        origin=None,
    ):
        self._ch_export_busy = True
        self.btn_save_chapter.setEnabled(False)
        self.btn_kanfan_export_ai.setEnabled(False)
        self.btn_save_chapter.setText(" 打包中")
        worker = _ChapterExportWorker(
            mode=mode,
            payload=payload,
            output_root=self._export_dir,
            chapter_title=chapter_title,
            source_url=source_url,
            cleanup_dir=cleanup_dir,
            expected_images=expected_images,
        )
        self._ch_export_worker = worker
        origin = origin or fallback_view
        self._ch_export_origin = (origin, getattr(origin, "_chapter_document", None)) if origin is not None else None
        worker.finished_ok.connect(self._on_chapter_export_done)
        worker.need_scroll_fallback.connect(self._on_chapter_export_fallback)
        worker.failed.connect(self._on_chapter_export_failed)
        worker.start()

    def _reset_chapter_export_ui(self):
        self._ch_export_busy = False
        self._ch_export_origin = None
        self.btn_save_chapter.setText(" 存整话")
        self.btn_save_chapter.setEnabled(not self._scroll_active and not self._kf_chap_active)
        self.btn_kanfan_export_ai.setEnabled(not self._scroll_active and not self._kf_chap_active)

    def _export_origin_is_current(self):
        if self._workspace_closed:
            return False
        if self._ch_export_origin is None:
            return True
        view, document = self._ch_export_origin
        return self.tabs.currentWidget() is view and getattr(view, "_chapter_document", None) is document

    def _on_chapter_export_fallback(self, reason):
        if self.sender() is not self._ch_export_worker or self._workspace_closed:
            return
        view = self._ch_export_origin[0] if self._export_origin_is_current() and self._ch_export_origin else None
        self._reset_chapter_export_ui()
        if view is not None:
            self.status_message.emit(reason)
            self._start_scroll_save_chapter(view, keep_translation=False)

    def _on_chapter_export_done(self, res):
        if self.sender() is not self._ch_export_worker or self._workspace_closed:
            return
        current = self._export_origin_is_current()
        self._reset_chapter_export_ui()
        if not current:
            return
        chapter_dir = res.get("chapter_dir", "")
        raw_cnt = res.get("raw_count", 0)
        sheet_cnt = res.get("sheet_count", 0)
        mode_map = {
            "chrome_images": "Chrome 原图",
            "complete_html": "极速无损原图",
            "local_images": "本地原图整理",
            "scroll_capture": "滚屏无缝长图",
            "scroll_translated": "滚屏含译文版",
            "translated_ai": "原图与译文",
        }
        mode_cn = mode_map.get(res.get("mode", ""), "整话导出")
        capture = res.get("scroll_capture")
        partial = capture is not None and not capture["complete"]
        result_label = "已保存滚屏片段" if partial else "存整话完成"
        LOGGER.info("Chapter export completed; mode=%s images=%d sheets=%d",
                    res.get("mode"), raw_cnt, sheet_cnt)

        # 自动把保存好的章节路径写入剪贴板，直接 Ctrl+V 就能发给 AI 写文案！
        try:
            cb = QApplication.clipboard()
            if cb is not None and chapter_dir:
                cb.setText(chapter_dir)
        except Exception:
            pass

        self.status_message.emit(
            f"{result_label}（{mode_cn}）：{raw_cnt} 张图 + {sheet_cnt} 张AI读图页 | 路径已复制 → {chapter_dir}"
        )

        box = QMessageBox(self)
        box.setWindowTitle(f"💾 {result_label}")
        box.setIcon(QMessageBox.Icon.Information)
        if res.get("mode") == "translated_ai":
            box.setText(f"{raw_cnt} 张原图与译文图 · {sheet_cnt} 张 AI 读图页\n"
                        f"{res.get('bubble_count', 0)} 条中文台词\n\n"
                        f"路径已复制到剪贴板\n{chapter_dir}")
        else:
            incomplete = f"滚屏进度：{capture['page_percent']}%。请检查末尾与未加载的画面。\n\n" if partial else ""
            box.setText(
                f"{mode_cn} · {raw_cnt} 张图 · {sheet_cnt} 张 AI 读图页\n\n"
                f"{incomplete}路径已复制到剪贴板\n{chapter_dir}"
            )
        btn_open = box.addButton("📂 打开文件夹", QMessageBox.ButtonRole.ActionRole)
        box.addButton("确定", QMessageBox.ButtonRole.AcceptRole)
        box.exec()
        if box.clickedButton() == btn_open and chapter_dir:
            self._open_export_dir(chapter_dir)

    def _on_chapter_export_failed(self, err):
        if self.sender() is not self._ch_export_worker or self._workspace_closed:
            return
        current = self._export_origin_is_current()
        self._reset_chapter_export_ui()
        if not current:
            return
        self.status_message.emit(f"❌ 存整话失败：{err}")
        QMessageBox.warning(self, "存整话失败", f"未能保存当前整话：\n{err}")

    def cancel_active_capture_if_any(self):
        """按 ESC 时优先取消当前吸格、一键译整话或自动滚屏"""
        if self._kf_chap_active:
            self.stop_kanfan_chapter(return_to_start=True, finished=False)
            return True
        if self._chapter_preload:
            self._cancel_chapter_preload(restore=True)
            return True
        if self._scroll_active:
            self._finish_auto_scroll(cancelled=True)
            return True
        if self.snap_overlay.isVisible():
            self.snap_overlay.dismiss()
            return True
        if self.snip_overlay.isVisible():
            self.snip_overlay.dismiss()
            return True
        return False

    def has_running_task(self):
        if (self._scroll_active or self._ch_export_busy or self._kf_chap_active or self._kanfan_busy
                or self._active_downloads or (self.chrome and self.chrome.downloads)):
            return True
        return any(worker is not None and worker.isRunning() for worker in (
            self._ch_export_worker, self._kanfan_worker, self._kf_chap_batch_worker,
        ))

    # ---------- Internal Navigation Helpers ----------
    def _set_tab_title(self, view, title):
        idx = self.tabs.indexOf(view)
        if idx >= 0:
            short = (title or "新标签")[:14]
            self.tabs.setTabText(idx, short)
            self.tabs.setTabToolTip(idx, title)

    def _on_url_changed(self, view, qurl):
        if getattr(view, "_bili_retried_path", None) != qurl.path():
            view._bili_retried_path = None
        if isinstance(view, ChromeView) and _is_bili_manga(qurl):
            # 从搜索结果或重定向进入 B 漫，在 Chrome 事件回调结束后再切换视图。
            QTimer.singleShot(0, lambda: self._switch_bili_to_qt(view, qurl))
        if getattr(view, "_chapter_url", None) != qurl:
            view._chapter_url = QUrl(qurl)
            self._chapter_document_left(view)
        if self.tabs.currentWidget() is view:
            self.url_edit.setText(qurl.toString())

    def _switch_bili_to_qt(self, view, url):
        if self._workspace_closed or sip.isdeleted(view) or view.url() != url:
            return
        idx = self.tabs.indexOf(view)
        if idx < 0:
            return
        replacement = self.add_web_tab(switch=False, use_qt=True)
        replacement.setZoomFactor(view.zoomFactor())
        if view is self.tabs.currentWidget():
            self.tabs.setCurrentWidget(replacement)
        self._close_tab(idx)
        self.tabs.tabBar().moveTab(self.tabs.indexOf(replacement), idx)
        replacement.setUrl(url)

    def _chapter_document_left(self, view):
        view._chapter_document = object()
        if self._translated_chapter and self._translated_chapter["view"] is view:
            self._translated_chapter = None
        self._cancel_chapter_view_tasks(view, restore=False)

    def _cancel_chapter_view_tasks(self, view, *, restore):
        if self._kf_chap_job and self._kf_chap_job["view"] is view:
            self.stop_kanfan_chapter(return_to_start=restore, finished=False)
        if self._chapter_preload and self._chapter_preload["view"] is view:
            self._cancel_chapter_preload(restore=restore)
        if self._ch_save_ctx and self._ch_save_ctx["view"] is view:
            self._cancel_chapter_html_save()
        if self._scroll_view is view and self._scroll_mode in ("export", "export_translated"):
            self._finish_auto_scroll(cancelled=True)

    def _on_tab_changed(self, idx):
        w = self.tabs.widget(idx)
        previous = getattr(self, "_previous_chapter_tab", None)
        self._previous_chapter_tab = w
        if previous is not None and previous is not w:
            self._cancel_chapter_view_tasks(previous, restore=True)
        if isinstance(w, WEB_VIEWS):
            self.url_edit.setText(w.url().toString())
            self.lbl_zoom.setText(f"{int(round(w.zoomFactor() * 100))}%")
        elif isinstance(w, _LocalComicTab):
            self.url_edit.setText("[本地漫画阅读]")
            self.lbl_zoom.setText(f"{int(round(w.zoom * 100))}%")

    def _close_tab(self, idx):
        if self.tabs.count() <= 1:
            return
        w = self.tabs.widget(idx)
        if w is self._scroll_view:
            self._finish_auto_scroll(cancelled=True)
        self._chapter_document_left(w)
        self._dispose_tab(idx)

    def _navigate_from_bar(self):
        raw = self.url_edit.text().strip()
        if not raw or raw.startswith("["):
            return
        if not raw.startswith(("http://", "https://")):
            raw = "https://" + raw
        self.open_url_in_current_or_new(raw)

    def _go_back(self):
        w = self.tabs.currentWidget()
        if isinstance(w, WEB_VIEWS):
            w.back()

    def _go_fwd(self):
        w = self.tabs.currentWidget()
        if isinstance(w, WEB_VIEWS):
            w.forward()

    def _reload(self):
        w = self.tabs.currentWidget()
        if isinstance(w, WEB_VIEWS):
            w.reload()
        elif isinstance(w, _LocalComicTab):
            current = self.tabs.currentIndex()
            record = w.snapshot_position(self.project_dir)
            files = list(w.image_paths)
            self._dispose_tab(current)
            tab = self._add_local_files(files)
            self.tabs.tabBar().moveTab(self.tabs.indexOf(tab), current)
            tab.restore_position(record)

    def _adjust_zoom(self, delta):
        w = self.tabs.currentWidget()
        if isinstance(w, WEB_VIEWS):
            zf = max(0.3, min(2.5, w.zoomFactor() + delta))
            w.setZoomFactor(zf)
            self.lbl_zoom.setText(f"{int(round(zf * 100))}%")
        elif isinstance(w, _LocalComicTab):
            w.set_zoom(w.zoom + delta)
            self.lbl_zoom.setText(f"{int(round(w.zoom * 100))}%")
