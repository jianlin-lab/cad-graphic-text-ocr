# 技术设计与交付说明

## 1. 设计目标

系统在本地完成 CAD 图纸解析、图形文字候选检测、栅格化/OCR、结果聚合、CAD 写回和报告导出。核心约束是：

- 不覆盖源图，写入失败不暴露半个输出文件。
- 数据不上传；所有接口均可断网运行，API 只开放本机环回地址。
- DXF 直接读写；DWG 只在能保持格式的提供器上写回，不伪装无损转换。
- 各层通过稳定 dataclass 交换数据，不将 `ezdxf` 或其他后端对象泄漏到检测、报告和界面。
- 低置信度结果可追溯至原始实体 ID 和世界坐标外接框，支持人工复核。

## 2. 模块划分

```text
CLI / Tkinter GUI / localhost FastAPI
                  |
                  v
             AgentPipeline
          /        |         \
      CAD I/O   detection/OCR  reporting
          \        |         /
           ProcessingResult
```

| 模块 | 职责 |
| --- | --- |
| `models.py` | 定义边界框、几何元素、候选区域、识别记录、任务选项和最终结果 |
| `config.py` | 读取本地目录、CAD 可执行文件路径和日志保留期 |
| `cad/` | DXF/DWG 提供器选择、解析、临时转换、原子写图与异常归一化 |
| 检测/OCR 模块 | 几何聚类、本地 `IMAGE` 合成、旋转和尺度归一化、候选栅格化、PaddleOCR 主识别、EasyOCR 后备与置信度合并 |
| `pipeline.py` | 组织读图、检测、识别、写图、超时、警告和结果整理 |
| `reporting.py` | 原子写入 JSON、UTF-8 BOM CSV 和中文 TXT 报告 |
| `logging_utils.py` | 按天轮换日志，默认保留 180 天，限定前缀清理 |
| `cli.py` | 批量命令行队列与元数据检查 |
| `gui.py` | Tkinter 文件队列、选项、进度和识别明细；工作线程与 UI 线程隔离 |
| `api.py` | 可选的本地 HTTP 端点，延迟导入 FastAPI 和流水线 |

## 3. 稳定数据契约

### `DrawingSnapshot`

CAD 层的输出。包含解析器名称、几何元素、已有文字外接框、整图外接框、图层和警告。`GeometryPrimitive` 只保留检测所需的二维点、外接框、闭合标记、颜色、来源句柄和少量元数据。

### `CandidateRegion`

检测层给出的候选字形、单词或文本行区域。除外接框外，保留来源实体 ID、图层、旋转、几何得分、可选栅格图和调试信息。

### `RecognitionRecord`

可写回 CAD 的单条结果。关键字段是 `text`、WCS `bbox`、`confidence`、`rotation_degrees`、`text_height`、`needs_review` 和 `primitive_ids`。报告层不更改这些值。

### `ProcessingResult`

一个输入文件的完整结果。`success` 由 `errors` 是否为空派生，而不单独存储；`to_dict()` 是 CLI/API/JSON 报告的统一序列化入口。开启调试产物时，`debug_dir` 保留本次唯一调试目录，各记录的 `metadata.raster_path` 指向其候选 PNG。

## 4. CAD 提供器与保真策略

提供器只在确认“已安装 + 支持目标扩展名 + 支持当前操作”后参与选择。

| 提供器 | DXF 读 | DXF 写 | DWG 读 | DWG 写 |
| --- | --- | --- | --- | --- |
| `ezdxf` | 是 | 是 | 否 | 否 |
| AutoCAD Core Console | 否 | 否 | 是 | 是 |
| ODA File Converter | 不直接使用 | 否 | 是（转临时 DXF 分析） | 否 |
| LibreDWG | 不直接使用 | 否 | 是（转临时 DXF 分析） | 否 |

DXF 写入时先在 ASCII 临时目录处理完整副本，再原子替换到目标路径。DWG 写入使用源文件副本和 AutoCAD Core Console 原地增加实体；若没有保真写入器，则明确失败，不默默产生可能丢数据的 DWG。

### 原图元处置的句柄边界

`preserve` 不改动源几何。`hide/delete` 先从已接受的 `RecognitionRecord.primitive_ids` 收集句柄，再约束到输出副本中存活、直接属于 `*Model_Space` 且不是 `Text_Converted_Layer` 的精确实体。DXF 的 `hide` 设置不可见标志，DWG 脚本写入组码 60；`delete` 删除对应实体。

块定义中被 `INSERT` 展开的虚拟图元没有可安全独立修改的模型空间句柄。这类笔画始终保留；`pipeline.py` 在写图前统计并向 `ProcessingResult.warnings` 加入中文警告。这一策略避免修改共享块定义后污染其他块参照。

### 严格离线 OCR

