#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
c3b_gui.py — Cocos2d-x C3B 模型壓縮工具 圖形介面

純 Python 標準庫 (tkinter),雙擊「啟動C3B壓縮工具.bat」即可使用。
壓縮核心邏輯在 c3b_tool.py,本檔只負責 UI 與批次流程。
"""

import collections
import gzip
import math
import os
import queue
import subprocess
import sys
import threading
import traceback

import tkinter as tk
from tkinter import ttk, filedialog, messagebox

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from c3b_tool import (
    parse_c3b, serialize_c3b, reduce_animation, quantize_floats, quantize_tuple,
    quat_normalize, strip_attributes, verify_animation, human, write_atomic,
    nonfinite_anim_keys,
    Animation, NodeAnim, TYPE_MESHSKIN, TYPE_NAMES, BLEND_ATTRS,
)

APP_TITLE = "C3B Compress — Cocos2d-x 模型壓縮工具"

# ---- 配色 ----
BG = "#eef1f5"          # 視窗底
PANEL = "#ffffff"       # 面板
HEADER_BG = "#1e293b"   # 頂部深色
ACCENT = "#2563eb"      # 主色
ACCENT_DK = "#1d4ed8"
TXT = "#1f2937"
MUTED = "#64748b"
OK_GREEN = "#16a34a"
ERR_RED = "#dc2626"
RUN_BLUE = "#2563eb"

FONT = "Microsoft JhengHei UI"
MONO = "Consolas"


# ================================================================ 壓縮核心
# 與 c3b_tool.py 的 CLI 行為一致,但回傳結構化結果,方便 UI 顯示與測試。

def compress_file(path, opt):
    """opt: dict(anim, rot_tol, trans_tol, scale_tol, quantize, strip:list,
                 gzip, keep_plain, verify, out_mode('suffix'|'inplace'|'dir'), out_dir)
    回傳 dict(ok, logs, orig_size, final_size, outputs=[(path,size)])"""
    logs = []
    orig = open(path, "rb").read()
    c = parse_c3b(orig)
    logs.append("版本 %d.%d,%s,%d sections" % (c.version[0], c.version[1],
                                                 human(len(orig)), len(c.refs)))

    bad = nonfinite_anim_keys(c)
    if bad:
        logs.append("[警告] 來源動畫含 %d 個 NaN/Inf 關鍵幀(骨頭:%s)"
                    ",這是 fbx-conv 匯出時就損壞的資料,建議檢查原始 FBX"
                    % (sum(bad.values()), ", ".join(sorted(bad)[:5])
                       + ("…" if len(bad) > 5 else "")))

    # 1) 移除頂點屬性
    if opt.get("strip"):
        has_skin = any(r.type == TYPE_MESHSKIN for r in c.refs)
        for meshes in c.meshes.values():
            for m in meshes:
                for rn in strip_attributes(m, opt["strip"]):
                    if has_skin and any(b in rn.upper() for b in BLEND_ATTRS):
                        logs.append("[警告] 移除了 %s 但檔案含 MESHSKIN,蒙皮會失效!" % rn)
                    else:
                        logs.append("移除頂點屬性 %s" % rn)

    # 2) 動畫關鍵幀精簡
    originals = {}
    if opt.get("anim"):
        if opt.get("verify"):
            for i, anims in c.anims.items():
                for anim in anims:
                    snap = Animation(anim.id, anim.total_time)
                    for n in anim.nodes:
                        sn = NodeAnim(n.bone)
                        sn.rot, sn.scale, sn.trans = list(n.rot), list(n.scale), list(n.trans)
                        snap.nodes.append(sn)
                    originals[(i, anim.id)] = snap
        rot_tol_rad = math.radians(opt["rot_tol"])
        tb = ta = 0
        for anims in c.anims.values():
            for anim in anims:
                b, a = reduce_animation(anim, c, rot_tol_rad,
                                        opt["trans_tol"], opt["scale_tol"])
                tb += b
                ta += a
        if tb:
            logs.append("關鍵幀 %d → %d (-%.1f%%)" % (tb, ta, 100.0 * (tb - ta) / tb))
        else:
            logs.append("檔案不含骨骼動畫,略過減幀")

    # 3) 浮點量化
    if opt.get("quantize"):
        bits = opt["quantize"]
        for meshes in c.meshes.values():
            for m in meshes:
                m.vertices = quantize_floats(m.vertices, bits)
        for anims in c.anims.values():
            for anim in anims:
                for n in anim.nodes:
                    n.rot = [(t, quat_normalize(quantize_tuple(v, bits))) for t, v in n.rot]
                    n.scale = [(t, quantize_tuple(v, bits)) for t, v in n.scale]
                    n.trans = [(t, quantize_tuple(v, bits)) for t, v in n.trans]
        logs.append("浮點量化:保留 %d bits 尾數" % bits)

    out_data = serialize_c3b(c)

    # 4) 驗證
    reparsed = parse_c3b(out_data)
    if originals:
        worst = (0.0, 0.0, 0.0)
        for i, anims in reparsed.anims.items():
            for anim in anims:
                key = (i, anim.id)
                if key in originals:
                    r, t, s = verify_animation(originals[key], anim)
                    worst = (max(worst[0], r), max(worst[1], t), max(worst[2], s))
        logs.append("驗證最大誤差:旋轉 %.4f° / 位移 %.6f / 縮放 %.6f" % worst)

    # 5) 輸出
    if opt["out_mode"] == "inplace":
        out_path = path
    elif opt["out_mode"] == "dir":
        os.makedirs(opt["out_dir"], exist_ok=True)
        out_path = os.path.join(opt["out_dir"], os.path.basename(path))
    else:
        root, ext = os.path.splitext(path)
        out_path = root + ".opt" + ext

    outputs = []
    if opt.get("gzip"):
        gz = gzip.compress(out_data, compresslevel=9, mtime=0)
        write_atomic(out_path + ".gz", gz)
        outputs.append((out_path + ".gz", len(gz)))
        if opt.get("keep_plain"):
            write_atomic(out_path, out_data)
            outputs.append((out_path, len(out_data)))
    else:
        write_atomic(out_path, out_data)
        outputs.append((out_path, len(out_data)))

    for p, size in outputs:
        logs.append("輸出 %s(%s,%.1f%%)" % (os.path.basename(p), human(size),
                                              100.0 * size / len(orig)))
    return {"ok": True, "logs": logs, "orig_size": len(orig),
            "final_size": outputs[0][1], "outputs": outputs}


def _mp_compress(path, opt):
    """單檔壓縮的子處理程序進入點:把例外轉成可序列化的結果,方便跨程序回傳。"""
    try:
        return compress_file(path, opt)
    except Exception:
        err = traceback.format_exc(limit=2).strip().splitlines()[-1]
        return {"ok": False, "error": err}


def build_info_text(path):
    data = open(path, "rb").read()
    lines = []
    if data[:2] == b"\x1f\x8b":
        data = gzip.decompress(data)
        lines.append("(gzip 壓縮檔,已解壓分析)")
    c = parse_c3b(data)
    lines += ["檔案:%s" % path,
              "大小:%s" % human(len(data)),
              "版本:%d.%d" % c.version,
              "",
              "%-4s %-18s %-28s %10s" % ("idx", "type", "id", "size")]
    for i in c.file_order:
        ref = c.refs[i]
        lines.append("%-4d %-18s %-28s %10s" % (
            i, TYPE_NAMES.get(ref.type, str(ref.type)), ref.id[:28],
            human(len(c.raw_sections[i]))))
    for i, meshes in c.meshes.items():
        for mi, m in enumerate(meshes):
            n_verts = len(m.vertices) // m.stride() if m.stride() else 0
            lines += ["", "[Mesh %d-%d] %d 頂點,stride %d floats" % (i, mi, n_verts, m.stride())]
            lines.append("  屬性:" + ", ".join(
                "%s(%d)" % (a.name.replace("VERTEX_ATTRIB_", ""), a.size) for a in m.attribs))
            for p in m.parts:
                lines.append("  part '%s':%d indices" % (p.id, len(p.indices)))
    for anims in c.anims.values():
        for anim in anims:
            lines += ["", "[動畫] '%s' 長度 %.2fs,%d 骨骼,%d 關鍵幀" % (
                anim.id, anim.total_time, len(anim.nodes), anim.keyframe_count())]
    return "\n".join(lines)


# ====================================================== Windows 拖放支援
# 純標準庫實作:透過 Win32 WM_DROPFILES,把視窗(含所有子元件)註冊為拖放目標。
# 非 Windows 平台或掛載失敗時自動停用,不影響其他功能。

def enable_windows_drop(root, on_drop):
    """root: tk.Tk,on_drop(paths:list[str]) 會在 Tk 主執行緒被呼叫。回傳是否成功。

    作法:對視窗(含所有 Tk 子視窗)呼叫 DragAcceptFiles,再以傳統
    SetWindowLongPtr 子類別化攔截 WM_DROPFILES,其餘訊息用 CallWindowProc
    交還原本的視窗程序。"""
    if sys.platform != "win32":
        return False
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        shell32 = ctypes.windll.shell32

        WM_DROPFILES = 0x0233
        GWL_WNDPROC = -4
        LRESULT = ctypes.c_ssize_t
        WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT,
                                     wintypes.WPARAM, wintypes.LPARAM)

        user32.GetParent.restype = wintypes.HWND
        user32.GetParent.argtypes = (wintypes.HWND,)
        user32.CallWindowProcW.restype = LRESULT
        user32.CallWindowProcW.argtypes = (ctypes.c_void_p, wintypes.HWND,
                                           wintypes.UINT, wintypes.WPARAM,
                                           wintypes.LPARAM)
        shell32.DragAcceptFiles.argtypes = (wintypes.HWND, wintypes.BOOL)
        shell32.DragQueryFileW.argtypes = (wintypes.HANDLE, wintypes.UINT,
                                           wintypes.LPWSTR, wintypes.UINT)
        shell32.DragQueryFileW.restype = wintypes.UINT
        shell32.DragFinish.argtypes = (wintypes.HANDLE,)

        if ctypes.sizeof(ctypes.c_void_p) == 8:
            set_wndproc = user32.SetWindowLongPtrW
        else:
            set_wndproc = user32.SetWindowLongW
        set_wndproc.restype = ctypes.c_void_p
        set_wndproc.argtypes = (wintypes.HWND, ctypes.c_int, WNDPROC)

        old_procs = {}  # hwnd -> 原本的 wndproc 指標

        # wndproc callback 執行當下,Tk 的 mainloop 正停在 Tcl_DoOneEvent 且已
        # 釋放 GIL;此時從 callback 呼叫任何 tkinter/Tcl API(如 after_idle)
        # 會讓 _tkinter 再巢狀切換 GIL 狀態,直接 fastfail 0xC0000409 閃退。
        # 所以這裡只做純 Python 的 append,由主迴圈的 after 輪詢取件。
        pending = collections.deque()

        def _handle(hwnd, msg, wparam, lparam):
            if msg == WM_DROPFILES:
                hdrop = wintypes.HANDLE(wparam)
                n = shell32.DragQueryFileW(hdrop, 0xFFFFFFFF, None, 0)
                paths = []
                for i in range(n):
                    ln = shell32.DragQueryFileW(hdrop, i, None, 0)
                    buf = ctypes.create_unicode_buffer(ln + 1)
                    shell32.DragQueryFileW(hdrop, i, buf, ln + 1)
                    paths.append(buf.value)
                shell32.DragFinish(hdrop)
                if paths:
                    pending.append(paths)
                return 0
            return user32.CallWindowProcW(old_procs[hwnd], hwnd, msg,
                                          wparam, lparam)

        proc = WNDPROC(_handle)
        # 保留引用,避免 callback 被 GC 後留下懸空指標(累加,不可覆寫:
        # 若重複掛鉤,舊 proc 仍在 wndproc 鏈上,被回收會直接當機)
        if not hasattr(root, "_drop_proc_refs"):
            root._drop_proc_refs = []
        root._drop_proc_refs.append(proc)

        # Tk 在 Windows 上每個 widget 都是獨立子視窗,全部掛上才能整窗拖放
        top = user32.GetParent(root.winfo_id())
        hwnds = {top, root.winfo_id()}
        WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        user32.EnumChildWindows.argtypes = (wintypes.HWND, WNDENUMPROC, wintypes.LPARAM)

        def _collect(h, _l):
            hwnds.add(h)
            return True
        enum_cb = WNDENUMPROC(_collect)
        user32.EnumChildWindows(top, enum_cb, 0)

        # 若程式以系統管理員執行,預設會擋掉一般權限來源的拖放訊息,這裡放行
        try:
            user32.ChangeWindowMessageFilterEx.argtypes = (
                wintypes.HWND, wintypes.UINT, wintypes.DWORD, ctypes.c_void_p)
            for h in hwnds:
                if not h:
                    continue
                for m in (WM_DROPFILES, 0x0049, 0x004A):
                    user32.ChangeWindowMessageFilterEx(h, m, 1, None)
        except Exception:
            pass

        for h in hwnds:
            if not h:
                continue
            shell32.DragAcceptFiles(h, True)
            old = set_wndproc(h, GWL_WNDPROC, proc)
            if old:
                old_procs[h] = old

        def _drain():
            while pending:
                on_drop(pending.popleft())
            root.after(120, _drain)

        if old_procs:
            root.after(120, _drain)
        return bool(old_procs)
    except Exception:
        return False


# ================================================================== UI

class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title(APP_TITLE)
        self.geometry("1120x700")
        self.minsize(960, 600)
        self.configure(bg=BG)

        self._files = {}          # tree iid -> path
        self._meta = {}           # tree iid -> dict(size, out, ratio, status) 供排序用
        self._sort = None         # (欄位, 是否遞減) or None
        self._queue = queue.Queue()
        self._running = False
        self._cancel = threading.Event()
        self._last_out_dir = None

        self._build_style()
        self._build_ui()
        self.after(100, self._poll)
        self.after(200, self._setup_dnd)

    # ---------------------------------------------------------- style
    def _build_style(self):
        s = ttk.Style(self)
        s.theme_use("clam")
        s.configure(".", font=(FONT, 10), background=BG, foreground=TXT)
        s.configure("TFrame", background=BG)
        s.configure("Panel.TFrame", background=PANEL, relief="flat")
        s.configure("Header.TFrame", background=HEADER_BG)
        s.configure("Title.TLabel", background=HEADER_BG, foreground="#ffffff",
                    font=(FONT, 16, "bold"))
        s.configure("Sub.TLabel", background=HEADER_BG, foreground="#94a3b8", font=(FONT, 10))
        s.configure("P.TLabel", background=PANEL, foreground=TXT)
        s.configure("PM.TLabel", background=PANEL, foreground=MUTED, font=(FONT, 9))
        s.configure("Muted.TLabel", background=BG, foreground=MUTED)
        s.configure("TLabelframe", background=PANEL, bordercolor="#dbe1ea",
                    relief="solid", borderwidth=1)
        s.configure("TLabelframe.Label", background=PANEL, foreground="#334155",
                    font=(FONT, 10, "bold"))
        s.configure("P.TCheckbutton", background=PANEL, foreground=TXT)
        s.map("P.TCheckbutton", background=[("active", PANEL)])
        s.configure("P.TRadiobutton", background=PANEL, foreground=TXT)
        s.map("P.TRadiobutton", background=[("active", PANEL)])
        s.configure("TButton", padding=(10, 5))
        s.configure("Accent.TButton", background=ACCENT, foreground="#ffffff",
                    font=(FONT, 11, "bold"), padding=(14, 9), borderwidth=0)
        s.map("Accent.TButton",
              background=[("active", ACCENT_DK), ("disabled", "#93b4f5")],
              foreground=[("disabled", "#e5e7eb")])
        s.configure("Stop.TButton", background=ERR_RED, foreground="#ffffff",
                    font=(FONT, 10, "bold"), padding=(10, 7), borderwidth=0)
        s.map("Stop.TButton", background=[("active", "#b91c1c")])
        s.configure("Treeview", background=PANEL, fieldbackground=PANEL,
                    rowheight=26, font=(FONT, 10), borderwidth=0)
        s.configure("Treeview.Heading", font=(FONT, 10, "bold"),
                    background="#f1f5f9", foreground="#334155", relief="flat")
        s.map("Treeview", background=[("selected", "#dbeafe")],
              foreground=[("selected", TXT)])
        s.configure("TSpinbox", arrowsize=12)
        s.configure("Horizontal.TProgressbar", troughcolor="#e2e8f0",
                    background=ACCENT, borderwidth=0, thickness=8)

    # ------------------------------------------------------------- ui
    def _build_ui(self):
        # ---- header ----
        header = ttk.Frame(self, style="Header.TFrame")
        header.pack(fill="x")
        hin = ttk.Frame(header, style="Header.TFrame")
        hin.pack(fill="x", padx=18, pady=12)
        ttk.Label(hin, text="C3B Compress", style="Title.TLabel").pack(anchor="w")
        ttk.Label(hin, text="Cocos2d-x 3D 模型壓縮工具 — 關鍵幀精簡 · 浮點量化 · 屬性移除 · gzip"
                            " ｜ 可直接拖曳檔案或資料夾進視窗",
                  style="Sub.TLabel").pack(anchor="w")

        body = ttk.Frame(self)
        body.pack(fill="both", expand=True, padx=12, pady=10)

        # ---- 右側:選項面板(設定區可捲動,底部按鈕固定)----
        right = ttk.Frame(body, style="Panel.TFrame")
        right.pack(side="right", fill="y", padx=(10, 0))
        right.configure(width=336)
        right.pack_propagate(False)
        self._opt_root = right
        self._build_options(right)
        self.bind_all("<MouseWheel>", self._on_panel_wheel, add="+")

        # ---- 左側 ----
        left = ttk.Frame(body)
        left.pack(side="left", fill="both", expand=True)

        # 工具列
        bar = ttk.Frame(left)
        bar.pack(fill="x", pady=(0, 6))
        ttk.Button(bar, text="＋ 加入檔案", command=self.add_files).pack(side="left")
        ttk.Button(bar, text="＋ 加入資料夾", command=self.add_folder).pack(side="left", padx=(6, 0))
        ttk.Button(bar, text="檔案資訊", command=self.show_info).pack(side="left", padx=(6, 0))
        ttk.Button(bar, text="移除選取", command=self.remove_selected).pack(side="left", padx=(6, 0))
        ttk.Button(bar, text="清空", command=self.clear_all).pack(side="left", padx=(6, 0))
        self.count_lbl = ttk.Label(bar, text="0 個檔案", style="Muted.TLabel")
        self.count_lbl.pack(side="right")

        # 檔案清單(點欄位標題可排序)
        cols = ("dir", "size", "status", "out", "ratio")
        wrap = ttk.Frame(left, style="Panel.TFrame")
        wrap.pack(fill="both", expand=True)
        self.tree = ttk.Treeview(wrap, columns=cols, show="tree headings", selectmode="extended")
        self._headings = {"#0": "檔案", "dir": "位置", "size": "原始大小",
                          "status": "狀態", "out": "輸出大小", "ratio": "壓縮率"}
        anchors = {"#0": "w", "dir": "w", "size": "e", "status": "center",
                   "out": "e", "ratio": "e"}
        for cid, txt in self._headings.items():
            self.tree.heading(cid, text=txt, anchor=anchors[cid],
                              command=lambda c=cid: self._sort_by(c))
        self.tree.column("#0", width=260, anchor="w")
        self.tree.column("dir", width=250, anchor="w")
        self.tree.column("size", width=90, anchor="e", stretch=False)
        self.tree.column("status", width=90, anchor="center", stretch=False)
        self.tree.column("out", width=90, anchor="e", stretch=False)
        self.tree.column("ratio", width=80, anchor="e", stretch=False)
        vsb = ttk.Scrollbar(wrap, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=vsb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        vsb.pack(side="right", fill="y")
        self.tree.tag_configure("done", foreground=OK_GREEN)
        self.tree.tag_configure("fail", foreground=ERR_RED)
        self.tree.tag_configure("run", foreground=RUN_BLUE)
        self.tree.bind("<Double-1>", lambda e: self.show_info())
        self.tree.bind("<Delete>", lambda e: self.remove_selected())
        self.tree.bind("<Control-a>", self._select_all)

        # 清單為空時的拖放提示(蓋在 Treeview 上,加入檔案後隱藏)
        self.hint = tk.Canvas(self.tree, bg=PANEL, highlightthickness=0,
                              width=460, height=210, cursor="hand2")
        self._draw_hint()
        self.hint.bind("<Button-1>", lambda e: self.add_files())

        # 進度列
        prow = ttk.Frame(left)
        prow.pack(fill="x", pady=(8, 4))
        self.progress = ttk.Progressbar(prow, mode="determinate")
        self.progress.pack(side="left", fill="x", expand=True)
        self.summary_lbl = ttk.Label(prow, text="", style="Muted.TLabel")
        self.summary_lbl.pack(side="right", padx=(10, 0))

        # 日誌
        logf = ttk.Frame(left, style="Panel.TFrame")
        logf.pack(fill="x")
        self.log = tk.Text(logf, height=9, bg="#0f172a", fg="#e2e8f0",
                           insertbackground="#e2e8f0", relief="flat",
                           font=(MONO, 9), state="disabled", wrap="none")
        lsb = ttk.Scrollbar(logf, orient="vertical", command=self.log.yview)
        self.log.configure(yscrollcommand=lsb.set)
        self.log.pack(side="left", fill="both", expand=True)
        lsb.pack(side="right", fill="y")
        self.log.tag_configure("err", foreground="#f87171")
        self.log.tag_configure("ok", foreground="#4ade80")
        self.log.tag_configure("head", foreground="#93c5fd", font=(MONO, 9, "bold"))

        self._update_count()

    def _draw_hint(self):
        c = self.hint
        c.create_rectangle(12, 12, 448, 198, dash=(6, 4), outline="#cbd5e1", width=2)
        gray = "#94a3b8"
        cx, cy = 230, 72
        c.create_line(cx, cy + 18, cx, cy - 20, width=4, fill=gray, capstyle="round")
        c.create_line(cx - 13, cy - 6, cx, cy - 22, cx + 13, cy - 6,
                      width=4, fill=gray, capstyle="round", joinstyle="round")
        c.create_line(cx - 26, cy + 12, cx - 26, cy + 30, cx + 26, cy + 30,
                      cx + 26, cy + 12,
                      width=4, fill=gray, capstyle="round", joinstyle="round")
        c.create_text(230, 132, text="拖曳 .c3b 檔案或資料夾到這裡",
                      font=(FONT, 13, "bold"), fill="#475569")
        c.create_text(230, 160, text="子資料夾會自動遞迴掃描 · 點擊此處也可選擇檔案",
                      font=(FONT, 10), fill=MUTED)

    def _select_all(self, _event=None):
        self.tree.selection_set(self.tree.get_children())
        return "break"

    # ------------------------------------------------------------- 拖放
    def _setup_dnd(self):
        if getattr(self, "_dnd_ok", False):
            return  # 已掛鉤過,重複子類別化會讓舊 wndproc 鏈失效
        self._dnd_ok = enable_windows_drop(self, self._on_drop)
        if self._dnd_ok:
            self._append_log("拖放已啟用:可直接把 .c3b 檔案或資料夾拖進視窗")

    def _on_drop(self, paths):
        if self._running:
            self._append_log("[提示] 壓縮進行中,已忽略拖曳載入", "err")
            return
        files, skipped = self._scan_paths(paths)
        added = self._add(files)
        if not files and not skipped:
            self._append_log("拖曳載入:找不到 .c3b 檔案", "err")
            return
        msg = "拖曳載入:加入 %d 個檔案" % added
        extras = []
        dup = len(files) - added
        if dup > 0:
            extras.append("重複 %d" % dup)
        if skipped:
            extras.append("略過非 c3b %d" % skipped)
        if extras:
            msg += "(%s)" % ",".join(extras)
        self._append_log(msg, None if added else "err")

    def _build_options(self, panel):
        # 底部固定按鈕列:視窗再小也看得到
        btns = ttk.Frame(panel, style="Panel.TFrame")
        btns.pack(side="bottom", fill="x")
        self.start_btn = ttk.Button(btns, text="▶  開始壓縮", style="Accent.TButton",
                                    command=self.start)
        self.start_btn.pack(fill="x", padx=12, pady=(8, 4))
        self.stop_btn = ttk.Button(btns, text="■  停止", style="Stop.TButton",
                                   command=self._cancel.set, state="disabled")
        self.stop_btn.pack(fill="x", padx=12, pady=(0, 6))
        ttk.Button(btns, text="開啟輸出位置", command=self.open_outdir).pack(
            fill="x", padx=12, pady=(0, 12))

        # 上方設定區:放進 Canvas 讓它可以垂直捲動
        self._opt_canvas = tk.Canvas(panel, bg=PANEL, highlightthickness=0, bd=0)
        osb = ttk.Scrollbar(panel, orient="vertical", command=self._opt_canvas.yview)
        self._opt_canvas.configure(yscrollcommand=osb.set)
        osb.pack(side="right", fill="y")
        self._opt_canvas.pack(side="left", fill="both", expand=True)
        inner = ttk.Frame(self._opt_canvas, style="Panel.TFrame")
        item = self._opt_canvas.create_window((0, 0), window=inner, anchor="nw")
        inner.bind("<Configure>", lambda e: self._opt_canvas.configure(
            scrollregion=self._opt_canvas.bbox("all")))
        self._opt_canvas.bind("<Configure>", lambda e: self._opt_canvas.itemconfigure(
            item, width=e.width))
        panel = inner  # 以下所有設定群組都放進捲動區

        pad = dict(fill="x", padx=12, pady=(0, 8))

        ttk.Label(panel, text="壓縮設定", style="P.TLabel",
                  font=(FONT, 12, "bold")).pack(anchor="w", padx=12, pady=(12, 8))

        # 動畫減幀
        f1 = ttk.Labelframe(panel, text=" 動畫關鍵幀精簡 ")
        f1.pack(**pad)
        self.var_anim = tk.BooleanVar(value=True)
        ttk.Checkbutton(f1, text="啟用(引擎會插值,冗餘幀可安全移除)",
                        variable=self.var_anim, style="P.TCheckbutton").pack(anchor="w", padx=8, pady=(6, 2))
        grid = ttk.Frame(f1, style="Panel.TFrame")
        grid.pack(fill="x", padx=8, pady=(2, 8))
        self.var_rot = tk.StringVar(value="0.05")
        self.var_trans = tk.StringVar(value="0.001")
        self.var_scale = tk.StringVar(value="0.0001")
        for r, (lbl, var, hint) in enumerate((
                ("旋轉容差", self.var_rot, "度"),
                ("位移容差", self.var_trans, "模型單位"),
                ("縮放容差", self.var_scale, ""))):
            ttk.Label(grid, text=lbl, style="P.TLabel").grid(row=r, column=0, sticky="w", pady=2)
            ttk.Entry(grid, textvariable=var, width=10).grid(row=r, column=1, padx=6)
            ttk.Label(grid, text=hint, style="PM.TLabel").grid(row=r, column=2, sticky="w")

        # 量化
        f2 = ttk.Labelframe(panel, text=" 浮點量化(提升 zip/APK 壓縮率)")
        f2.pack(**pad)
        row = ttk.Frame(f2, style="Panel.TFrame")
        row.pack(fill="x", padx=8, pady=(6, 2))
        self.var_quant = tk.BooleanVar(value=True)
        ttk.Checkbutton(row, text="啟用,保留尾數", variable=self.var_quant,
                        style="P.TCheckbutton").pack(side="left")
        self.var_bits = tk.IntVar(value=16)
        ttk.Spinbox(row, from_=8, to=23, textvariable=self.var_bits, width=4).pack(side="left", padx=6)
        ttk.Label(row, text="bits", style="PM.TLabel").pack(side="left")
        ttk.Label(f2, text="16 bits ≈ 誤差 0.0008%,肉眼不可見",
                  style="PM.TLabel").pack(anchor="w", padx=8, pady=(0, 8))

        # strip
        f3 = ttk.Labelframe(panel, text=" 移除頂點屬性(shader 沒用到才勾)")
        f3.pack(**pad)
        self.strip_vars = {}
        for name, desc in (("TANGENT", "切線"), ("BINORMAL", "副法線"),
                           ("TEX_COORD1", "第二套 UV"), ("COLOR", "頂點色")):
            v = tk.BooleanVar(value=False)
            self.strip_vars[name] = v
            ttk.Checkbutton(f3, text="%s(%s)" % (name, desc), variable=v,
                            style="P.TCheckbutton").pack(anchor="w", padx=8, pady=1)
        ttk.Label(f3, text="", style="PM.TLabel").pack(pady=(0, 2))

        # 輸出
        f4 = ttk.Labelframe(panel, text=" 輸出 ")
        f4.pack(**pad)
        self.var_gzip = tk.BooleanVar(value=False)
        self.var_keep = tk.BooleanVar(value=False)
        ttk.Checkbutton(f4, text="外掛 gzip(.c3b.gz,遊戲端需解壓)",
                        variable=self.var_gzip, style="P.TCheckbutton").pack(anchor="w", padx=8, pady=(6, 1))
        ttk.Checkbutton(f4, text="gzip 時同時保留未壓縮 c3b",
                        variable=self.var_keep, style="P.TCheckbutton").pack(anchor="w", padx=8, pady=1)
        self.var_verify = tk.BooleanVar(value=True)
        ttk.Checkbutton(f4, text="輸出後取樣驗證動畫誤差",
                        variable=self.var_verify, style="P.TCheckbutton").pack(anchor="w", padx=8, pady=1)

        ttk.Label(f4, text="輸出位置", style="P.TLabel").pack(anchor="w", padx=8, pady=(8, 1))
        self.var_outmode = tk.StringVar(value="inplace")
        ttk.Radiobutton(f4, text="同資料夾,檔名加 .opt", value="suffix",
                        variable=self.var_outmode, style="P.TRadiobutton").pack(anchor="w", padx=8)
        ttk.Radiobutton(f4, text="覆寫原檔(請先備份!)", value="inplace",
                        variable=self.var_outmode, style="P.TRadiobutton").pack(anchor="w", padx=8)
        rowd = ttk.Frame(f4, style="Panel.TFrame")
        rowd.pack(fill="x", padx=8, pady=(0, 8))
        ttk.Radiobutton(rowd, text="指定資料夾:", value="dir",
                        variable=self.var_outmode, style="P.TRadiobutton").pack(side="left")
        self.var_outdir = tk.StringVar(value="")
        ttk.Entry(rowd, textvariable=self.var_outdir, width=14).pack(side="left", fill="x", expand=True, padx=4)
        ttk.Button(rowd, text="…", width=3, command=self.pick_outdir).pack(side="left")

    def _on_panel_wheel(self, event):
        """滑鼠停在右側面板上時,滾輪捲動設定區(Spinbox 上讓給原本的調值行為)"""
        try:
            w = self.winfo_containing(event.x_root, event.y_root)
        except Exception:
            return
        if w is None or isinstance(w, ttk.Spinbox):
            return
        path, root_path = str(w), str(self._opt_root)
        if path == root_path or path.startswith(root_path + "."):
            self._opt_canvas.yview_scroll(-2 if event.delta > 0 else 2, "units")

    # ------------------------------------------------------ 檔案清單操作
    def add_files(self):
        paths = filedialog.askopenfilenames(
            title="選擇 C3B 檔", filetypes=[("C3B 模型", "*.c3b"), ("所有檔案", "*.*")])
        self._add(paths)

    def add_folder(self):
        d = filedialog.askdirectory(title="選擇資料夾(含子資料夾遞迴搜尋 *.c3b)")
        if not d:
            return
        found, _ = self._scan_paths([d])
        if not found:
            messagebox.showinfo("加入資料夾", "此資料夾(含子資料夾)找不到 .c3b 檔")
        self._add(found)

    @staticmethod
    def _scan_paths(paths):
        """檔案/資料夾混合輸入 → (c3b 檔案清單, 略過的非 c3b 檔數)。資料夾遞迴到底。"""
        files, skipped = [], 0
        for p in paths:
            p = os.path.normpath(p)
            if os.path.isdir(p):
                for root, _, names in os.walk(p):
                    files += [os.path.join(root, n) for n in names
                              if n.lower().endswith(".c3b")]
            elif os.path.isfile(p):
                if p.lower().endswith(".c3b"):
                    files.append(p)
                else:
                    skipped += 1
        return sorted(files), skipped

    def _add(self, paths):
        existing = set(self._files.values())
        added = 0
        for p in paths:
            p = os.path.normpath(p)
            if p in existing or not os.path.isfile(p):
                continue
            try:
                size = os.path.getsize(p)
            except OSError:
                continue
            iid = self.tree.insert("", "end", text=" " + os.path.basename(p),
                                   values=(os.path.dirname(p), human(size),
                                           "待處理", "", ""))
            self._files[iid] = p
            self._meta[iid] = {"size": size, "out": None, "ratio": None,
                               "status": "待處理"}
            existing.add(p)
            added += 1
        if added and self._sort:
            self._apply_sort()
        self._update_count()
        return added

    def remove_selected(self):
        if self._running:
            return
        for iid in self.tree.selection():
            self.tree.delete(iid)
            self._files.pop(iid, None)
            self._meta.pop(iid, None)
        self._update_count()

    def clear_all(self):
        if self._running:
            return
        self.tree.delete(*self.tree.get_children())
        self._files.clear()
        self._meta.clear()
        self._update_count()

    def _update_count(self):
        total = sum(m["size"] for m in self._meta.values())
        txt = "%d 個檔案" % len(self._files)
        if total:
            txt += " · 共 %s" % human(total)
        self.count_lbl.configure(text=txt)
        if self._files:
            self.hint.place_forget()
        else:
            self.hint.place(relx=0.5, rely=0.45, anchor="center")

    # ------------------------------------------------------------- 排序
    def _sort_by(self, col):
        reverse = bool(self._sort and self._sort[0] == col and not self._sort[1])
        self._sort = (col, reverse)
        self._apply_sort()

    def _apply_sort(self):
        col, reverse = self._sort
        status_order = {"待處理": 0, "排隊中": 1, "處理中…": 2, "已取消": 3,
                        "完成": 4, "失敗": 5}

        def key(iid):
            m = self._meta[iid]
            p = self._files[iid]
            if col == "#0":
                return os.path.basename(p).lower()
            if col == "dir":
                return os.path.dirname(p).lower()
            if col == "size":
                return m["size"]
            if col == "out":
                return -1 if m["out"] is None else m["out"]
            if col == "ratio":
                return float("inf") if m["ratio"] is None else m["ratio"]
            return status_order.get(m["status"], 9)

        for pos, iid in enumerate(sorted(self._files, key=key, reverse=reverse)):
            self.tree.move(iid, "", pos)
        for cid, txt in self._headings.items():
            if cid == col:
                txt += " ▼" if reverse else " ▲"
            self.tree.heading(cid, text=txt)

    def pick_outdir(self):
        d = filedialog.askdirectory(title="選擇輸出資料夾")
        if d:
            self.var_outdir.set(d)
            self.var_outmode.set("dir")

    def open_outdir(self):
        target = self._last_out_dir
        if not target and self._files:
            target = os.path.dirname(next(iter(self._files.values())))
        if target and os.path.isdir(target):
            os.startfile(target)

    # ------------------------------------------------------------ info
    def show_info(self):
        sel = self.tree.selection()
        if not sel:
            messagebox.showinfo("檔案資訊", "請先在清單選擇一個檔案")
            return
        path = self._files.get(sel[0])
        try:
            text = build_info_text(path)
        except Exception as e:
            messagebox.showerror("檔案資訊", "解析失敗:%s" % e)
            return
        win = tk.Toplevel(self)
        win.title("檔案資訊 — %s" % os.path.basename(path))
        win.geometry("640x520")
        win.configure(bg=BG)
        t = tk.Text(win, bg=PANEL, fg=TXT, relief="flat", font=(MONO, 10), wrap="none")
        sb = ttk.Scrollbar(win, orient="vertical", command=t.yview)
        t.configure(yscrollcommand=sb.set)
        t.pack(side="left", fill="both", expand=True, padx=(10, 0), pady=10)
        sb.pack(side="right", fill="y", pady=10)
        t.insert("1.0", text)
        t.configure(state="disabled")

    # ------------------------------------------------------------- run
    def _read_options(self):
        try:
            rot = float(self.var_rot.get())
            trans = float(self.var_trans.get())
            scale = float(self.var_scale.get())
        except ValueError:
            raise ValueError("容差必須是數字")
        if min(rot, trans, scale) <= 0:
            raise ValueError("容差必須大於 0")
        bits = int(self.var_bits.get())
        if not (1 <= bits <= 23):
            raise ValueError("量化 bits 需在 1-23 之間")
        out_mode = self.var_outmode.get()
        out_dir = self.var_outdir.get().strip()
        if out_mode == "dir" and not out_dir:
            raise ValueError("請先選擇輸出資料夾")
        return {
            "anim": self.var_anim.get(), "rot_tol": rot, "trans_tol": trans,
            "scale_tol": scale,
            "quantize": bits if self.var_quant.get() else 0,
            "strip": [k for k, v in self.strip_vars.items() if v.get()],
            "gzip": self.var_gzip.get(), "keep_plain": self.var_keep.get(),
            "verify": self.var_verify.get(),
            "out_mode": out_mode, "out_dir": out_dir,
        }

    def start(self):
        if self._running or not self._files:
            if not self._files:
                messagebox.showinfo(APP_TITLE, "請先加入 .c3b 檔案")
            return
        try:
            opt = self._read_options()
        except ValueError as e:
            messagebox.showerror(APP_TITLE, str(e))
            return
        if opt["out_mode"] == "inplace":
            if not messagebox.askyesno(APP_TITLE, "將直接覆寫原始檔案,確定嗎?\n(建議先備份)"):
                return
        self._running = True
        self._cancel.clear()
        self.start_btn.configure(state="disabled")
        self.stop_btn.configure(state="normal")
        self.progress.configure(maximum=len(self._files), value=0)
        self.summary_lbl.configure(text="")
        items = [(iid, path) for iid, path in self._files.items()]
        for iid, _ in items:
            m = self._meta[iid]
            m.update(status="排隊中", out=None, ratio=None)
            self.tree.set(iid, "status", "排隊中")
            self.tree.set(iid, "out", "")
            self.tree.set(iid, "ratio", "")
            self.tree.item(iid, tags=())
        threading.Thread(target=self._worker, args=(items, opt), daemon=True).start()

    def _worker(self, items, opt):
        """派工執行緒:把壓縮丟到多個子處理程序並行(繞開 GIL,UI 不卡),
        多處理程序不可用時退回本執行緒逐檔處理。"""
        from concurrent.futures import ProcessPoolExecutor, as_completed

        done = failed = cancelled = 0
        total_orig = total_final = 0
        completed = set()
        n_proc = max(1, min(len(items), (os.cpu_count() or 2) - 1))

        def _apply(iid, path, res):
            nonlocal done, failed, total_orig, total_final
            completed.add(iid)
            self._queue.put(("log", "── %s" % path, "head"))
            if res.get("ok"):
                for line in res["logs"]:
                    self._queue.put(("log", "   " + line,
                                     "err" if "警告" in line else None))
                total_orig += res["orig_size"]
                total_final += res["final_size"]
                done += 1
                self._queue.put(("file", iid, "完成", res["final_size"], "done"))
                self._last_out_dir = os.path.dirname(res["outputs"][0][0])
            else:
                failed += 1
                self._queue.put(("log", "   [失敗] " + (res.get("error") or "未知錯誤"), "err"))
                self._queue.put(("file", iid, "失敗", None, "fail"))

        try:
            if n_proc < 2:
                raise RuntimeError("single")
            with ProcessPoolExecutor(max_workers=n_proc) as ex:
                futs = {ex.submit(_mp_compress, path, opt): (iid, path)
                        for iid, path in items}
                self._queue.put(("log", "以 %d 個處理程序並行壓縮 %d 個檔案"
                                 % (n_proc, len(futs)), "head"))
                stopping = False
                prog = 0
                for fut in as_completed(futs):
                    if self._cancel.is_set() and not stopping:
                        stopping = True
                        n_left = sum(1 for f in futs if f.cancel())
                        if n_left:
                            self._queue.put(("log",
                                "已停止:取消 %d 檔,執行中的檔案會跑完" % n_left, "err"))
                    iid, path = futs[fut]
                    prog += 1
                    if fut.cancelled():
                        cancelled += 1
                        self._queue.put(("file", iid, "已取消", None, ""))
                    else:
                        try:
                            res = fut.result()
                        except Exception:
                            res = {"ok": False, "error": traceback.format_exc(
                                limit=1).strip().splitlines()[-1]}
                        _apply(iid, path, res)
                    self._queue.put(("progress", prog))
        except Exception as e:
            if not (isinstance(e, RuntimeError) and str(e) == "single"):
                self._queue.put(("log",
                    "[提示] 並行壓縮不可用(%s),改用單執行緒" % e, "err"))
            remaining = [(iid, p) for iid, p in items if iid not in completed]
            base = len(completed)
            for idx, (iid, path) in enumerate(remaining):
                if self._cancel.is_set():
                    cancelled += len(remaining) - idx
                    self._queue.put(("log",
                        "已停止(剩餘 %d 檔未處理)" % (len(remaining) - idx), "err"))
                    break
                self._queue.put(("file", iid, "處理中…", None, "run"))
                _apply(iid, path, _mp_compress(path, opt))
                self._queue.put(("progress", base + idx + 1))
        summary = "完成 %d 檔" % done
        if failed:
            summary += ",失敗 %d 檔" % failed
        if cancelled:
            summary += ",取消 %d 檔" % cancelled
        if total_orig:
            summary += ":%s → %s(%.1f%%)" % (
                human(total_orig), human(total_final), 100.0 * total_final / total_orig)
        self._queue.put(("done", summary))

    # ------------------------------------------------------------ poll
    def _poll(self):
        logs = []
        try:
            while True:
                msg = self._queue.get_nowait()
                kind = msg[0]
                if kind == "log":
                    logs.append((msg[1], msg[2] if len(msg) > 2 else None))
                elif kind == "file":
                    _, iid, status, out_size, tag = msg
                    if self.tree.exists(iid):
                        m = self._meta.get(iid)
                        if m is not None:
                            m["status"] = status
                            if out_size is not None:
                                m["out"] = out_size
                                m["ratio"] = (100.0 * out_size / m["size"]
                                              if m["size"] else 0.0)
                        if out_size is not None:
                            self.tree.set(iid, "out", human(out_size))
                            self.tree.set(iid, "ratio",
                                          "%.1f%%" % (m["ratio"] if m else 0.0))
                        self.tree.set(iid, "status", status)
                        self.tree.item(iid, tags=(tag,) if tag else ())
                elif kind == "progress":
                    self.progress.configure(value=msg[1])
                elif kind == "done":
                    self._running = False
                    self.start_btn.configure(state="normal")
                    self.stop_btn.configure(state="disabled")
                    self.summary_lbl.configure(text=msg[1])
                    logs.append(("═══ " + msg[1], "ok"))
        except queue.Empty:
            pass
        if logs:
            # 一次 tick 只做一次 Text 插入與捲動,大批次時 UI 才不會被日誌拖慢
            self.log.configure(state="normal")
            for text, tag in logs:
                self.log.insert("end", text + "\n", (tag,) if tag else ())
            self.log.see("end")
            self.log.configure(state="disabled")
        self.after(100, self._poll)

    def _append_log(self, text, tag=None):
        self.log.configure(state="normal")
        self.log.insert("end", text + "\n", (tag,) if tag else ())
        self.log.see("end")
        self.log.configure(state="disabled")


def main():
    # Windows 高 DPI 支援,讓字體清晰
    if sys.platform == "win32":
        try:
            import ctypes
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            pass
    app = App()
    app.mainloop()


if __name__ == "__main__":
    # 子處理程序以 spawn 方式重新載入本模組,必須有 __main__ 保護;
    # freeze_support 讓未來用 PyInstaller 打包也能正常派工
    import multiprocessing
    multiprocessing.freeze_support()
    main()
