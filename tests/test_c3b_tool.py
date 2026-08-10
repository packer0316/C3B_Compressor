#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
c3b_tool 自我測試:
1. 依 CCBundle3D.cpp 格式合成 c3b 檔 (版本 0.3 / 0.4 / 0.6)
2. parse → serialize 必須 byte-identical (無損 roundtrip)
3. 關鍵幀精簡後,取樣誤差必須在容差內
4. strip attribute 後頂點資料必須正確
5. 量化 + gzip 後可解壓且可重新解析

執行: python tests/test_c3b_tool.py
"""

import gzip
import math
import os
import struct
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from c3b_tool import (
    C3B, Writer, parse_c3b, serialize_c3b, reduce_animation,
    verify_animation, strip_attributes, quantize_floats,
    Animation, NodeAnim, MAGIC, TYPE_NODE, TYPE_MATERIAL, TYPE_MESH,
    TYPE_ANIMATIONS, TYPE_MESHSKIN,
)

PASS = 0
FAIL = 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("  [PASS] %s" % name)
    else:
        FAIL += 1
        print("  [FAIL] %s %s" % (name, detail))


# ------------------------------------------------------- synthetic c3b file

def build_mesh_blob(has_aabb):
    w = Writer()
    w.u32(1)  # mesh count
    attribs = [(3, "GL_FLOAT", "VERTEX_ATTRIB_POSITION"),
               (3, "GL_FLOAT", "VERTEX_ATTRIB_NORMAL"),
               (2, "GL_FLOAT", "VERTEX_ATTRIB_TEX_COORD"),
               (3, "GL_FLOAT", "VERTEX_ATTRIB_TANGENT")]
    w.u32(len(attribs))
    for size, gltype, name in attribs:
        w.u32(size)
        w.string(gltype)
        w.string(name)
    n_verts = 100
    stride = 11
    verts = []
    for i in range(n_verts):
        a = i * 0.13
        verts += [math.sin(a), math.cos(a), a * 0.1,      # position
                  0.0, 1.0, 0.0,                           # normal
                  i / 99.0, 1.0 - i / 99.0,                # uv
                  1.0, 0.0, 0.0]                           # tangent
    w.u32(len(verts))
    w.f32s(verts)
    w.u32(1)  # part count
    w.string("part0")
    indices = [(i, i + 1, i + 2) for i in range(0, n_verts - 2, 3)]
    flat = [x for tri in indices for x in tri]
    w.u32(len(flat))
    w.u16s(flat)
    if has_aabb:
        w.f32s([-1.0, -1.0, 0.0, 1.0, 1.0, 1.3])
    return w.bytes(), verts, flat


def make_anim_keys(n_frames, fps=30.0):
    """製造大量可被線性插值還原的關鍵幀 (模擬 fbx-conv 每幀烘焙的輸出)。"""
    keys = []
    for f in range(n_frames):
        t = f / fps
        # 旋轉:繞 Y 軸緩慢轉動 (piecewise,前半線性角速度 → 高度可精簡)
        ang = t * 0.5 if t < 1.0 else 0.5 + (t - 1.0) * 1.5
        rot = (0.0, math.sin(ang / 2), 0.0, math.cos(ang / 2))
        scale = (1.0, 1.0, 1.0)                       # 常數 → 幾乎全可刪
        trans = (t * 2.0, 3.0 if t < 1.0 else 3.0 + (t - 1.0), 0.0)  # 分段線性
        keys.append((t, rot, scale, trans))
    return keys


def build_anim_blob(version, anim_id, n_frames):
    has_flags = version not in ((0, 1), (0, 2), (0, 3))
    multi = version in ((0, 3), (0, 4))
    keys = make_anim_keys(n_frames)
    w = Writer()
    if multi:
        w.u32(1)  # anim count
    w.string(anim_id)
    w.f32(keys[-1][0])  # totalTime
    w.u32(2)  # bone count
    for bone in ("bone_root", "bone_arm"):
        w.string(bone)
        w.u32(len(keys))
        for t, rot, scale, trans in keys:
            w.f32(t)
            if has_flags:
                w.u8(0x07)
            w.f32s(rot)
            w.f32s(scale)
            w.f32s(trans)
    return w.bytes(), keys


def build_c3b(version):
    has_aabb = version not in ((0, 3), (0, 4), (0, 5))
    mesh_blob, verts, indices = build_mesh_blob(has_aabb)
    anim_blob, keys = build_anim_blob(version, "Take 001", 90)
    node_blob = b"\x00" * 64      # NODE section 內容對本工具是黑盒,原樣保留即可
    mat_blob = b"\x11" * 32

    anim_ref_id = "Take 001" if version in ((0, 3), (0, 4)) else "Take 001animation"
    sections = [("scene_node", TYPE_NODE, node_blob),
                ("material_0", TYPE_MATERIAL, mat_blob),
                ("mesh_0", TYPE_MESH, mesh_blob),
                (anim_ref_id, TYPE_ANIMATIONS, anim_blob)]

    header = 4 + 2 + 4
    for rid, _, _ in sections:
        header += 4 + len(rid.encode()) + 4 + 4

    w = Writer()
    w.raw(MAGIC)
    w.u8(version[0])
    w.u8(version[1])
    w.u32(len(sections))
    pos = header
    for rid, rtype, blob in sections:
        w.string(rid)
        w.u32(rtype)
        w.u32(pos)
        pos += len(blob)
    for _, _, blob in sections:
        w.raw(blob)
    return w.bytes(), verts, indices, keys


# -------------------------------------------------------------------- tests

def test_version(version):
    print("== 版本 %d.%d ==" % version)
    data, verts, indices, keys = build_c3b(version)

    # 1. 無損 roundtrip
    c = parse_c3b(data)
    out = serialize_c3b(c)
    check("parse→serialize byte-identical roundtrip", out == data,
          "(len %d vs %d)" % (len(out), len(data)))

    # 2. 解析內容正確
    mesh = list(c.meshes.values())[0][0]
    check("頂點數正確", len(mesh.vertices) == len(verts))
    check("頂點值正確", all(abs(a - b) < 1e-6 for a, b in
                             zip(mesh.vertices, [struct.unpack('<f', struct.pack('<f', v))[0] for v in verts])))
    check("index 正確", list(mesh.parts[0].indices) == indices)
    anims = list(c.anims.values())[0]
    check("動畫 id 正確", anims[0].id == "Take 001")
    check("關鍵幀數正確 (2 骨 × 90 幀 × 3 channel)",
          anims[0].keyframe_count() == 2 * 90 * 3)

    # 3. 關鍵幀精簡 + 誤差驗證
    orig = Animation(anims[0].id, anims[0].total_time)
    for n in anims[0].nodes:
        sn = NodeAnim(n.bone)
        sn.rot, sn.scale, sn.trans = list(n.rot), list(n.scale), list(n.trans)
        orig.nodes.append(sn)

    before, after = reduce_animation(anims[0], c, math.radians(0.05), 0.001, 0.0001)
    check("關鍵幀有效精簡 (%d → %d)" % (before, after), after < before * 0.5,
          "(減幀率不足)")
    rot_deg, trans_e, scale_e = verify_animation(orig, anims[0])
    check("旋轉取樣誤差 %.5f° <= 0.05°" % rot_deg, rot_deg <= 0.05 + 1e-6)
    check("位移取樣誤差 %.6f <= 0.001" % trans_e, trans_e <= 0.001 + 1e-9)
    check("縮放取樣誤差 %.6f <= 0.0001" % scale_e, scale_e <= 0.0001 + 1e-9)

    # 4. 精簡後 serialize → reparse 一致
    out2 = serialize_c3b(c)
    c2 = parse_c3b(out2)
    anims2 = list(c2.anims.values())[0]
    check("精簡後 reparse 關鍵幀數一致",
          anims2[0].keyframe_count() == anims[0].keyframe_count())
    check("精簡後檔案有變小", len(out2) < len(data))

    # 5. strip TANGENT
    removed = strip_attributes(mesh, ["TANGENT"])
    check("strip 回報正確", removed == ["VERTEX_ATTRIB_TANGENT"])
    check("stride 由 11 變 8", mesh.stride() == 8)
    n_verts = 100
    ok = True
    for i in range(n_verts):
        got = mesh.vertices[i * 8: i * 8 + 8]
        want = verts[i * 11: i * 11 + 8]
        if any(abs(a - b) > 1e-6 for a, b in zip(got, want)):
            ok = False
            break
    check("strip 後 position/normal/uv 資料不變", ok)
    out3 = serialize_c3b(c)
    c3 = parse_c3b(out3)
    m3 = list(c3.meshes.values())[0][0]
    check("strip 後 reparse stride 一致", m3.stride() == 8)
    check("strip 後其他 section 原樣保留",
          c3.raw_sections[0] == c.raw_sections[0] and c3.raw_sections[1] == c.raw_sections[1])

    # 6. 量化 + gzip
    q = quantize_floats(mesh.vertices, 16)
    max_rel = 0.0
    for a, b in zip(q, mesh.vertices):
        if abs(b) > 1e-6:
            max_rel = max(max_rel, abs(a - b) / abs(b))
    check("量化 16 bits 相對誤差 %.2e < 1e-4" % max_rel, max_rel < 1e-4)
    mesh.vertices = q
    out4 = serialize_c3b(c)
    gz_plain = gzip.compress(out2, 9)
    gz_quant = gzip.compress(out4, 9)
    check("量化後 gzip 更小 (%d vs %d)" % (len(gz_quant), len(gz_plain)),
          len(gz_quant) <= len(gz_plain))
    check("gzip 解壓後可重新解析", parse_c3b(gzip.decompress(gz_quant)).version == version)
    print()


def test_cli():
    """整條 CLI 流程實測。"""
    import subprocess
    print("== CLI 整合測試 ==")
    tmp = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_tmp")
    os.makedirs(tmp, exist_ok=True)
    src = os.path.join(tmp, "model.c3b")
    data, _, _, _ = build_c3b((0, 4))
    with open(src, "wb") as f:
        f.write(data)
    tool = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "c3b_tool.py")
    env = dict(os.environ, PYTHONIOENCODING="utf-8")

    r = subprocess.run([sys.executable, tool, "info", src],
                       capture_output=True, text=True, encoding="utf-8", env=env)
    check("cli info 執行成功", r.returncode == 0, r.stderr[:200])

    r = subprocess.run([sys.executable, tool, "compress", src,
                        "--quantize", "16", "--gzip", "--keep-plain", "--verify"],
                       capture_output=True, text=True, encoding="utf-8", env=env)
    check("cli compress 執行成功", r.returncode == 0, r.stderr[:200])
    opt = os.path.join(tmp, "model.opt.c3b")
    gz = opt + ".gz"
    check("輸出 model.opt.c3b", os.path.isfile(opt))
    check("輸出 model.opt.c3b.gz", os.path.isfile(gz))
    if os.path.isfile(opt) and os.path.isfile(gz):
        plain = open(opt, "rb").read()
        check("gz 內容與 plain 一致", gzip.decompress(open(gz, "rb").read()) == plain)
        check("優化後比原始小: %d → %d (gz %d)" % (
            len(data), len(plain), os.path.getsize(gz)),
            len(plain) < len(data) and os.path.getsize(gz) < len(plain))
        c = parse_c3b(plain)
        check("引擎格式可解析 (版本/sections 完整)",
              c.version == (0, 4) and len(c.refs) == 4)
    print()


def test_nan_animation():
    """來源資料含 NaN 關鍵幀時(fbx-conv 匯出損壞),減幀/驗證不得崩潰。
    迴歸:min(1.0, nan) 回傳 1.0 會讓 quat_slerp 除以零。"""
    from c3b_tool import quat_slerp, nonfinite_anim_keys
    print("== NaN 動畫資料 ==")
    nan = float("nan")

    try:
        q = quat_slerp((nan, nan, nan, nan), (0.0, 0.0, 0.0, 1.0), 0.5)
        check("quat_slerp 含 NaN 不崩潰", len(q) == 4)
    except ZeroDivisionError:
        check("quat_slerp 含 NaN 不崩潰", False, "ZeroDivisionError")

    # 造一條含 NaN 的旋轉軌,跑完整減幀 + 誤差驗證流程
    anim = Animation("nan_take", 1.0)
    node = NodeAnim("bad_bone")
    for i in range(10):
        t = i / 9.0
        v = (nan,) * 4 if i in (3, 4) else (0.0, 0.0, 0.0, 1.0)
        node.rot.append((t, v))
        node.scale.append((t, (1.0, 1.0, 1.0)))
        node.trans.append((t, (0.0, 0.0, 0.0)))
    anim.nodes.append(node)

    snap = Animation(anim.id, anim.total_time)
    sn = NodeAnim(node.bone)
    sn.rot, sn.scale, sn.trans = list(node.rot), list(node.scale), list(node.trans)
    snap.nodes.append(sn)

    class FakeC3B:
        @staticmethod
        def has_anim_flags():
            return True

    try:
        reduce_animation(anim, FakeC3B, math.radians(0.05), 0.001, 0.0001)
        verify_animation(snap, anim)
        check("減幀 + 驗證含 NaN 軌道不崩潰", True)
    except ZeroDivisionError:
        check("減幀 + 驗證含 NaN 軌道不崩潰", False, "ZeroDivisionError")

    bad = nonfinite_anim_keys(type("C", (), {"anims": {0: [snap]}})())
    check("nonfinite_anim_keys 找到壞骨頭", bad.get("bad_bone", 0) == 2, str(bad))
    print()


if __name__ == "__main__":
    for v in ((0, 3), (0, 4), (0, 6)):
        test_version(v)
    test_cli()
    test_nan_animation()
    print("結果: %d passed, %d failed" % (PASS, FAIL))
    sys.exit(1 if FAIL else 0)