`AgentPipeline._resolve_ocr()` 实现三级离线选择链：

1. 如 `${CAD_TEXT_MODEL_DIR}/paddleocr/PP-OCRv6_medium_rec/inference.pdiparams` 存在，构建 `PaddleRecognitionEngine`，并在进入昂贵 CAD 任务前验证模型。运行时还要求 `inference.json`；PaddleX 通过显式 `model_dir` 加载识别模型，并设置 `PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK=True`，不探测远程模型源。该引擎只加载识别模型，因为候选检测已由几何层完成。
2. Paddle 模型不存在或初始化失败时，切换到 `EasyOCREngine`。如 `${CAD_TEXT_MODEL_DIR}/easyocr` 中存在 `.pth`，将其作为自定义模型目录；否则仅使用 EasyOCR 已有的默认本地缓存。适配器固定传入 `download_enabled=False`。
3. EasyOCR 也无法初始化时，记录中文警告并返回 `ReviewOnlyOCREngine`。该引擎不猜测文字，且整条链路不发起模型下载或图纸上传。

Paddle 主引擎依据候选宽高比只评估有意义的四象限方向，并可对明显大空白分隔的文本做 token 级识别。EasyOCR 后备引擎先评估 0°、90°、180°、270°；若最佳置信度低于 0.78，仅对最强的轮廓填充候选追加 15°、30°、45°、60°、75° 预旋转，并在每个预旋转上再评估四象限。

### Paddle 模型路径与交付边界

Paddle Inference 的 Windows C++ 运行时可能无法打开 Unicode 项目路径。`PaddleRecognitionEngine._runtime_model_dir()` 先判断原模型路径是否为 ASCII；若否，将模型镜像到 `<暂存根目录>/cad_text_agent_models/PP-OCRv6_medium_rec-<参数文件大小>`。暂存根目录由 `CAD_TEXT_PADDLE_STAGE_DIR` 指定，未设置时使用系统临时目录。每个文件先 `copy2` 到带进程/线程标识的临时名，再用 `os.replace` 原子提交；已有同大小文件直接复用。暂存根目录必须为可写的 ASCII 路径，否则产生 `OCRUnavailableError` 并进入 EasyOCR 后备。

`models` 是源交付外部资产，不在 setuptools 的 `src` wheel 包内。`.gitignore` 明确排除 `models/paddleocr/**/inference.pdiparams` 和 `models/easyocr/*.pth`；因此安装包、Git 检出和当前工作区不必然具有相同权重。部署过程必须独立复制模型并与 `SHA256SUMS.txt` 核对。

### 本地栅格引用

DXF 提取 `IMAGE` 的 WCS 外接框与 `image_def` 文件名；DWG 经保真读取链路转为同一数据契约。单个 `IMAGE` 可独立构成候选。栅格化时，相对路径按源图所在目录解析，只用本地非 UNC、非 URL 文件；解码成功后缩放到 WCS 外接矩形并与候选画布合成，暗底图会先反色。文件缺失或解码失败时保持空白复核候选，不生成猜测字形，也不发起网络请求。

## 5. 处理流程

1. 校验扩展名、文件可读性、输出目录和任务选项。
2. CAD 提供器读取模型空间，展开可支持的块参照，提取二维几何、本地 `IMAGE` 引用与已有文字范围。
3. 按用户白名单/排除列表过滤图层，并避免在已有真实文字区域重复检测。
4. 通过几何尺度、邻近性、线高和方向构建候选字形/文本行，并应用 `max_candidates` 上限。
5. 将候选在保持 WCS 映射的前提下栅格化；已启用 OCR 时先验证 PaddleOCR 主模型，失败则切换 EasyOCR，再识别文字内容。如启用调试产物，在唯一目录中通过同目录临时文件与 `os.replace` 原子保存入选候选 PNG。
6. 合并几何得分和 OCR 得分，对低于阈值或存在冲突的结果设置 `needs_review`。
7. 依据 `original_action` 只处置可精确映射的模型空间源图元，对保留的块内展开笔画生成警告；再按 `output_entity` 将结果写入新图纸的 `Text_Converted_Layer`。
8. 导出 JSON/CSV/TXT，返回 `ProcessingResult`。

## 6. 接口层与并发

### CLI

同一进程中按参数顺序处理文件。某个文件失败后继续下一个；只要有任务失败，最终退出码就为 1。参数无效或流水线无法初始化时返回 2，用户中断返回 130。

### GUI

Tk 主线程只维护界面。一个守护工作线程顺序执行队列，通过 `queue.Queue` 向主线程发送状态。取消是文件粒度的协作取消，不在外部 CAD 进程或写文件中途强制终止。

### API

`create_app()` 延迟导入 FastAPI；每个请求通过工厂创建流水线，避免在未确认线程安全性时共享 OCR/CAD 对象。上传端点将 CPU/子进程密集处理移入工作线程，不堵塞 ASGI 事件循环。

