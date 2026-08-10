/****************************************************************************
 C3BGzipLoader.h — 讓 cocos2d-x 載入 gzip 壓縮的 .c3b.gz 模型 (免改引擎版)

 用法 (把本檔放進 Classes/ 即可,header-only):

     #include "C3BGzipLoader.h"

     auto sprite = cocos2d::Sprite3D::create(
         C3BGzipLoader::resolve("models/orc.c3b.gz"));

     auto anim = cocos2d::Animation3D::create(
         C3BGzipLoader::resolve("models/orc.c3b.gz"));

 原理:第一次載入時解壓到 writable path 的 c3b_cache/,之後直接用快取。
 傳入的路徑不是 .gz 結尾時原樣返回,所以可以把所有載入點都包起來。

 快取檔名帶有 gz 檔大小,熱更新換檔後 (大小改變) 會自動重新解壓;
 若要保險,熱更新完成後呼叫 C3BGzipLoader::clearCache()。

 適用 cocos2d-x 3.x 與 4.x。
 ****************************************************************************/
#pragma once

#include <string>
#include <algorithm>
#include "cocos2d.h"
#include "base/ZipUtils.h"

class C3BGzipLoader
{
public:
    /// 把 .c3b.gz 路徑轉成可直接餵給 Sprite3D::create 的解壓後路徑
    static std::string resolve(const std::string& path)
    {
        if (path.size() < 3 || path.compare(path.size() - 3, 3, ".gz") != 0)
            return path;  // 不是 gz,原樣返回

        auto* fu = cocos2d::FileUtils::getInstance();
        const std::string full = fu->fullPathForFilename(path);
        if (full.empty())
        {
            CCLOG("C3BGzipLoader: file not found: %s", path.c_str());
            return path;
        }

        cocos2d::Data gzData = fu->getDataFromFile(full);
        if (gzData.isNull())
            return path;

        // 快取檔名 = 原路徑(去斜線) + gz 大小,來源更新後大小改變即重解壓
        std::string base = path.substr(0, path.size() - 3);  // 去掉 ".gz" → xxx.c3b
        std::replace(base.begin(), base.end(), '/', '_');
        std::replace(base.begin(), base.end(), '\\', '_');
        const std::string cacheDir = fu->getWritablePath() + "c3b_cache/";
        const std::string cachePath = cacheDir + std::to_string((long long)gzData.getSize()) + "_" + base;

        if (!fu->isFileExist(cachePath))
        {
            unsigned char* out = nullptr;
            const ssize_t outLen = cocos2d::ZipUtils::inflateMemory(
                gzData.getBytes(), gzData.getSize(), &out);
            if (outLen <= 0 || out == nullptr)
            {
                CCLOG("C3BGzipLoader: inflate failed: %s", path.c_str());
                if (out) free(out);
                return path;
            }
            if (!fu->isDirectoryExist(cacheDir))
                fu->createDirectory(cacheDir);

            cocos2d::Data plain;
            plain.fastSet(out, outLen);  // ZipUtils 用 malloc 配置,Data 以 free 釋放,可直接接管
            if (!fu->writeDataToFile(plain, cachePath))
            {
                CCLOG("C3BGzipLoader: write cache failed: %s", cachePath.c_str());
                return path;
            }
        }
        return cachePath;
    }

    /// 清除解壓快取 (建議熱更新完成後呼叫一次)
    static void clearCache()
    {
        auto* fu = cocos2d::FileUtils::getInstance();
        fu->removeDirectory(fu->getWritablePath() + "c3b_cache/");
    }
};
