# 本地 API 参考

## 启动与安全边界

安装可选依赖后启动：

```powershell
python -m pip install -e ".[api,ocr]"
cad-text-agent-api --port 8765 --output-dir ".\output"
```

如只需路由、健康检查或注入自定义流水线，可只安装 `.[api]`。使用默认本地 OCR 处理时需要 `.[ocr]` 依赖以及单独部署的模型权重；权重不进入 wheel。

服务固定绑定 `127.0.0.1`，并会在 ASGI 层拒绝非环回来源。它不向外部服务发起请求。开启后可在本机访问 Swagger 页面：`http://127.0.0.1:8765/docs`。

该 API 没有设计为公网多租户服务。不要通过反向代理将它暴露到网络；处理路径由调用方指定，调用方必须是本机可信进程。

DWG 的 `/inspect` 可使用 AutoCAD Core Console、ODA 或 LibreDWG；但 `/process` 和 `/upload` 需要写出 DWG 时，本机必须安装可用的 AutoCAD Core Console。本服务不会用 ODA/LibreDWG 做有损往返写回。

图纸中的 `IMAGE` 可作为独立栅格图形文字候选，但只加载 API 运行账户可读的本地路径。相对路径按源图纸所在目录解析；网络 URL、UNC 引用和整页扫描图的版面分割不支持。引用缺失时保持空白复核候选，不会联网获取。

## 通用响应

正常响应使用 UTF-8 JSON。错误响应为：

```json
{
  "detail": "中文错误说明"
}
```

| 状态码 | 含义 |
| --- | --- |
| `200` | 请求已执行；业务结果是否成功还需查看 `success` |
| `400` | JSON、选项、文件类型或报告格式无效 |
| `403` | 请求不是来自本机环回地址 |
| `404` | 指定的本地输入文件不存在 |
| `413` | 上传文件超过服务限制 |
| `422` | FastAPI 无法解析请求体 |
| `500` | CAD 解析、识别、写图或报告生成发生未预期错误 |

## `GET /health`

不初始化 CAD/OCR 流水线，只检查 Web 进程是否可响应。

```json
{
  "status": "正常",
  "service": "CAD 图形化文字识别智能体",
  "version": "0.1.0",
  "local_only": true
}
```

`GET /v1/health` 为等价别名。

## `POST /inspect`

读取本地图纸元数据，不执行候选检测、OCR 或写图。

请求：

```json
{
  "input_path": "C:\\drawings\\sample.dxf"
}
```

响应示例：

```json
{
  "input_path": "C:\\drawings\\sample.dxf",
  "metadata": {
    "path": "C:\\drawings\\sample.dxf",
    "provider": "ezdxf",
    "layers": ["0", "DIM"],
    "primitive_count": 1280,
    "primitive_types": {
      "ARC": 124,
      "LINE": 1156
    },
    "native_text_count": 8,
    "drawing_bbox": [0.0, 0.0, 420.0, 297.0],
    "warnings": []
  }
}
```

`POST /v1/inspect` 为等价别名。

PowerShell 示例：

```powershell
$body = @{ input_path = "C:\drawings\sample.dxf" } | ConvertTo-Json
Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:8765/inspect" `
  -ContentType "application/json" -Body $body
