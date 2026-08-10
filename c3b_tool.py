#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
c3b_tool.py — Cocos2d-x C3B 模型壓縮/優化工具

功能:
  info      顯示 c3b 檔案結構與統計 (版本、sections、頂點/動畫資料量)
  compress  優化 c3b:動畫關鍵幀精簡、頂點屬性移除、浮點量化,可再外掛 gzip

輸出仍是標準 c3b 格式,cocos2d-x 引擎可直接載入 (不需改 code)。
若使用 --gzip,遊戲載入端需先解壓,參考 cpp/ 目錄的範例。

格式依據 cocos2d-x CCBundle3D.cpp (v3.x / v4 相同):
  header : 'C3B\\0' + version(2 bytes: major, minor)
  reftable: u32 count + { string id, u32 type, u32 absolute_offset }
  string : u32 length + utf8 bytes (無 null 結尾)
  支援版本: 0.3 以上 (0.1 / 0.2 為舊格式,不支援)

僅使用 Python 標準庫。Python 3.7+。
"""

import argparse
import gzip
import math
import os
import struct
import sys
from array import array

MAGIC = b"C3B\x00"

TYPE_SCENE = 1
TYPE_NODE = 2
TYPE_ANIMATIONS = 3
TYPE_ANIMATION = 4
TYPE_ANIMATION_CHANNEL = 5
TYPE_MODEL = 10
TYPE_MATERIAL = 16
TYPE_EFFECT = 18
TYPE_CAMERA = 32
TYPE_LIGHT = 33
TYPE_MESH = 34
TYPE_MESHPART = 35
TYPE_MESHSKIN = 36

TYPE_NAMES = {
    1: "SCENE", 2: "NODE", 3: "ANIMATIONS", 4: "ANIMATION",
    5: "ANIMATION_CHANNEL", 10: "MODEL", 16: "MATERIAL", 18: "EFFECT",
    32: "CAMERA", 33: "LIGHT", 34: "MESH", 35: "MESHPART", 36: "MESHSKIN",
}


# ---------------------------------------------------------------- binary io

class Reader:
    def __init__(self, data):
        self.d = data
        self.p = 0

    def read(self, n):
        if self.p + n > len(self.d):
            raise ValueError("read past end of data (offset %d, need %d bytes)" % (self.p, n))
        b = self.d[self.p:self.p + n]
        self.p += n
        return b

    def u8(self):
        return self.read(1)[0]

    def u32(self):
        return struct.unpack("<I", self.read(4))[0]

    def f32(self):
        return struct.unpack("<f", self.read(4))[0]

    def f32s(self, n):
        a = array("f")
        a.frombytes(self.read(4 * n))
        if sys.byteorder == "big":
            a.byteswap()
        return a

    def u16s(self, n):
        a = array("H")
        a.frombytes(self.read(2 * n))
        if sys.byteorder == "big":
            a.byteswap()
        return a

    def string(self):
        n = self.u32()
        return self.read(n).decode("utf-8")

    def eof(self):
        return self.p >= len(self.d)

    def remaining(self):
        return self.d[self.p:]


class Writer:
    def __init__(self):
        self.buf = bytearray()

    def raw(self, b):
        self.buf += b

    def u8(self, v):
        self.buf.append(v & 0xFF)

    def u32(self, v):
        self.buf += struct.pack("<I", v)

    def f32(self, v):
        self.buf += struct.pack("<f", v)

    def f32s(self, arr):
        a = array("f", arr)
        if sys.byteorder == "big":
            a.byteswap()
        self.buf += a.tobytes()

    def u16s(self, arr):
        a = array("H", arr)
        if sys.byteorder == "big":
            a.byteswap()
        self.buf += a.tobytes()

    def string(self, s):
        b = s.encode("utf-8")
        self.u32(len(b))
        self.buf += b

    def bytes(self):
        return bytes(self.buf)


# ---------------------------------------------------------------- c3b model

class Ref:
    def __init__(self, rid, rtype, offset):
        self.id = rid
        self.type = rtype
        self.offset = offset


class Attribute:
    def __init__(self, size, gltype, name):
        self.size = size      # 元件數 (float 個數)
        self.gltype = gltype  # e.g. "GL_FLOAT"
        self.name = name      # e.g. "VERTEX_ATTRIB_POSITION"


class MeshPart:
    def __init__(self, pid, indices, aabb):
        self.id = pid
        self.indices = indices  # array('H')
        self.aabb = aabb        # None 或 6 floats tuple


class Mesh:
    def __init__(self):
        self.attribs = []
        self.vertices = array("f")
        self.parts = []

    def stride(self):
        return sum(a.size for a in self.attribs)


class NodeAnim:
    """單一骨骼的三個 channel,各自獨立的 (time, value) key 列表。"""

    def __init__(self, bone):
        self.bone = bone
        self.rot = []    # [(t, (x,y,z,w))]
        self.scale = []  # [(t, (x,y,z))]
        self.trans = []  # [(t, (x,y,z))]


class Animation:
    def __init__(self, aid, total_time):
        self.id = aid
        self.total_time = total_time
        self.nodes = []  # [NodeAnim]

    def keyframe_count(self):
        return sum(len(n.rot) + len(n.scale) + len(n.trans) for n in self.nodes)


class C3B:
    def __init__(self):
        self.version = (0, 0)
        self.refs = []            # ref table 原順序
        self.file_order = []      # ref index,依檔案內 offset 排序
        self.raw_sections = {}    # ref index -> bytes
        self.meshes = {}          # ref index -> [Mesh]
        self.anims = {}           # ref index -> [Animation]
        self.mesh_trailing = {}   # ref index -> bytes (解析後殘留資料,原樣保留)
        self.anim_trailing = {}

    # ---- 版本行為 (與 CCBundle3D.cpp 邏輯一致) ----
    def has_mesh_aabb(self):
        return self.version not in ((0, 3), (0, 4), (0, 5))

    def has_anim_flags(self):
        return self.version not in ((0, 1), (0, 2), (0, 3))

    def anim_multi_in_one_section(self):
        return self.version in ((0, 3), (0, 4))


# ---------------------------------------------------------------- parse

def parse_c3b(data):
    r = Reader(data)
    if r.read(4) != MAGIC:
        raise ValueError("不是 C3B 檔 (magic 不符;若是 .c3t 文字格式或 gzip 檔,本工具需要原始 c3b)")
    c = C3B()
    c.version = (r.u8(), r.u8())
    if c.version in ((0, 1), (0, 2)):
        raise ValueError("c3b 版本 %d.%d 為舊格式,不支援 (請用新版 fbx-conv 重轉)" % c.version)
    ref_count = r.u32()
    for _ in range(ref_count):
        c.refs.append(Ref(r.string(), r.u32(), r.u32()))

    order = sorted(range(len(c.refs)), key=lambda i: c.refs[i].offset)
    c.file_order = order
    for pos, i in enumerate(order):
        start = c.refs[i].offset
        end = c.refs[order[pos + 1]].offset if pos + 1 < len(order) else len(data)
        if start > len(data) or end > len(data) or start > end:
            raise ValueError("ref '%s' 的 offset 超出檔案範圍" % c.refs[i].id)
        c.raw_sections[i] = bytes(data[start:end])

    for i, ref in enumerate(c.refs):
        if ref.type == TYPE_MESH:
            c.meshes[i], c.mesh_trailing[i] = parse_mesh_section(c.raw_sections[i], c)
        elif ref.type == TYPE_ANIMATIONS:
            c.anims[i], c.anim_trailing[i] = parse_anim_section(c.raw_sections[i], c)
    return c


def parse_mesh_section(raw, c3b):
    r = Reader(raw)
    meshes = []
    for _ in range(r.u32()):
        m = Mesh()
        for _ in range(r.u32()):
            size = r.u32()
            gltype = r.string()
            name = r.string()
            m.attribs.append(Attribute(size, gltype, name))
        n_floats = r.u32()
        m.vertices = r.f32s(n_floats)
        for _ in range(r.u32()):
            pid = r.string()
            n_idx = r.u32()
            indices = r.u16s(n_idx)
            aabb = tuple(r.f32s(6)) if c3b.has_mesh_aabb() else None
            m.parts.append(MeshPart(pid, indices, aabb))
        meshes.append(m)
    return meshes, r.remaining()


def serialize_mesh_section(meshes, trailing, c3b):
    w = Writer()
    w.u32(len(meshes))
    for m in meshes:
        w.u32(len(m.attribs))
        for a in m.attribs:
            w.u32(a.size)
            w.string(a.gltype)
            w.string(a.name)
        w.u32(len(m.vertices))
        w.f32s(m.vertices)
        w.u32(len(m.parts))
        for p in m.parts:
            w.string(p.id)
            w.u32(len(p.indices))
            w.u16s(p.indices)
            if c3b.has_mesh_aabb():
                w.f32s(p.aabb)
    w.raw(trailing)
    return w.bytes()


def parse_anim_section(raw, c3b):
    r = Reader(raw)
    anims = []
    count = r.u32() if c3b.anim_multi_in_one_section() else 1
    has_flags = c3b.has_anim_flags()
    for _ in range(count):
        anim = Animation(r.string(), r.f32())
        for _ in range(r.u32()):
            node = NodeAnim(r.string())
            n_keys = r.u32()
            for _ in range(n_keys):
                t = r.f32()
                flag = r.u8() if has_flags else 0x07
                if flag & 0x01:
                    node.rot.append((t, tuple(r.f32s(4))))
                if flag & 0x02:
                    node.scale.append((t, tuple(r.f32s(3))))
                if flag & 0x04:
                    node.trans.append((t, tuple(r.f32s(3))))
            anim.nodes.append(node)
        anims.append(anim)
    return anims, r.remaining()


def serialize_anim_section(anims, trailing, c3b):
    w = Writer()
    if c3b.anim_multi_in_one_section():
        w.u32(len(anims))
    has_flags = c3b.has_anim_flags()
    for anim in anims:
        w.string(anim.id)
        w.f32(anim.total_time)
        w.u32(len(anim.nodes))
        for node in anim.nodes:
            w.string(node.bone)
            if has_flags:
                keyframes = merge_channels(node)
                w.u32(len(keyframes))
                for t, rot, scale, trans in keyframes:
                    w.f32(t)
                    flag = (1 if rot else 0) | (2 if scale else 0) | (4 if trans else 0)
                    w.u8(flag)
                    if rot:
                        w.f32s(rot)
                    if scale:
                        w.f32s(scale)
                    if trans:
                        w.f32s(trans)
            else:
                # 0.3 格式:每個 keyframe 固定 rot+scale+trans,三 channel 時間軸必須一致
                times = [t for t, _ in node.rot]
                assert times == [t for t, _ in node.scale] == [t for t, _ in node.trans], \
                    "0.3 版關鍵幀時間軸不一致 (內部錯誤)"
                w.u32(len(times))
                for i, t in enumerate(times):
                    w.f32(t)
                    w.f32s(node.rot[i][1])
                    w.f32s(node.scale[i][1])
                    w.f32s(node.trans[i][1])
    w.raw(trailing)
    return w.bytes()


def merge_channels(node):
    """把三個獨立 channel 依時間合併成 keyframe 流 (flag 版格式用)。"""
    rot = dict(node.rot)
    scale = dict(node.scale)
    trans = dict(node.trans)
    times = sorted(set(rot) | set(scale) | set(trans))
    return [(t, rot.get(t), scale.get(t), trans.get(t)) for t in times]


def serialize_c3b(c):
    # 先序列化各 section (檔案原順序),再計算 header/ref table 大小回填 offset
    blobs = []
    for i in c.file_order:
        ref = c.refs[i]
        if ref.type == TYPE_MESH and i in c.meshes:
            blobs.append(serialize_mesh_section(c.meshes[i], c.mesh_trailing[i], c))
        elif ref.type == TYPE_ANIMATIONS and i in c.anims:
            blobs.append(serialize_anim_section(c.anims[i], c.anim_trailing[i], c))
        else:
            blobs.append(c.raw_sections[i])

    header_size = 4 + 2 + 4
    for ref in c.refs:
        header_size += 4 + len(ref.id.encode("utf-8")) + 4 + 4

    offsets = {}
    pos = header_size
    for idx, i in enumerate(c.file_order):
        offsets[i] = pos
        pos += len(blobs[idx])

    w = Writer()
    w.raw(MAGIC)
    w.u8(c.version[0])
    w.u8(c.version[1])
    w.u32(len(c.refs))
    for i, ref in enumerate(c.refs):
        w.string(ref.id)
        w.u32(ref.type)
        w.u32(offsets[i])
    for b in blobs:
        w.raw(b)
    return w.bytes()


# ------------------------------------------------------- keyframe reduction

def vec_lerp(a, b, u):
    return tuple(x + (y - x) * u for x, y in zip(a, b))


def vec_dist(a, b):
    return math.sqrt(sum((x - y) ** 2 for x, y in zip(a, b)))


def quat_normalize(q):
    n = math.sqrt(sum(x * x for x in q))
    if n < 1e-12:
        return (0.0, 0.0, 0.0, 1.0)
    return tuple(x / n for x in q)


def quat_slerp(a, b, u):
    a = quat_normalize(a)
    b = quat_normalize(b)
    dot = sum(x * y for x, y in zip(a, b))
    if dot < 0.0:
        b = tuple(-x for x in b)
        dot = -dot
    # 幾乎同向退化為 nlerp。條件寫成 not(<) 讓 NaN(來源資料損壞)也走這裡:
    # 否則 min(1.0, nan) 會回傳 1.0,讓 theta=0、sin=0 而除以零
    if not (dot < 0.9995):
        return quat_normalize(vec_lerp(a, b, u))
    theta = math.acos(min(1.0, dot))
    s = math.sin(theta)
    if s < 1e-9:
        return quat_normalize(vec_lerp(a, b, u))
    wa = math.sin((1.0 - u) * theta) / s
    wb = math.sin(u * theta) / s
    return tuple(wa * x + wb * y for x, y in zip(a, b))


def quat_angle(a, b):
    """兩個旋轉之間的夾角 (radians)。"""
    a = quat_normalize(a)
    b = quat_normalize(b)
    dot = abs(sum(x * y for x, y in zip(a, b)))
    return 2.0 * math.acos(min(1.0, dot))


def nonfinite_anim_keys(c3b):
    """統計動畫中含 NaN/Inf 的關鍵幀:回傳 {骨頭名: 數量}。
    這種資料是 fbx-conv 匯出時就壞掉的,引擎播放時該骨頭姿勢未定義。"""
    bad = {}
    for anims in c3b.anims.values():
        for anim in anims:
            for n in anim.nodes:
                cnt = sum(1 for track in (n.rot, n.scale, n.trans)
                          for _, v in track
                          if any(not math.isfinite(x) for x in v))
                if cnt:
                    bad[n.bone] = bad.get(n.bone, 0) + cnt
    return bad


def rdp_reduce(keys, interp_fn, err_fn, tol):
    """Ramer–Douglas–Peucker:保留端點,遞迴保留偏差超過 tol 的關鍵幀。"""
    n = len(keys)
    if n <= 2:
        return list(keys)
    keep = [False] * n
    keep[0] = keep[-1] = True
    stack = [(0, n - 1)]
    while stack:
        a, b = stack.pop()
        if b - a < 2:
            continue
        ta, va = keys[a]
        tb, vb = keys[b]
        span = tb - ta
        worst_err = -1.0
        worst_i = -1
        for i in range(a + 1, b):
            t, v = keys[i]
            u = (t - ta) / span if span > 1e-12 else 0.0
            e = err_fn(v, interp_fn(va, vb, u))
            if e > worst_err:
                worst_err = e
                worst_i = i
        if worst_err > tol:
            keep[worst_i] = True
            stack.append((a, worst_i))
            stack.append((worst_i, b))
    return [k for k, f in zip(keys, keep) if f]


def reduce_animation(anim, c3b, rot_tol_rad, trans_tol, scale_tol):
    """回傳 (減幀前 key 數, 減幀後 key 數)。"""
    before = anim.keyframe_count()
    if c3b.has_anim_flags():
        # 三 channel 可獨立減幀
        for node in anim.nodes:
            node.rot = rdp_reduce(node.rot, quat_slerp, quat_angle, rot_tol_rad)
            node.scale = rdp_reduce(node.scale, vec_lerp, vec_dist, scale_tol)
            node.trans = rdp_reduce(node.trans, vec_lerp, vec_dist, trans_tol)
    else:
        # 0.3 格式:三 channel 綁在同一時間軸,整個 keyframe 一起判斷
        def interp(a, b, u):
            return (quat_slerp(a[0], b[0], u), vec_lerp(a[1], b[1], u), vec_lerp(a[2], b[2], u))

        def err(a, b):
            return max(quat_angle(a[0], b[0]) / rot_tol_rad,
                       vec_dist(a[1], b[1]) / scale_tol,
                       vec_dist(a[2], b[2]) / trans_tol)

        for node in anim.nodes:
            times = [t for t, _ in node.rot]
            combined = [(t, (node.rot[i][1], node.scale[i][1], node.trans[i][1]))
                        for i, t in enumerate(times)]
            kept = rdp_reduce(combined, interp, err, 1.0)
            node.rot = [(t, v[0]) for t, v in kept]
            node.scale = [(t, v[1]) for t, v in kept]
            node.trans = [(t, v[2]) for t, v in kept]
    return before, anim.keyframe_count()


# ------------------------------------------------------------- quantization

def quantize_floats(arr, keep_bits):
    """把 float32 尾數只保留高 keep_bits 位 (四捨五入),讓 gzip/zip 壓縮率更好。
    keep_bits=16 時相對誤差約 1/2^17 ≈ 0.0008%,肉眼不可見。"""
    drop = 23 - keep_bits
    if drop <= 0:
        return arr
    half = 1 << (drop - 1)
    mask = 0xFFFFFFFF ^ ((1 << drop) - 1)
    a = array("f", arr)
    if sys.byteorder == "big":
        a.byteswap()
    n = len(a)
    ints = list(struct.unpack("<%dI" % n, a.tobytes()))
    for i, v in enumerate(ints):
        exp = (v >> 23) & 0xFF
        if exp == 0xFF:  # inf / nan 不動
            continue
        rounded = (v + half) & mask
        if ((rounded >> 23) & 0xFF) == 0xFF:  # 進位進到 inf,退回截斷
            rounded = v & mask
        ints[i] = rounded
    out = array("f")
    out.frombytes(struct.pack("<%dI" % n, *ints))
    if sys.byteorder == "big":
        out.byteswap()
    return out


def quantize_tuple(t, keep_bits):
    return tuple(quantize_floats(array("f", t), keep_bits))


# ------------------------------------------------------------ strip attribs

STRIP_FORBIDDEN = ("POSITION",)
BLEND_ATTRS = ("BLEND_WEIGHT", "BLEND_INDEX")


def normalize_attr_name(name):
    n = name.strip().upper()
    if not n.startswith("VERTEX_ATTRIB_"):
        n = "VERTEX_ATTRIB_" + n
    return n


def strip_attributes(mesh, names):
    """從交錯頂點資料中移除指定屬性,回傳實際移除的屬性名列表。"""
    targets = {normalize_attr_name(n) for n in names}
    removed = [a.name for a in mesh.attribs if a.name.upper() in targets]
    if not removed:
        return []
    old_stride = mesh.stride()
    keep_ranges = []
    offset = 0
    for a in mesh.attribs:
        if a.name.upper() not in targets:
            keep_ranges.append((offset, a.size))
        offset += a.size
    mesh.attribs = [a for a in mesh.attribs if a.name.upper() not in targets]
    n_verts = len(mesh.vertices) // old_stride
    new = array("f")
    v = mesh.vertices
    for i in range(n_verts):
        base = i * old_stride
        for off, size in keep_ranges:
            new.extend(v[base + off: base + off + size])
    mesh.vertices = new
    return removed


# ------------------------------------------------------------------- verify

def sample_channel(keys, t, interp_fn):
    if not keys:
        return None
    if t <= keys[0][0]:
        return keys[0][1]
    if t >= keys[-1][0]:
        return keys[-1][1]
    lo, hi = 0, len(keys) - 1
    while hi - lo > 1:
        mid = (lo + hi) // 2
        if keys[mid][0] <= t:
            lo = mid
        else:
            hi = mid
    ta, va = keys[lo]
    tb, vb = keys[hi]
    u = (t - ta) / (tb - ta) if tb > ta else 0.0
    return interp_fn(va, vb, u)


def verify_animation(orig, reduced):
    """在原始所有 keytime + 中點取樣,回傳 (max_rot_deg, max_trans, max_scale)。"""
    max_rot = max_trans = max_scale = 0.0
    orig_nodes = {n.bone: n for n in orig.nodes}
    for rnode in reduced.nodes:
        onode = orig_nodes[rnode.bone]
        for okeys, rkeys, interp_fn, err_fn, kind in (
            (onode.rot, rnode.rot, quat_slerp, quat_angle, "rot"),
            (onode.scale, rnode.scale, vec_lerp, vec_dist, "scale"),
            (onode.trans, rnode.trans, vec_lerp, vec_dist, "trans"),
        ):
            if not okeys:
                continue
            times = [t for t, _ in okeys]
            samples = list(times)
            samples += [(times[i] + times[i + 1]) / 2 for i in range(len(times) - 1)]
            for t in samples:
                ov = sample_channel(okeys, t, interp_fn)
                rv = sample_channel(rkeys, t, interp_fn)
                if rv is None:
                    continue
                e = err_fn(ov, rv)
                if kind == "rot":
                    max_rot = max(max_rot, e)
                elif kind == "scale":
                    max_scale = max(max_scale, e)
                else:
                    max_trans = max(max_trans, e)
    return math.degrees(max_rot), max_trans, max_scale


# --------------------------------------------------------------------- info

def human(n):
    for unit in ("B", "KB", "MB"):
        if n < 1024 or unit == "MB":
            return "%.1f %s" % (n, unit) if unit != "B" else "%d B" % n
        n /= 1024.0
    return "%d" % n


def write_atomic(path, data):
    """先寫同資料夾的暫存檔,成功後才原子替換目標檔。
    寫入中途失敗(磁碟滿、拔碟)不會留下半毀的目標檔,對 --in-place 尤其重要。"""
    tmp = path + ".tmp~"
    try:
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def cmd_info(path):
    data = open(path, "rb").read()
    if data[:2] == b"\x1f\x8b":
        data = gzip.decompress(data)
        print("(gzip 壓縮檔,已解壓分析)")
    c = parse_c3b(data)
    print("檔案    : %s" % path)
    print("大小    : %s" % human(len(data)))
    print("版本    : %d.%d" % c.version)
    print("Sections: %d" % len(c.refs))
    print()
    print("%-4s %-18s %-30s %10s" % ("idx", "type", "id", "size"))
    for pos, i in enumerate(c.file_order):
        ref = c.refs[i]
        print("%-4d %-18s %-30s %10s" % (
            i, TYPE_NAMES.get(ref.type, str(ref.type)), ref.id[:30],
            human(len(c.raw_sections[i]))))
    for i, meshes in c.meshes.items():
        for mi, m in enumerate(meshes):
            n_verts = len(m.vertices) // m.stride() if m.stride() else 0
            print()
            print("[Mesh %d-%d] %d 頂點, stride %d floats (%s)" % (
                i, mi, n_verts, m.stride(),
                ", ".join("%s(%d)" % (a.name.replace("VERTEX_ATTRIB_", ""), a.size)
                          for a in m.attribs)))
            for p in m.parts:
                print("  part '%s': %d indices" % (p.id, len(p.indices)))
    for i, anims in c.anims.items():
        for anim in anims:
            print()
            print("[Animation] id='%s' 長度 %.2fs, %d 骨骼, %d 關鍵幀 (rot+scale+trans)" % (
                anim.id, anim.total_time, len(anim.nodes), anim.keyframe_count()))


# ----------------------------------------------------------------- compress

def process_file(path, args):
    orig_data = open(path, "rb").read()
    c = parse_c3b(orig_data)

    report = ["%s (版本 %d.%d, %s)" % (os.path.basename(path), c.version[0],
                                        c.version[1], human(len(orig_data)))]

    # 保留一份原始動畫供 --verify 比對
    originals = None
    if args.verify and not args.no_anim_reduce:
        originals = {}
        for i, anims in c.anims.items():
            for anim in anims:
                snap = Animation(anim.id, anim.total_time)
                for n in anim.nodes:
                    sn = NodeAnim(n.bone)
                    sn.rot, sn.scale, sn.trans = list(n.rot), list(n.scale), list(n.trans)
                    snap.nodes.append(sn)
                originals[(i, anim.id)] = snap

    # 1. 移除頂點屬性
    if args.strip:
        names = [s for s in args.strip.split(",") if s.strip()]
        for n in names:
            if any(f in normalize_attr_name(n) for f in STRIP_FORBIDDEN):
                raise SystemExit("錯誤: 不可移除 %s" % normalize_attr_name(n))
        has_skin = any(r.type == TYPE_MESHSKIN for r in c.refs)
        for i, meshes in c.meshes.items():
            for m in meshes:
                removed = strip_attributes(m, names)
                for rn in removed:
                    if has_skin and any(b in rn.upper() for b in BLEND_ATTRS):
                        report.append("  [警告] 移除了 %s 但檔案含 MESHSKIN,骨骼蒙皮會失效!" % rn)
                    else:
                        report.append("  - 移除頂點屬性 %s" % rn)

    # 2. 動畫關鍵幀精簡
    if not args.no_anim_reduce:
        rot_tol_rad = math.radians(args.rot_tol)
        total_before = total_after = 0
        for i, anims in c.anims.items():
            for anim in anims:
                b, a = reduce_animation(anim, c, rot_tol_rad, args.trans_tol, args.scale_tol)
                total_before += b
                total_after += a
        if total_before:
            report.append("  - 關鍵幀 %d → %d (-%.1f%%)" % (
                total_before, total_after,
                100.0 * (total_before - total_after) / total_before))

    # 3. 浮點量化
    if args.quantize:
        for i, meshes in c.meshes.items():
            for m in meshes:
                m.vertices = quantize_floats(m.vertices, args.quantize)
        for i, anims in c.anims.items():
            for anim in anims:
                for n in anim.nodes:
                    n.rot = [(t, quat_normalize(quantize_tuple(v, args.quantize))) for t, v in n.rot]
                    n.scale = [(t, quantize_tuple(v, args.quantize)) for t, v in n.scale]
                    n.trans = [(t, quantize_tuple(v, args.quantize)) for t, v in n.trans]
        report.append("  - 浮點量化: 保留 %d bits 尾數" % args.quantize)

    out_data = serialize_c3b(c)

    # 驗證:重新解析 + 動畫誤差取樣
    reparsed = parse_c3b(out_data)
    assert reparsed.version == c.version
    if originals:
        worst = (0.0, 0.0, 0.0)
        for i, anims in reparsed.anims.items():
            for anim in anims:
                key = (i, anim.id)
                if key in originals:
                    r, t, s = verify_animation(originals[key], anim)
                    worst = (max(worst[0], r), max(worst[1], t), max(worst[2], s))
        report.append("  - 驗證取樣最大誤差: 旋轉 %.4f° / 位移 %.6f / 縮放 %.6f" % worst)

    # 輸出
    if args.output:
        if os.path.isdir(args.output) or args.output.endswith(("/", "\\")) or len(args.inputs_resolved) > 1:
            os.makedirs(args.output, exist_ok=True)
            out_path = os.path.join(args.output, os.path.basename(path))
        else:
            out_path = args.output
    elif args.in_place:
        out_path = path
    else:
        root, ext = os.path.splitext(path)
        out_path = root + ".opt" + ext

    results = []
    if args.gzip:
        gz_data = gzip.compress(out_data, compresslevel=9, mtime=0)
        gz_path = out_path + ".gz"
        write_atomic(gz_path, gz_data)
        results.append((gz_path, len(gz_data)))
        if args.keep_plain:
            write_atomic(out_path, out_data)
            results.append((out_path, len(out_data)))
    else:
        write_atomic(out_path, out_data)
        results.append((out_path, len(out_data)))

    for p, size in results:
        report.append("  => %s  %s → %s (%.1f%%)" % (
            p, human(len(orig_data)), human(size), 100.0 * size / len(orig_data)))
    print("\n".join(report))
    print()


def collect_inputs(inputs, recursive):
    files = []
    for p in inputs:
        if os.path.isdir(p):
            if recursive:
                for root, _, names in os.walk(p):
                    files += [os.path.join(root, n) for n in names if n.lower().endswith(".c3b")]
            else:
                files += [os.path.join(p, n) for n in sorted(os.listdir(p))
                          if n.lower().endswith(".c3b")]
        else:
            files.append(p)
    return files


def main():
    ap = argparse.ArgumentParser(description="Cocos2d-x C3B 模型壓縮工具")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_info = sub.add_parser("info", help="顯示 c3b 檔案結構與統計")
    p_info.add_argument("input")

    p_c = sub.add_parser("compress", help="優化並壓縮 c3b")
    p_c.add_argument("inputs", nargs="+", help="c3b 檔或資料夾")
    p_c.add_argument("-o", "--output", help="輸出檔名或資料夾 (預設: 原檔名.opt.c3b)")
    p_c.add_argument("--in-place", action="store_true", help="直接覆寫原檔")
    p_c.add_argument("-r", "--recursive", action="store_true", help="遞迴處理資料夾")
    p_c.add_argument("--gzip", action="store_true",
                     help="輸出 .c3b.gz (遊戲載入端需解壓,見 cpp/ 範例)")
    p_c.add_argument("--keep-plain", action="store_true", help="搭配 --gzip 時也輸出未 gzip 的 c3b")
    p_c.add_argument("--no-anim-reduce", action="store_true", help="停用動畫關鍵幀精簡")
    p_c.add_argument("--rot-tol", type=float, default=0.05, help="旋轉容差,度 (預設 0.05)")
    p_c.add_argument("--trans-tol", type=float, default=0.001, help="位移容差,模型單位 (預設 0.001)")
    p_c.add_argument("--scale-tol", type=float, default=0.0001, help="縮放容差 (預設 0.0001)")
    p_c.add_argument("--quantize", type=int, metavar="BITS", default=0,
                     help="浮點尾數保留位數 1-23,建議 16;可大幅提升 gzip/APK 壓縮率 (預設關閉)")
    p_c.add_argument("--strip", metavar="ATTRS",
                     help="移除頂點屬性,逗號分隔,如 TANGENT,BINORMAL,TEX_COORD1")
    p_c.add_argument("--verify", action="store_true", help="輸出後取樣比對動畫誤差")

    args = ap.parse_args()

    if args.cmd == "info":
        cmd_info(args.input)
        return

    if args.quantize and not (1 <= args.quantize <= 23):
        raise SystemExit("--quantize 需在 1-23 之間")

    files = collect_inputs(args.inputs, args.recursive)
    if not files:
        raise SystemExit("找不到任何 .c3b 檔")
    args.inputs_resolved = files
    for f in files:
        process_file(f, args)


if __name__ == "__main__":
    main()
