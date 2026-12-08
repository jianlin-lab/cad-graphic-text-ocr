# CAD 图形化文字识别智能体

一个完全本地运行的 DWG/DXF 图形文字识别与转换工具。它从线段、圆弧、多段线等 CAD 几何中找出“已炸开”或转为轮廓的文字，用本地 OCR 识别内容，再将可编辑的 `TEXT` / `MTEXT` 写入新图纸。

> 安全默认：不覆盖源图、不自动下载 OCR 模型、不上传图纸或结果，原图元默认保留。

## 主要能力

- 直接读写 DXF，支持 LINE、ARC、CIRCLE、多段线、SPLINE、ELLIPSE、HATCH、SOLID、LEADER/MLEADER 及块参照中的可展开几何。
- 支持 DXF/DWG `IMAGE` 中本地路径引用的独立栅格图形文字，并保留其 WCS 外接框。
- 通过 AutoCAD Core Console、ODA File Converter 或 LibreDWG 读取 DWG。
- 通过 AutoCAD Core Console 在 DWG 副本中保真写入文字，不使用有损的 DWG→DXF→DWG 往返写回。
- 使用几何聚类、图层语义、雕刻指令、引线邻近性和本地 OCR 组合评分。默认优先使用本地 PaddleOCR `PP-OCRv6_medium_rec`，初始化失败时自动回退 EasyOCR。
- PaddleOCR 主引擎评估工程文字的四象限方向；EasyOCR 后备引擎在四象限置信度低于 0.78 时，追加 15° 步进的中间角度回退。结果保留 WCS 外接框、旋转和来源实体句柄。
- 输出 JSON、UTF-8 BOM CSV 和中文 TXT 复核报告。
- 提供批量 CLI、Tkinter 桌面队列以及只监听本机的可选 FastAPI。

## 格式与本地软件要求

| 场景 | 能力 | 必需条件 |
| --- | --- | --- |
| DXF 检查、识别和写回 | 完整支持 | Python 依赖中的 `ezdxf` |
| DWG 只读检查 | 支持 | AutoCAD Core Console、ODA File Converter 或 LibreDWG 任一 |
| DWG 识别并写出新 DWG | 完整支持 | **AutoCAD Core Console** |

ODA 和 LibreDWG 是 DWG 只读后备。只安装它们时，`--inspect` 可用，但完整 DWG 处理会在写回阶段明确失败。这是为了避免伪装“无损”并损坏图纸内容。

## 快速开始

需要 Python 3.8 或更高版本。Windows PowerShell 中执行：

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -e .
```

按需安装可选功能：

```powershell
# 本地 PaddleOCR 主引擎 + EasyOCR 后备引擎
python -m pip install -e ".[ocr]"

# 本地 API
python -m pip install -e ".[api]"

# 开发与测试
python -m pip install -e ".[dev]"
```

### 准备离线 OCR 模型

`.[ocr]` 同时安装 PaddleOCR/PaddlePaddle 与 EasyOCR/PyTorch 程序。流水线按以下顺序选择严格离线引擎：

1. 优先加载 `${CAD_TEXT_MODEL_DIR}\paddleocr\PP-OCRv6_medium_rec`。最少需要 `inference.json` 和 `inference.pdiparams`；程序传入显式本地模型路径，并禁用 PaddleX 模型源检查。
2. Paddle 参数文件不存在时直接尝试 EasyOCR；已找到 Paddle 模型但初始化失败时，记录警告后回退 EasyOCR。如 `${CAD_TEXT_MODEL_DIR}\easyocr` 存在 `.pth`，使用该目录；否则仅尝试 EasyOCR 已有的默认本地缓存。EasyOCR 始终使用 `download_enabled=False`。
3. 两个本地引擎都不可用时，转为“仅人工复核”；高几何置信候选可返回 `[待人工识别]`，不猜测内容，也不联网下载。

从 [PaddlePaddle 的 PP-OCRv6_medium_rec 模型页](https://huggingface.co/PaddlePaddle/PP-OCRv6_medium_rec/tree/main)下载
`inference.json`、`inference.pdiparams` 和 `inference.yml`，放入
`models/paddleocr/PP-OCRv6_medium_rec/`。如果模型另存，可将
`CAD_TEXT_MODEL_DIR` 指向包含 `paddleocr/` 的上级目录。安装 OCR 依赖并准备好模型后，
运行下方示例验证识别。只试几何候选和复核框时可以使用 `--no-ocr`。

在 Windows 上，Paddle C++ 推理运行时可能无法打开中文项目路径下的模型。程序会将模型文件逐个原子复制到 ASCII 暂存目录，并按文件大小校验后复用。默认暂存根目录是系统临时目录；如其路径含非 ASCII 字符或不可写，设置一个可写的 ASCII 目录：

```powershell
$env:CAD_TEXT_PADDLE_STAGE_DIR = "C:\cad-text-paddle-stage"
New-Item -ItemType Directory -Force $env:CAD_TEXT_PADDLE_STAGE_DIR
```

此暂存只解决本地模型的 Windows Unicode 路径兼容性，不会上传图纸或调用网络模型。

### 配置 DWG 提供器

系统会尝试从 `PATH` 和 Windows 常见 AutoCAD 安装目录自动发现可执行文件。也可显式配置：

```powershell
$env:AUTOCAD_CORE_CONSOLE = "C:\Program Files\Autodesk\AutoCAD 2026\accoreconsole.exe"
$env:ODA_FILE_CONVERTER = "C:\Program Files\ODA\ODAFileConverter\ODAFileConverter.exe"
$env:LIBREDWG_DWGREAD = "C:\Tools\LibreDWG\dwgread.exe"
```

AutoCAD Core Console 必须来自本机可用且许可合法的 AutoCAD 安装。Python 包本身不包含 AutoCAD。

## 使用

### 合成 DXF 演示

[engraved-demo.dxf](examples/engraved-demo.dxf)只含合成几何和示例标记。运行下列命令，
打开输出图纸并查看 `Text_Converted_Layer`，或查看 JSON 报告中的外接框、识别文本和置信度。

```powershell
cad-text-agent ".\examples\engraved-demo.dxf" --include-layer Engraved_Label --output-dir ".\output" --reports json,csv,txt
```

### 命令行

先使用只读检查确认提供器、图层和实体数：

```powershell
cad-text-agent ".\input\sample.dwg" --inspect
```

处理一份或多份图纸：

```powershell
cad-text-agent ".\input\a.dxf" ".\input\b.dwg" `
  --output-dir ".\output" `
  --confidence 0.72 `
  --original-action preserve `
  --output-entity MTEXT `
  --keep-debug `
  --reports json,csv,txt
