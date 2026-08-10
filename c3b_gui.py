#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
c3b_gui.py — Cocos2d-x C3B 模型壓縮工具 圖形介面

純 Python 標準庫 (tkinter),雙擊「啟動C3B壓縮工具.bat」即可使用。
壓縮核心邏輯在 c3b_tool.py,本檔只負責 UI 與批次流程。
"""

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
    quat_normalize, strip_attributes, verify_animation, human,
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
        with open(out_path + ".gz", "wb") as f:
            f.write(gz)
        outputs.append((out_path + ".gz", len(gz)))
        if opt.get("keep_plain"):
            with open(out_path, "wb") as f:
                f.write(out_data)
            outputs.append((out_path, len(out_data)))
    else:
        with open(out_path, "wb") as f:
            f.write(out_data)
        outputs.append((out_path, len(out_data)))

    for p, size in outputs:
        logs.append("輸出 %s(%s,%.1f%%)" % (os.path.basename(p), human(size),
                                              100.0 * size / len(orig)))
    return {"ok": True, "logs": logs, "orig_size": len(orig),
            "final_size": outputs[0][1], "outputs": outputs}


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


# ================================================================== UI

class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title(APP_TITLE)
        self.geometry("1120x700")
        self.minsize(960, 600)
        self.configure(bg=BG)

        self._files = {}          # tree iid -> path
        self._queue = queue.Queue()
        self._running = False
        self._cancel = threading.Event()
        self._last_out_dir = None

        self._build_style()
        self._build_ui()
        self.after(100, self._poll)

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
        ttk.Label(hin, text="Cocos2d-x 3D 模型壓縮工具 — 關鍵幀精簡 · 浮點量化 · 屬性移除 · gzip",
                  style="Sub.TLabel").pack(anchor="w")

        body = ttk.Frame(self)
        body.pack(fill="both", expand=True, padx=12, pady=10)

        # ---- 右側:選項面板 ----
        right = ttk.Frame(body, style="Panel.TFrame")
        right.pack(side="right", fill="y", padx=(10, 0))
        right.configure(width=320)
        right.pack_propagate(False)
        self._build_options(right)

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

        # 檔案清單
        cols = ("size", "status", "out", "ratio")
        wrap = ttk.Frame(left, style="Panel.TFrame")
        wrap.pack(fill="both", expand=True)
        self.tree = ttk.Treeview(wrap, columns=cols, show="tree headings", selectmode="extended")
        self.tree.heading("#0", text="檔案", anchor="w")
        self.tree.heading("size", text="原始大小", anchor="e")
        self.tree.heading("status", text="狀態", anchor="center")
        self.tree.heading("out", text="輸出大小", anchor="e")
        self.tree.heading("ratio", text="壓縮率", anchor="e")
        self.tree.column("#0", width=380, anchor="w")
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

    def _build_options(self, panel):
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
        self.var_outmode = tk.StringVar(value="suffix")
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

        # 開始
        self.start_btn = ttk.Button(panel, text="▶  開始壓縮", style="Accent.TButton",
                                    command=self.start)
        self.start_btn.pack(fill="x", padx=12, pady=(6, 4))
        self.stop_btn = ttk.Button(panel, text="■  停止", style="Stop.TButton",
                                   command=self._cancel.set, state="disabled")
        self.stop_btn.pack(fill="x", padx=12, pady=(0, 6))
        ttk.Button(panel, text="開啟輸出位置", command=self.open_outdir).pack(fill="x", padx=12, pady=(0, 12))

    # ------------------------------------------------------ 檔案清單操作
    def add_files(self):
        paths = filedialog.askopenfilenames(
            title="選擇 C3B 檔", filetypes=[("C3B 模型", "*.c3b"), ("所有檔案", "*.*")])
        self._add(paths)

    def add_folder(self):
        d = filedialog.askdirectory(title="選擇資料夾(遞迴搜尋 *.c3b)")
        if not d:
            return
        found = []
        for root, _, names in os.walk(d):
            found += [os.path.join(root, n) for n in names if n.lower().endswith(".c3b")]
        if not found:
            messagebox.showinfo("加入資料夾", "此資料夾內找不到 .c3b 檔")
        self._add(sorted(found))

    def _add(self, paths):
        existing = set(self._files.values())
        for p in paths:
            p = os.path.normpath(p)
            if p in existing or not os.path.isfile(p):
                continue
            iid = self.tree.insert("", "end", text=" " + os.path.basename(p),
                                   values=(human(os.path.getsize(p)), "待處理", "", ""))
            self._files[iid] = p
            existing.add(p)
        self._update_count()

    def remove_selected(self):
        if self._running:
            return
        for iid in self.tree.selection():
            self.tree.delete(iid)
            self._files.pop(iid, None)
        self._update_count()

    def clear_all(self):
        if self._running:
            return
        self.tree.delete(*self.tree.get_children())
        self._files.clear()
        self._update_count()

    def _update_count(self):
        self.count_lbl.configure(text="%d 個檔案" % len(self._files))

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
            self.tree.item(iid, values=(self.tree.set(iid, "size"), "待處理", "", ""), tags=())
        threading.Thread(target=self._worker, args=(items, opt), daemon=True).start()

    def _worker(self, items, opt):
        done = 0
        total_orig = total_final = 0
        failed = 0
        for idx, (iid, path) in enumerate(items):
            if self._cancel.is_set():
                self._queue.put(("log", "已停止(剩餘 %d 檔未處理)" % (len(items) - idx), "err"))
                break
            self._queue.put(("file", iid, "處理中…", "", "", "run"))
            self._queue.put(("log", "── %s" % path, "head"))
            try:
                r = compress_file(path, opt)
                for line in r["logs"]:
                    self._queue.put(("log", "   " + line, "err" if "警告" in line else None))
                total_orig += r["orig_size"]
                total_final += r["final_size"]
                done += 1
                ratio = "%.1f%%" % (100.0 * r["final_size"] / r["orig_size"])
                self._queue.put(("file", iid, "完成", human(r["final_size"]), ratio, "done"))
                self._last_out_dir = os.path.dirname(r["outputs"][0][0])
            except Exception:
                failed += 1
                err = traceback.format_exc(limit=2).strip().splitlines()[-1]
                self._queue.put(("log", "   [失敗] " + err, "err"))
                self._queue.put(("file", iid, "失敗", "", "", "fail"))
            self._queue.put(("progress", idx + 1))
        summary = "完成 %d 檔" % done
        if failed:
            summary += ",失敗 %d 檔" % failed
        if total_orig:
            summary += ":%s → %s(%.1f%%)" % (
                human(total_orig), human(total_final), 100.0 * total_final / total_orig)
        self._queue.put(("done", summary))

    # ------------------------------------------------------------ poll
    def _poll(self):
        try:
            while True:
                msg = self._queue.get_nowait()
                kind = msg[0]
                if kind == "log":
                    self._append_log(msg[1], msg[2] if len(msg) > 2 else None)
                elif kind == "file":
                    _, iid, status, out, ratio, tag = msg
                    if self.tree.exists(iid):
                        self.tree.set(iid, "status", status)
                        self.tree.set(iid, "out", out)
                        self.tree.set(iid, "ratio", ratio)
                        self.tree.item(iid, tags=(tag,) if tag else ())
                elif kind == "progress":
                    self.progress.configure(value=msg[1])
                elif kind == "done":
                    self._running = False
                    self.start_btn.configure(state="normal")
                    self.stop_btn.configure(state="disabled")
                    self.summary_lbl.configure(text=msg[1])
                    self._append_log("═══ " + msg[1], "ok")
        except queue.Empty:
            pass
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
    main()
