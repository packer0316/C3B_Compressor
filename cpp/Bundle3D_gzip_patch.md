# 引擎修改版:讓 Bundle3D 直接支援 gzip 的 c3b

如果你不想在遊戲層包 `C3BGzipLoader::resolve()`,可以改引擎一處,
之後 **檔名維持 `.c3b` 不變、內容換成 gzip 壓縮**,`Sprite3D::create("model.c3b")`
照常呼叫,遊戲層一行都不用改。這對熱更新特別方便(檔名不變,下載量變小)。

代價:每次載入都要在記憶體解壓一次(免改引擎版是解壓一次存快取)。

## 修改位置

檔案:`cocos/3d/CCBundle3D.cpp`(cocos2d-x 3.x 與 4.x 皆同)

1. 檔頭加 include:

```cpp
#include "base/ZipUtils.h"
```

2. 找到 `Bundle3D::loadBinary()`,在讀入檔案之後、初始化 reader 之前插入解壓判斷:

```cpp
bool Bundle3D::loadBinary(const std::string& path)
{
    clear();

    // get file data
    _binaryBuffer.clear();
    _binaryBuffer = FileUtils::getInstance()->getDataFromFile(path);
    if (_binaryBuffer.isNull())
    {
        clear();
        CCLOG("warning: Failed to read file: %s", path.c_str());
        return false;
    }

    // ===== 新增:偵測 gzip magic (0x1f 0x8b),自動解壓 =====
    if (_binaryBuffer.getSize() > 2)
    {
        const unsigned char* bytes = _binaryBuffer.getBytes();
        if (bytes[0] == 0x1f && bytes[1] == 0x8b)
        {
            unsigned char* inflated = nullptr;
            ssize_t inflatedLen = ZipUtils::inflateMemory(
                _binaryBuffer.getBytes(), _binaryBuffer.getSize(), &inflated);
            if (inflatedLen <= 0 || inflated == nullptr)
            {
                clear();
                CCLOG("warning: Failed to inflate gzip c3b: %s", path.c_str());
                if (inflated) free(inflated);
                return false;
            }
            _binaryBuffer.fastSet(inflated, inflatedLen);
        }
    }
    // ===== 新增結束 =====

    // Initialise bundle reader
    _binaryReader.init( (char*)_binaryBuffer.getBytes(),  _binaryBuffer.getSize() );
    ...
}
```

## 搭配工具的用法

```bash
# 產出 gzip 內容但保留 .c3b 檔名 (先 compress 再自行改名),或直接:
python c3b_tool.py compress model.c3b --quantize 16 --gzip -o build/model.c3b
ren build\model.c3b.gz model.c3b
```

引擎會靠 magic number 自動判斷,壓縮與未壓縮的 c3b 可以混用。
