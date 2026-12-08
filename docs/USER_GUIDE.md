# CAD 图形化文字识别智能体使用指南

## 1. 用途与运行边界

本工具用于找出 DWG/DXF 图纸中由 LINE、ARC、LWPOLYLINE 等几何实体构成的“图形化文字”，也可处理 `IMAGE` 本地路径引用的独立栅格图形文字。识别结果作为可编辑的 `TEXT` 或 `MTEXT` 写入图纸副本，同时生成复核报告。

工具默认保留原图形，不覆盖源文件，也不上传图纸、识别结果或日志。可选 API 只监听 `127.0.0.1`。

## 2. 安装

需要 Python 3.8 或更高版本。在项目根目录中执行：

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -e .
```

按需安装扩展功能：

```powershell
# 本地 PaddleOCR 主引擎与 EasyOCR 后备引擎
python -m pip install -e ".[ocr]"

# 本地 API
python -m pip install -e ".[api]"

# 开发与测试
python -m pip install -e ".[dev]"
```

模型准备步骤见 [README](../README.md#准备离线-ocr-模型)。部署时把对应版本的本地权重放入预期目录。

DXF 可由 `ezdxf` 直接读写。DWG 是专有格式，可使用以下本地程序：

- AutoCAD Core Console：可读 DWG，也可在不做 DXF 往返转换的前提下写 DWG。
- ODA File Converter：可将 DWG 读为临时 DXF；为避免格式往返造成损失，本工具不用它写回 DWG。
- LibreDWG `dwgread`：作为另一个只读候选。

**完整处理 DWG 必须有 AutoCAD Core Console。** ODA 和 LibreDWG 只能让 `--inspect` 或 CAD 读取阶段工作；由于本工具拒绝有损往返，它们不能独立完成 DWG 识别后的写回。

如程序未在 `PATH` 中，可配置绝对路径：

```powershell
$env:AUTOCAD_CORE_CONSOLE = "C:\Program Files\Autodesk\AutoCAD 2026\accoreconsole.exe"
$env:ODA_FILE_CONVERTER = "C:\Program Files\ODA\ODAFileConverter\ODAFileConverter.exe"
$env:LIBREDWG_DWGREAD = "C:\Tools\LibreDWG\dwgread.exe"
```

## 3. 桌面界面

启动：

```powershell
cad-text-agent-gui
```

基本流程：

1. 选择“添加文件…”或“添加文件夹…”，队列可同时包含 DWG 和 DXF。
2. 选择输出目录、置信度阈值、原图形处置方式、输出实体和报告格式。
3. 如只希望分析特定图层，在“仅处理图层”中输入图层名；多个名称用中英文逗号分隔。
4. 选择“开始识别”。处理队列会显示每份图纸的状态、数量、待复核数、耗时和输出路径。如状态显示“成功（N 条警告）”，需继续查看报告的 `warnings`。
5. 在下方“识别明细”中查看文字、置信度和外接框。根据 CSV/JSON/TXT 报告完成人工复核；离线 OCR 回退和块内笔画保留都会在这些报告中明确告知。

“取消剩余任务”不会强制中断正在写入的图纸；当前文件安全结束后，队列中的后续文件才会标记为已取消。

## 4. 命令行

处理一个或多个文件：

```powershell
cad-text-agent ".\input\a.dxf" ".\input\b.dwg" --output-dir ".\output"
```

常用参数：

```text
--confidence 0.72             自动通过的最低置信度
--original-action preserve    保留原图形（默认）
--original-action hide        隐藏原图形
--original-action delete      删除输出副本中对应图形
--output-entity MTEXT         生成 MTEXT（可改为 TEXT）
--include-layer 图层名        仅处理指定图层，可重复使用
--exclude-layer 图层名        排除指定图层，可重复使用
--no-ocr                      关闭 OCR 复核
--reports json,csv,txt        选择报告格式
--keep-debug                  保留入选候选的调试 PNG 及其路径
```

只检查图纸的实体数、图层和解析提供器，不执行识别：

```powershell
cad-text-agent ".\input\a.dxf" --inspect
```

查看完整参数：

```powershell
cad-text-agent --help
```

## 5. 选项含义

### 置信度阈值

阈值取值范围为 0–1。识别置信度低于阈值的记录会标记为待复核。提高阈值会降低自动接受错误文字的风险，但也会增加人工复核量。

### 原图形处置

- `preserve`：保留图形，在新图层中叠加可编辑文字，适用于首轮验收。
- `hide`：在输出副本中，将已识别记录所引用、可按句柄精确定位、且直接属于模型空间的源图元设为不可见。
- `delete`：在输出副本中删除上述可精确映射的源图元。建议只在保留模式抽检通过后使用。

从 `INSERT` 展开的块内笔画不是独立模型空间实体。修改块定义可能同时破坏其他块参照，因此这些笔画在 `hide/delete` 模式下仍会保留，结果 `warnings` 会给出数量和原因。无论选择哪一项，源文件都不会被覆盖。

当 OCR 缺失、记录内容仍为 `[待人工识别]` 或图纸尚未完成人工抽检时，不建议使用 `delete`。

### OCR

OCR 是几何检测之后的文字内容识别/复核环节。程序优先使用 `${CAD_TEXT_MODEL_DIR}\paddleocr\PP-OCRv6_medium_rec` 中的本地 PaddleOCR 识别模型，要求至少同时存在 `inference.json` 与 `inference.pdiparams`。初始化传入显式本地路径并禁用 PaddleX 模型源检查，不会把图纸或栅格图发送到外部服务。

PaddleOCR 主引擎会按候选宽高比评估对应的四象限方向。EasyOCR 后备引擎先尝试 0° / 90° / 180° / 270°；当最佳置信度仍低于 0.78，再以 15° 步进尝试中间角度。

CAD `IMAGE` 的相对路径按源图纸所在目录解析，绝对本地路径直接使用；网络 URL 和 UNC 路径不会加载。暗底图会反色后合成 OCR 画布。本地图片缺失或解码失败时，该候选保持空白并进入复核，程序不会联网查找。

如 Paddle 参数文件不存在，流水线直接尝试 EasyOCR；如已找到 Paddle 模型但初始化失败，则在 `warnings` 中说明原因后回退。如 `${CAD_TEXT_MODEL_DIR}\easyocr` 中存在任意 `.pth`，引擎将该目录作为完整模型目录；否则仅尝试 EasyOCR 已有的默认本地缓存。EasyOCR 固定使用 `download_enabled=False`。`--ocr-languages` 和 API 的 `ocr_languages` 仅影响 EasyOCR 后备，不改变已固定的 Paddle 识别模型。

在 Windows 中，如模型位于包含中文等非 ASCII 字符的项目路径，程序会将 Paddle 模型原子暂存到系统临时目录下的 ASCII 缓存并复用。可用 `CAD_TEXT_PADDLE_STAGE_DIR` 将暂存根目录改为可写的 ASCII 路径：

```powershell
$env:CAD_TEXT_PADDLE_STAGE_DIR = "C:\cad-text-paddle-stage"
New-Item -ItemType Directory -Force $env:CAD_TEXT_PADDLE_STAGE_DIR
```

两个本地 OCR 引擎都不可用时，流水线回退为人工复核模式，不会失败后联网。`--no-ocr` 也使用该引擎：高几何置信候选仍可写入 `[待人工识别]`，而不是猜测文字。

## 6. 输出文件和报告

每份输入图纸的识别文字会写入输出副本的 `Text_Converted_Layer` 图层。待复核标记使用同一图层中的红色闭合框。

报告默认与输出图纸放在同一目录：

- JSON：完整机器可读结果，包括外接框、置信度、来源实体、警告和错误。
- CSV：每条识别记录一行，使用 UTF-8 BOM，可直接在 Excel 中打开。
- TXT：中文处理摘要和逐条复核明细。

选择“保留候选调试图像”或传入 `--keep-debug` 后，程序会在输出目录建立唯一的 `<源文件名>_debug_<时间>_<随机值>` 目录，并以原子写入方式为每个通过预筛的候选保存 PNG。目录路径记录在 JSON 的 `debug_dir`，单条图像路径记录在对应识别项的 `metadata.raster_path`。这些文件可能明显增大磁盘占用，默认不保留。

建议验收时优先查看 `needs_review=true` 的记录，并在 CAD 软件中核对报告外接框所指位置。

## 7. 目录和环境变量

| 环境变量 | 默认值 | 作用 |
| --- | --- | --- |
| `CAD_TEXT_DATA_DIR` | `data` | 本地数据目录 |
| `CAD_TEXT_OUTPUT_DIR` | `output` | 默认输出目录 |
| `CAD_TEXT_LOG_DIR` | `logs` | 日志目录 |
| `CAD_TEXT_MODEL_DIR` | `models` | 本地模型目录 |
| `CAD_TEXT_PADDLE_STAGE_DIR` | 系统临时目录 | Windows Unicode 项目路径下 Paddle 模型的 ASCII 原子暂存根目录 |
| `CAD_TEXT_LOG_RETENTION_DAYS` | `180` | 日志保留天数，最低 180 天 |
| `AUTOCAD_CORE_CONSOLE` | 空 | AutoCAD Core Console 绝对路径 |
| `ODA_FILE_CONVERTER` | 空 | ODA File Converter 绝对路径 |
| `LIBREDWG_DWGREAD` | 空 | LibreDWG `dwgread` 绝对路径 |

日志文件为 `cad_text_agent.log`，按天轮换。自动清理只匹配本工具的日志，不会删除日志目录中的其他文件。

## 8. 故障排查

### 提示“没有可用的 DWG 读取器”

安装 AutoCAD Core Console、ODA File Converter 或 LibreDWG，并将可执行文件放入 `PATH` 或设置对应环境变量。可先用 `--inspect` 确认提供器是否可用。

### 能读 DWG，但不能写 DWG

ODA 和 LibreDWG 在本工具中仅用于读取。这是为了避免 DWG→DXF→DWG 造成实体、字体、图层或扩展数据丢失。需要保真写回 DWG 时，请配置 AutoCAD Core Console；否则先将源图另存为 DXF 后处理。

### 显示“本地 OCR 模型不可用”

先确认已安装 `.[ocr]`，并核对 `${CAD_TEXT_MODEL_DIR}\paddleocr\PP-OCRv6_medium_rec\inference.json` 与 `inference.pdiparams`。如项目路径含中文，还要确认系统临时目录为 ASCII 且可写，或显式设置 `CAD_TEXT_PADDLE_STAGE_DIR`。再核对 EasyOCR 后备的 `ch_sim` / `en` 与检测器 `.pth`。模型权重不进入 wheel，也可能因 `.gitignore` 而未随 Git 检出；程序不会为修复此错误自动联网。

### 识别数量为 0

检查图形是否位于模型空间、图层筛选是否过严，以及文字是否已经是真正的 `TEXT/MTEXT`。本工具不会把已有文字再当作图形文字转换。如候选来自 `IMAGE`，还需确认引用为可读的本地文件，而不是 URL、UNC 路径或已移动的图片。

### 结果方向或缩放异常

在 JSON 报告中查看 `rotation_degrees`、`text_height`、外接框和 `detector_debug`。特殊字体、三维实体投影、自交多段线或大量重叠线可能需要人工复核。可重新处理并加上 `--keep-debug`，再按 `debug_dir` 和 `metadata.raster_path` 打开候选栅格图核对。

## 9. 验收建议

1. 先对测试集使用 `preserve` 模式。
2. 统计每份图纸的识别数、待复核数、漏检和误检。
3. 对低置信度、竖排/旋转文字、密集尺寸标注和不同字高分层抽检。
4. 确认源文件哈希或修改时间未变，并用原 CAD 软件打开输出副本做视觉对比。
5. 只有在保留模式验收通过后，才考虑在输出副本中隐藏或删除原图形。

当前支持本地引用的独立栅格图形文字，但不提供整页扫描图的版面分割，也不加载网络或 UNC 引用；这些场景应单独纳入人工复核边界。

交付的 26 份 DWG 不是“不少于 100 套”的正式标注真值集，也缺少逐区域真值。当前检测基准 26/26 可处理，按文件名末段数字的非正式数量约定有 23/26 匹配，均值 10.731 秒/图、最大 95.517 秒；PaddleOCR 冷启动端到端冒烟也超过 5 秒。因此不能宣称准确率或性能验收通过，正式结论仍需逐区域真值集。