```

查看全部参数：

```powershell
cad-text-agent --help
```

### 桌面界面

```powershell
cad-text-agent-gui
```

桌面端支持 DWG/DXF 文件队列、图层筛选、输出选项、文件级取消、阶段进度和识别明细。关闭窗口时如正在写图，它会等待当前文件安全结束后再退出。

### 本地 API

```powershell
cad-text-agent-api --port 8765 --output-dir ".\output"
```

服务固定绑定 `127.0.0.1`，Swagger 页面为 `http://127.0.0.1:8765/docs`。它不是公网或多租户服务，不应通过反向代理暴露。

详细请求/响应见 [本地 API 参考](docs/API.md)。

## 原图元处置语义

`--original-action` 只改动输出副本，且只作用于被接受的识别记录所引用的源图元。

| 值 | 输出副本中的行为 |
| --- | --- |
| `preserve` | 保留所有原图元，叠加可编辑文字；默认且推荐首轮验收使用 |
| `hide` | 将能按句柄精确定位的模型空间源图元设为不可见 |
| `delete` | 删除能按句柄精确定位的模型空间源图元 |

为避免改动块定义后影响其他块参照，从 `INSERT` 展开出来的块内笔画会保留。结果的 `warnings` 会说明未能安全隐藏/删除的数量。系统不会为了清除一个字而修改可复用块定义。

建议先用 `preserve` 跑完整个测试集并人工复核，再在可恢复的输出副本中使用 `hide/delete`。当 OCR 不可用或记录仍是 `[待人工识别]` 时，不建议使用 `delete`。

## 输出

默认输出名称：

- 图纸：`<源文件名>_converted.dxf` 或 `<源文件名>_converted.dwg`
- 报告：`<源文件名>_report.json/.csv/.txt`
- 调试图像（仅启用 `--keep-debug` 时）：唯一的 `<源文件名>_debug_<时间>_<随机值>` 目录，其中每个入选候选有一张 PNG
- 日志：`logs/cad_text_agent.log`，每日轮换，默认保留 180 天

识别文字和红色待复核框写入 `Text_Converted_Layer`。JSON 保留完整结构化结果；CSV 适合 Excel；TXT 适合人工快速查阅。启用调试图像后，目录路径还会进入 `ProcessingResult.debug_dir`，每条记录的图像路径进入 `metadata.raster_path`。

## 验证范围

运行 `python -m pytest` 可复核几何检测、OCR 适配、DXF 写回和接口契约。
公开示例使用合成图纸。企业原始样本、作业记录和调试输出应单独管理。
复杂工程图的识别率和耗时应使用逐区标注的代表性样本另行验证。

## 项目结构

```text
src/cad_text_agent/
├── cad/             # DXF/DWG 提供器与原子写图
├── detector.py     # 几何候选检测与评分
├── rasterizer.py   # WCS 候选栅格化
├── ocr.py          # 离线 PaddleOCR、EasyOCR 后备与人工复核回退
├── pipeline.py     # 端到端编排
├── reporting.py    # JSON/CSV/TXT 报告
├── cli.py          # 批量命令行
├── gui.py          # Tkinter 桌面端
└── api.py          # localhost FastAPI
docs/                  # 用户、API 和技术文档
tests/                 # 单元与接口回归测试
```

## 测试

```powershell
python -m pip install -e ".[dev]"
python -m pytest
```

真实 DWG 测试需要对应的本地 CAD 提供器；普通单元测试通过注入提供器或进程替身运行，不要求 CI 安装商业 CAD。

## 更多文档

- [完整使用指南](docs/USER_GUIDE.md)
- [本地 API 参考](docs/API.md)
- [技术设计与交付说明](docs/TECHNICAL.md)

## 已知边界

- 特殊字体、镜像/非均匀缩放、笔画断裂、尺寸线重叠、三维投影和厂商自定义实体可能需要人工复核。
- 支持本地引用的独立栅格图形文字；整页扫描图的版面分割、网络或 UNC 引用不支持。引用缺失时候选保持空白并进入复核，不会联网获取。
- 已有 `TEXT/MTEXT/ATTRIB/ATTDEF` 用作排除和语义上下文，不会再被当作图形文字 OCR。
- 置信度和待复核标记只是风险提示，不替代工程图纸的专业审核。

软件包元数据将本交付标记为评估用专有源码。
