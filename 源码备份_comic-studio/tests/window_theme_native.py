"""Observe only modal Windows dialogs owned by the disposable test process."""
import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import threading
import time


def observe_dialog(title, call, screenshot, pid=None):
    from PIL import ImageGrab
    api=ctypes.windll.user32
    callback_type=ctypes.WINFUNCTYPE(wintypes.BOOL,wintypes.HWND,wintypes.LPARAM)
    process_id=pid or os.getpid()
    result={}
    def observe():
        deadline=time.monotonic()+12
        while time.monotonic()<deadline:
            hwnds=[]
            @callback_type
            def collect(hwnd,_):
                owner=wintypes.DWORD()
                api.GetWindowThreadProcessId(hwnd,ctypes.byref(owner))
                if owner.value!=process_id or not api.IsWindowVisible(hwnd): return True
                cls=ctypes.create_unicode_buffer(128)
                api.GetClassNameW(hwnd,cls,len(cls))
                caption=ctypes.create_unicode_buffer(512)
                api.GetWindowTextW(hwnd,caption,len(caption))
                if cls.value=="#32770" and caption.value==title: hwnds.append(hwnd)
                return True
            api.EnumWindows(collect,0)
            if not hwnds:
                time.sleep(.04)
                continue
            hwnd=hwnds[0]
            try:
                time.sleep(.25)
                rect=wintypes.RECT()
                api.GetWindowRect(hwnd,ctypes.byref(rect))
                # File lists can include Windows recent locations. Save just this window's title.
                pic=ImageGrab.grab(bbox=(rect.left+8,rect.top+4,rect.right-6,rect.top+32),all_screens=True)
                pic.save(screenshot)
                result.update(title=title,win32_class="#32770",pid=process_id,
                              dimensions=[rect.right-rect.left,rect.bottom-rect.top],screenshot=Path(screenshot).name)
            finally:
                api.PostMessageW(hwnd,0x0010,0,0)  # WM_CLOSE to this exact process and caption.
            return
        result.update(error="未观察到匹配的 Windows 标题与窗口类",title=title)
    worker=threading.Thread(target=observe,daemon=True)
    worker.start()
    call()
    worker.join(13)
    return result
