# pdf-to-mobile-epub

將單欄／雙欄學術論文 **PDF** 或 **Markdown / Obsidian 筆記**轉換為適合手機閱讀、且完整相容於 **Google Play 圖書**、Apple Books 與 Kobo 的流式 EPUB 工具。

## 核心特色

- **雙來源支援（PDF + Markdown / Obsidian）**：
  - **PDF**：自動辨識單／雙欄排版，依閱讀順序重排、修復行尾連字號與跨欄斷段。
  - **Markdown / Obsidian**：自動清洗 `[[WikiLink]]` 與 `![[embed]]` 語法、修復 `<br>`／`<hr>` 為 XHTML 合法的 `<br />`／`<hr />`，並支援寬表格橫向捲動保護。
- **自動生成封面（無須額外設計）**：
  - **PDF**：裁切第 1 頁標題與作者區塊，置中排版為 `1200x1600` 電子書封面。
  - **Markdown**：自動繪製乾淨的 `1200x1600` 極簡文字封面（書名／副標／作者）。
- **Google Play 圖書相容性強化**：
  - 產出後自動修補 `EPUB/content.opf`，補齊 `<meta name="cover" content="..." />`，確保書架封面縮圖正常顯示。
  - 雙語模式採用 Pandoc 原生 Fenced Divs，避免編號清單造成 `<p><ol>` 標籤嵌套錯誤。
  - 內建全檔 XML 驗證（0 錯誤）與單章 300 KB 上限檢查（可搭配 `--split-level 2` 切分長文章）。
- **支援上英下中雙語工作流**：可匯出可翻譯段落 JSON 交由 LLM API 翻譯，再匯入組裝為「上英下中」逐段對照 EPUB（自動略過 `References`）。

## 前置需求

1. **Python 3.10+**
2. **Pandoc**（需可在終端機呼叫 `pandoc`）
3. 安裝 Python 相依套件：

```bash
pip install -r requirements.txt
```

## 快速開始

### 1. 轉換 PDF 論文

```bash
python pdf2epub.py paper.pdf -o paper_mobile.epub
```

### 2. 轉換 Markdown / Obsidian 筆記

```bash
python pdf2epub.py notes.md --split-level 2 -o notes_mobile.epub
```

可用 `--title`、`--author`、`--subtitle` 覆寫封面與書籍資訊，或加 `--no-cover` 關閉自動封面。

### 3. 雙語對照工作流（上英下中）

先匯出可翻譯段落 JSON（已自動排除 `References`）：

```bash
python pdf2epub.py paper.pdf --export-chunks chunks.json
```

將 `chunks.json` 翻譯後存成 `chunks_zh.json`（格式為 `[{"id": 0, "zh": "繁體中文翻譯..."}, ...]`），再重新組裝為雙語 EPUB：

```bash
python pdf2epub.py paper.pdf --zh-json chunks_zh.json -o paper_bilingual.epub
```

## 檔案結構

```text
pdf-to-mobile-epub/
├── pdf2epub.py          # 主程式（PDF/MD 解析、自動封面、OPF 修補與 XML/大小驗證）
├── styles/
│   └── mobile.css       # 手機閱讀專用 CSS（支援深色／護眼模式與寬表格捲動）
├── requirements.txt     # 相依套件（僅需 pymupdf）
├── .gitignore
└── README.md
```
