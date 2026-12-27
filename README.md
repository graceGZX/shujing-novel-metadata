# Novel Metadata Catalog（中文网文海报墙 · 类 TMDB 元数据仓库）

这是一个**纯书目元数据与静态海报墙仓库**（不含任何受版权保护的小说正文），用于为 iOS 端“类 Rex 小说阅读器”提供开箱即用的：
1. **默认中文热门网文海报墙**（`home.json` + 3:4 高清 WebP 封面 + 封面主色氛围渐变）
2. **离线轻量刮削索引**（`catalog.json.gz`，供 iOS 客户端本地毫秒级匹配 WebDAV / 本地 TXT / EPUB 封面与简介）
3. **公版经典直读入口**（满足新用户零配置试读与 App Store 合规演示）

---

## 目录结构

```text
novel-metadata/
├── schemas/                 # JSON Schema 协议规范（book.schema.json / home.schema.json）
├── data/
│   ├── books.json           # 书目种子库（书名、别名、作者、字数、标签、简介、系列）
│   ├── series.json          # 系列宇宙合集（如诡秘系列、凡人系列、遮天三部曲）
│   └── sections.json        # 首页海报墙栏目编排（Hero 轮播、榜单、合集、题材分区）
├── raw_covers/              # 放入真实封面图（按 {book.id}.jpg/.png/.webp 命名）
├── scripts/
│   ├── build.py             # 核心构建脚本：校验 + 封面转 600x800 WebP + 主色提取 + 产物生成
│   └── enrich_metadata.py   # 可选脚本：从 Bangumi 等合法公开 API 拉取元数据/封面
├── swift/
│   └── CatalogModels.swift  # 直接拖进 Xcode 的 iOS SwiftUI Codable 模型与本地刮削匹配器
├── .github/workflows/       # GitHub Actions 每日定时构建并发布到 GitHub Pages / CDN
└── dist/                    # 构建输出（可直接同步到 Cloudflare R2 / OSS / GitHub Pages）
```

---

## 快速开始

### 1. 运行构建
```bash
python3 scripts/build.py
```

指定线上 CDN 域名构建（发布到 Cloudflare R2 / GitHub Pages 时使用）：
```bash
python3 scripts/build.py --cdn-base https://cdn.yourapp.com
```

### 2. 本地查看海报墙预览
构建完成后直接用浏览器打开 `dist/preview.html`，即可预览：
- 暗黑风格海报墙（Hero 大卡、带排名的热门网文榜、系列宇宙合集、公版直读）
- 点击任意封面弹出 **封面主色渐变详情页**
- 顶部输入框可实时测试 **本地乱名 TXT 刮削**（例如输入 `[精校全本]诡秘之主-爱潜水的乌贼.txt`）

### 3. 替换真实高清封面
把真实封面图片按 `id` 放进 `raw_covers/` 目录，例如：
```text
raw_covers/cn_guimi_zhizhu.jpg
raw_covers/cn_fanren_xiuxian.png
```
重新运行 `python3 scripts/build.py`：
- 脚本会自动按 **3:4 (`600×800`)** 居中裁切并压缩为 WebP；
- 自动从图片像素提取适合 iOS 暗黑背景的 `dominantColor` 与高亮 `accentColor`；
- 暂未放入原图的书目会自动渲染精装排版封面作为高颜值兜底。

---

## 生成产物说明（供 iOS 客户端对接）

| 文件 | 用途 |
| :--- | :--- |
| `dist/manifest.json` | 元数据清单（`sha256`、文件大小、更新时间），iOS 启动时检查是否需要增量更新 |
| `dist/home.json` | 首页海报墙完整结构（Hero + Sections + Series） |
| `dist/catalog.json.gz` | 全量轻量索引（gzip 压缩），iOS 静默缓存用于本地搜索与 TXT/WebDAV 自动刮削 |
| `dist/books/{id}.json` | 单本书详情 JSON（含系列成员列表与同题材推荐） |
| `dist/covers/{id}.webp` | 规范化 `600×800` WebP 封面 |

---

## iOS 端接入说明
将 `swift/CatalogModels.swift` 直接拖入你的 Xcode 工程即可解码全部 JSON 产物，并使用 `BookTitleNormalizer.match(filename:in:)` 自动为本地/网盘书籍匹配封面与元数据。