```

## `POST /process`

处理本地文件，写出新图纸和报告。

请求示例：

```json
{
  "input_path": "C:\\drawings\\sample.dxf",
  "output_dir": "C:\\drawings\\output",
  "report_formats": ["json", "csv", "txt"],
  "options": {
    "confidence_threshold": 0.72,
    "original_action": "preserve",
    "output_entity": "MTEXT",
    "review_markers": true,
    "include_layers": [],
    "exclude_layers": [],
    "enable_ocr": true,
    "ocr_languages": ["ch_sim", "en"],
    "max_candidates": 2000,
    "timeout_seconds": 300,
    "keep_debug_artifacts": false
  }
}
```

`output_dir`、`report_formats` 和 `options` 都可省略。`output_dir` 省略时使用启动参数或 `CAD_TEXT_OUTPUT_DIR`。`report_formats` 可以是字符串 `"json,csv,txt"` 或字符串数组。

`options` 字段：

| 字段 | 类型 | 默认值 | 含义 |
| --- | --- | --- | --- |
| `confidence_threshold` | number | `0.72` | 置信度阈值，0–1 |
| `original_action` | string | `preserve` | `preserve` / `hide` / `delete`；只作用于输出副本中可精确映射的模型空间图元 |
| `output_entity` | string | `MTEXT` | `TEXT` 或 `MTEXT` |
| `review_markers` | boolean | `true` | 是否在输出图中标记待复核区域 |
| `include_layers` | string[] | `[]` | 图层白名单 |
| `exclude_layers` | string[] | `[]` | 图层排除列表 |
| `enable_ocr` | boolean | `true` | 是否启用严格离线 OCR；引擎/模型不可用时回退为人工复核 |
| `ocr_languages` | string[] | `["ch_sim", "en"]` | EasyOCR 后备引擎的语言；不改变固定的 PaddleOCR 主模型 |
| `max_candidates` | integer | `2000` | 单图候选区域上限 |
| `timeout_seconds` | integer | `300` | 单图超时秒数 |
| `keep_debug_artifacts` | boolean | `false` | 是否为通过预筛的候选保留调试 PNG；路径返回在 `debug_dir` 和 `metadata.raster_path` |

`original_action=hide/delete` 不会修改源文件。系统只隐藏/删除已接受识别记录所引用、能按句柄精确定位、且直接属于模型空间的图元。从 `INSERT` 展开的块内笔画会保留，未处置数量会返回在 `warnings`。

OCR 优先加载 `${CAD_TEXT_MODEL_DIR}\paddleocr\PP-OCRv6_medium_rec`，要求至少具有 `inference.json` 和 `inference.pdiparams`。程序使用显式本地 `model_dir` 并禁用 PaddleX 模型源检查。Paddle 参数文件不存在时直接尝试 EasyOCR；已找到 Paddle 模型但初始化失败时，响应 `warnings` 会说明回退。后备引擎使用 `${CAD_TEXT_MODEL_DIR}\easyocr` 或 EasyOCR 已有的默认本地缓存，并始终传入 `download_enabled=false`。两个引擎都不可用时，高几何置信候选可返回 `[待人工识别]`；全过程不会联网下载模型。

`models/paddleocr/**/inference.pdiparams` 被 `.gitignore` 排除，且所有模型权重都不进入 wheel，所以 API 部署必须独立复制权重。在 Windows Unicode 项目路径下，Paddle 模型会逐文件原子暂存到可写的 ASCII 系统临时目录。可在启动 API 前用 `CAD_TEXT_PADDLE_STAGE_DIR` 指定另一个 ASCII 暂存根目录：

```powershell
$env:CAD_TEXT_PADDLE_STAGE_DIR = "C:\cad-text-paddle-stage"
New-Item -ItemType Directory -Force $env:CAD_TEXT_PADDLE_STAGE_DIR
cad-text-agent-api --port 8765 --output-dir ".\output"
```

`keep_debug_artifacts=true` 时，每次请求会在输出目录创建唯一的 `<源文件名>_debug_<时间>_<随机值>` 目录，并为每个入选候选原子写入 PNG。顶层 `debug_dir` 给出目录；识别记录的 `metadata.raster_path` 给出对应图像。未启用时 `debug_dir` 为 `null`。

响应示例：

```json
{
  "input_path": "C:\\drawings\\sample.dxf",
  "output_path": "C:\\drawings\\output\\sample_converted.dxf",
  "provider": "ezdxf",
  "elapsed_seconds": 2.314,
  "success": true,
  "records": [
    {
      "record_id": "rec-0001",
      "text": "消火栓",
      "bbox": {
        "min_x": 12.0,
        "min_y": 24.0,
        "max_x": 36.0,
        "max_y": 31.0
      },
      "confidence": 0.94,
      "source_type": "polyline_text",
      "layers": ["FIRE"],
      "rotation_degrees": 0.0,
      "text_height": 7.0,
      "needs_review": false,
      "primitive_ids": ["A1", "A2"],
      "metadata": {}
    }
  ],
  "debug_dir": null,
  "reports": {
    "json": "C:\\drawings\\output\\sample_report.json",
    "csv": "C:\\drawings\\output\\sample_report.csv",
    "txt": "C:\\drawings\\output\\sample_report.txt"
  },
  "warnings": [],
  "errors": []
}
```

`POST /v1/process` 为等价别名。

## `POST /upload`

用 `multipart/form-data` 上传一份 `.dwg` 或 `.dxf` 并处理。字段：

- `file`：必填，图纸文件。
- `options`：可选，JSON 字符串，字段与 `/process` 相同。
- `report_formats`：可选，逗号分隔字符串。

上传副本保存在随机临时目录，请求结束后删除；输出图纸和报告保留在服务输出目录。默认最大上传量为 512 MiB。

PowerShell 中可使用 `curl.exe`：

```powershell
curl.exe -X POST "http://127.0.0.1:8765/upload" `
  -F "file=@C:\drawings\sample.dxf" `
  -F 'options={"confidence_threshold":0.8,"original_action":"preserve"}' `
  -F "report_formats=json,csv,txt"
```

`POST /v1/upload` 为等价别名。

## Python 内嵌

集成测试可注入流水线工厂，避免在应用创建时加载 OCR：

```python
from pathlib import Path

from cad_text_agent.api import create_app

app = create_app(base_output_dir=Path("output"))
```

生产启动建议使用 `cad-text-agent-api`，它会确保 Uvicorn 只绑定本机环回地址。