## 7. 报告一致性

`generate_reports()` 先计算所有目标路径并更新 `ProcessingResult.report_paths`，然后写报告。因此 JSON 报告中会列出同批 CSV/TXT 的路径。每个文件在同目录临时文件中写完、刷新并 `fsync`，再用 `os.replace` 提交。

JSON 增加 `schema_version: "1.0"`，其余字段与 `ProcessingResult.to_dict()` 一致，因而包含可选的 `debug_dir` 和记录级 `metadata.raster_path`。CSV 使用固定英文字段名，便于程序消费；编码是 `utf-8-sig`，便于 Excel 正确识别中文。TXT 为人工复核摘要。

## 8. 日志与隐私

- 日志文件：`cad_text_agent.log`。
- 轮换：本地时区每日零点。
- 保留：默认 180 天，配置层不允许低于 180 天。
- 清理范围：仅 `cad_text_agent.log*`，忽略无法删除的正在占用文件。
- 默认记录阶段、文件路径、提供器、耗时和异常；不应记录图纸二进制内容或将候选栅格写入日志。候选 PNG 只会在用户显式启用调试产物时写入输出目录。

## 9. 异常、超时与临时文件

CAD 后端异常被归一为不支持格式、提供器不可用、读取错误、写入错误和超时。所有外部程序通过参数数组调用，`shell=False`；捕获标准输出/错误，并对过长诊断截断。

外部 CAD 程序可能无法正确处理中文临时路径，因此 CAD 转换在随机 ASCII 临时目录中进行，上下文退出时自动删除。临时路径不作为 `DrawingSnapshot` 的持久引用返回。Paddle 的 Unicode 模型路径则使用可复用的 ASCII 暂存镜像，其根目录可由 `CAD_TEXT_PADDLE_STAGE_DIR` 覆盖；两种临时机制用途不同。

## 10. 测试策略

单元测试覆盖：

- 数据模型校验、边界框运算和序列化。
- DXF 几何提取、已有文字排除、块展开和写入副本。
- DWG 提供器发现、优先级、超时和只读/写入能力边界。
- DXF/DWG 只对精确模型空间句柄执行 `hide/delete`，忽略虚拟/块内句柄。
- 候选聚类、过滤、上限、置信度与待复核标记。
- PaddleOCR 本地模型路径、四象限选优、Unicode 项目的 ASCII 原子暂存，以及 Paddle 失败后的 EasyOCR/人工复核回退。
- JSON/CSV/TXT 中文保真、字段一致性、格式校验和日志过期清理。
- CLI 延迟导入、退出码，API 路由和 GUI 无界面导入安全性。

端到端验收使用已提供的真实 DWG 样本，但不应将特定商业 CAD 软件当作单元测试的必需条件。在没有 AutoCAD/ODA/LibreDWG 的 CI 环境中，应使用可注入提供器或进程调用替身验证编排逻辑。

## 11. 扩展点

- 新 CAD 后端：实现 `CadProvider` 并通过 `CadIO(providers=...)` 注入。
- 新识别器：只接收栅格图/候选元数据，返回文字和置信度，不依赖 CAD 库。
- 新报告格式：在 `SUPPORTED_REPORT_FORMATS` 和写入器映射中显式注册，保持原子写入。
- 新前端：仅调用 `AgentPipeline.process()` / `inspect()` 与公共 dataclass，不穿透到 CAD/OCR 内部。

## 12. 已知边界

- 图形文字的字体、笔画断裂程度、重叠尺寸线、旋转、镜像和非均匀缩放会影响检测率。
- 已有 `TEXT/MTEXT/ATTRIB/ATTDEF` 主要用于避免重复检测，不是本工具的 OCR 目标。
- 不能保证所有厂商自定义实体和三维投影都可转换为稳定的二维笔画。
- 支持本地引用的独立栅格图形文字；整页扫描图的版面分割、网络或 UNC 引用不支持。
- DWG 写入能力受已安装的合法 CAD 提供器限制。
- OCR 运行时依赖部署者单独准备的本地权重；wheel 不包含模型，Git 也会忽略 `inference.pdiparams` 与 EasyOCR `.pth`。
- 待复核标记和置信度是风险提示，不替代工程图纸的专业审核。
- 附件中的 26 份 DWG 缺少逐区域真值，也未达到规格要求的不少于 100 套验收集；准确率、误检率、直通率与 5 秒性能目标仍需在正式真值集上验证。当前检测基准 26/26 可处理，按文件名末段数字的非正式数量约定有 23/26 匹配，均值 10.731 秒/图、最大 95.517 秒；PaddleOCR 冷启动冒烟也超过 5 秒，不能宣称性能验收通过。
