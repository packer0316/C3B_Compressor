# C3B Compress — Cocos2d-x C3B 模型壓縮工具

純 Python 標準庫 (3.7+),不需安裝任何套件。格式實作依據 cocos2d-x
`CCBundle3D.cpp`(3.x / 4.x 相同),支援 c3b 版本 0.3 以上(fbx-conv 產出皆是)。

## 要不要改 Code?一張表看懂

| 功能 | 效果 | 遊戲要改 code? |
|---|---|---|
| 動畫關鍵幀精簡 | c3b 直接變小(骨骼動畫模型通常最有感),載入更快、記憶體更省 | **不用** |
| 移除冗餘頂點屬性 `--strip` | c3b 直接變小 | **不用** |
| 浮點量化 `--quantize` | c3b 本身大小不變,但 **APK/IPA/熱更新 zip 壓縮率大幅提升** | **不用** |
| 外掛 gzip `--gzip` | 磁碟佔用與熱更新下載量最小 | **要**(擇一:加 1 個 header 檔,或改引擎 1 處) |

前三項的輸出仍是標準 c3b,`Sprite3D::create()` / `Animation3D::create()` 照常載入。

## 快速開始

### 圖形介面(建議)

雙擊 **`啟動C3B壓縮工具.bat`** 即可開啟 GUI(`c3b_gui.py`,同樣純標準庫):

- **直接拖曳檔案或資料夾進視窗**即可載入,子資料夾會自動遞迴掃描 *.c3b
  (Windows 原生拖放,一樣不需安裝任何套件)
- 加入檔案 / 整個資料夾批次處理,雙擊清單項目可檢視檔案結構
- 點欄位標題可依**檔名 / 位置 / 檔案大小 / 狀態 / 壓縮率排序**,自動去除重複檔
- 右側面板設定減幀容差、量化位數、屬性移除、gzip 與輸出位置
  (設定區可用滾輪捲動,開始/停止按鈕固定在底部)
- **多核心並行壓縮**(自動用 CPU 核心數 - 1 個處理程序),大批次也不卡 UI
- 即時顯示每檔壓縮率、總檔數與總大小、日誌與動畫誤差驗證結果,可中途停止

### 命令列

```bash
# 看檔案結構、頂點/動畫統計
python c3b_tool.py info model.c3b

# 推薦組合:減幀 + 量化(不用改 code)
python c3b_tool.py compress model.c3b --quantize 16 --verify

# 整個資料夾批次處理,輸出到 build/
python c3b_tool.py compress res/models -r --quantize 16 -o build/

# 最大壓縮:再外掛 gzip(遊戲端要解壓,見下方)
python c3b_tool.py compress model.c3b --quantize 16 --gzip
```

## 指令參數

```
compress <inputs...>
  -o, --output PATH     輸出檔或資料夾(預設: 原檔名.opt.c3b)
  --in-place            直接覆寫原檔
  -r, --recursive       遞迴處理資料夾
  --gzip                輸出 .c3b.gz
  --keep-plain          搭配 --gzip 同時輸出未壓縮版
  --no-anim-reduce      停用關鍵幀精簡
  --rot-tol DEG         旋轉容差,度        (預設 0.05)
  --trans-tol UNITS     位移容差,模型單位  (預設 0.001)
  --scale-tol X         縮放容差            (預設 0.0001)
  --quantize BITS       float 尾數保留位數,建議 16(預設關閉)
  --strip ATTRS         移除頂點屬性,如 TANGENT,BINORMAL,TEX_COORD1
  --verify              輸出後取樣比對動畫最大誤差
```

### 各功能說明

**關鍵幀精簡** — fbx-conv 匯出時通常每幀都烘焙一個 keyframe(30fps 的 3 秒動畫
= 每根骨頭 90 幀 × 旋轉/位移/縮放三軌)。引擎播放時本來就會在 keyframe 之間做
線性插值,所以「插值可以還原的幀」全是冗餘。本工具用 RDP 演算法把它們刪掉,
誤差保證在容差內(旋轉用四元數 slerp 夾角、位移/縮放用歐氏距離)。實務上常見
50%~95% 的幀可刪。容差調大檔案更小,建議先用預設值,遊戲裡實際看動畫再調。

**浮點量化** — 把 float32 尾數低位四捨五入歸零(`--quantize 16` 相對誤差約
0.0008%,肉眼不可見)。c3b 檔大小不變,但資料的位元型態變規則,zip/gzip 壓縮率
明顯提升——APK 本身就是 zip,所以就算不用 `--gzip`,安裝包也會變小。

**移除頂點屬性** — shader 沒用到的屬性(常見:TANGENT、BINORMAL、第二套
TEX_COORD1、頂點色)可直接刪除。注意:含骨骼蒙皮的模型不要刪 BLEND_WEIGHT /
BLEND_INDEX,工具偵測到會警告。

**gzip** — 檔案最小,但 cocos2d-x 不會自動解壓 c3b,需要下面二選一。

## .c3b.gz 的遊戲端接法(二選一)

### A. 免改引擎:加一個 header 檔(建議)

把 [cpp/C3BGzipLoader.h](cpp/C3BGzipLoader.h) 放進你的 `Classes/`:

```cpp
#include "C3BGzipLoader.h"

auto sprite = Sprite3D::create(C3BGzipLoader::resolve("models/orc.c3b.gz"));
auto anim   = Animation3D::create(C3BGzipLoader::resolve("models/orc.c3b.gz"));
```

第一次載入解壓到 writable path 快取,之後零開銷。非 `.gz` 路徑原樣返回,
所以可以把所有載入點統一包起來。熱更新後建議呼叫 `C3BGzipLoader::clearCache()`。

### B. 改引擎一處:檔名不變、內容變 gzip

照 [cpp/Bundle3D_gzip_patch.md](cpp/Bundle3D_gzip_patch.md) 在
`Bundle3D::loadBinary()` 加 8 行 gzip 偵測,之後 `.c3b` 檔內容直接換成 gzip,
遊戲層完全不用改,對熱更新最友善(檔名不變)。

## 建議的美術資源 pipeline

```
FBX → fbx-conv → model.c3b
      → python c3b_tool.py compress model.c3b --quantize 16 --verify -o build/
      →(要熱更新省流量再加 --gzip)
      → 打包進遊戲
```

## 測試

```bash
python tests/test_c3b_tool.py
```

會合成版本 0.3 / 0.4 / 0.6 的 c3b 做:byte-identical roundtrip、減幀誤差取樣
驗證、strip 資料正確性、量化壓縮率、CLI 整合測試(共 67 項)。

## 限制與注意事項

- 不支援 c3b 版本 0.1 / 0.2(非常舊的 fbx-conv 產物,請重轉)與 `.c3t` 文字格式。
- 首次導入時,務必在遊戲裡實際播放動畫確認品質,再批次處理全部資源。
- `--in-place` 會覆寫原檔,請先確認原始 FBX/c3b 有留底。
- 減幀對「本來就手 key、幀數很少」的動畫效果有限;對 fbx-conv 烘焙輸出效果最好。
