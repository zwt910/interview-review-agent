# 面试复盘助手

真实面试复盘与考前准备：上传文稿或录音，加上岗位（可选简历 / 注释 / JD）→ 三步文本澄清 → 逐题分析（合理回答默认先盖住）→ 可筛选段落的长篇报告与单题修订。另支持按简历和范围出题的面试准备，以及聚合多场复盘、完成重答和下一场验证的跨场复盘。可打成 **Windows 绿色版独立窗口**，也可源码用本地 Web；历史会话可回看且不重复调用模型。

新人用户请先阅读根目录 [`使用说明.md`](使用说明.md)。

| 文档 | 用途 |
|------|------|
| `docs/产品规格.md` | 当前生效的能力与规则（维护真相源） |
| `docs/wiki/README.md` | 面向开发者的当前代码结构说明 |
| `CHANGELOG.md` | 版本变更记录 |
| `模型配置指南.md` | 设置页与模型配置 |
| `产品介绍-产品经理视角.md` | 产品定位与设计叙事 |

## 目录结构

```
config/
  llm_config.py          # 大模型与业务配置
  user_settings.py       # 应用内设置（settings.json）
  settings.example.json  # 设置模板（无 Key）
packaging/               # Windows 绿色版打包脚本
prompts/                 # 提示词模板
web/                     # 前端（HTML/CSS/JS）
src/                     # API / 流水线 / 存储
data/sessions/           # 历史会话落盘目录
run_desktop.py           # 桌面窗口入口（推荐分发）
run_web.py               # 浏览器开发入口
main.py                  # CLI
```

提示词与模型配置均独立存放，业务代码只调用，便于人工审查与迭代。

## 会话管理（类似 DeepSeek 历史）

每次上传生成会创建一个会话，产物写入 `data/sessions/{session_id}/`。  
之后**直接打开会话即可查看**，不会再次调用模型。

| 接口 | 说明 |
|------|------|
| `GET /api/v1/sessions` | 历史列表（侧边栏） |
| `GET /api/v1/sessions/{id}` | 详情（报告/问答/结构化结果，纯读盘） |
| `PATCH /api/v1/sessions/{id}` | 重命名 |
| `DELETE /api/v1/sessions/{id}` | 删除 |
| `POST /api/v1/sessions/stream` | SSE 流式生成（进度 + 逐题推送；推荐） |
| `POST /api/v1/sessions` | 阻塞至全部完成（兼容；岗位必填） |

## 快速开始

### A. Windows 绿色版（发给别人用）

配置好授权服务后，使用实际 HTTPS 地址和打包公钥在开发机上构建。

```powershell
powershell -ExecutionPolicy Bypass -File packaging\build_windows.ps1 -ActivationUrl "https://license.example.com" -ActivationPublicKey "<打包公钥>"
```

产物：

- 文件夹：`dist\InterviewReview\`（内含 `InterviewReview.exe`）
- 压缩包：`dist\InterviewReview-vX.Y.Z-win64.zip`（版本见 `packaging\VERSION`）

把 **zip**（或整个文件夹）发给对方即可：解压后双击 `InterviewReview.exe`，在侧边栏底部「设置」填写**自己的** API Key。无需安装 Python。首次使用 AI 功能前输入购买后收到的激活码。包内为空白设置模板，不含构建者的密钥、会话或日志。每人建议单独一份文件夹；填过 Key 的目录不要再转发。未签名时 Windows / SmartScreen 可能提示拦截，选「仍要运行」即可。

绿色版首次使用 AI 功能前需输入购买后收到的激活码。两台设备可共用同一激活码（每码累计最多两台，绑定后不可解绑）。首次激活需要联网，激活后本机检查永久授权。AI 复盘和转写仍需要连接各自的服务。源码开发默认不强制授权；如需联调可自行配置 `INTERVIEW_ACTIVATION_URL` 与 `INTERVIEW_ACTIVATION_PUBLIC_KEY`。

### B. 源码开发

```bash
# 1. 安装依赖
pip install -r requirements.txt

# 2. 启动（二选一）
python run_desktop.py          # 独立窗口
python run_web.py              # 浏览器 http://127.0.0.1:8000/

# 3. 在侧边栏底部「设置」配置各环节模型（推荐）
#    源码也可选：copy .env.example .env 后填写 interview 作为回退
```

页面能力：新建复盘（按 1→3 序号引导填写，文稿或录音）· 面试准备 · 跨场复盘与训练闭环 · 历史侧边栏 · 设置 · 逐题先想再看 · 长篇报告段落筛选 · 重命名/删除/下载。

### CLI（可选）

```bash
python main.py --dialogue path\to\dialogue.docx --resume path\to\resume.pdf
python main.py --list
python main.py --show <session_id>
```

## 流水线对应关系

| 阶段 | 模块 | 说明 |
|------|------|------|
| FR1 | `src/parsers/` | PDF/DOCX → 纯文本；扫描件明确报错 |
| FR2 | `services/resume_summary.py` + `prompts/resume_summary.txt` | 简历 JSON 摘要 |
| FR3 | `services/dialogue_organize.py` + `prompts/dialogue_organize.txt` | → `interview_qa.md` |
| FR4 | `services/qa_splitter.py` | 切分为 QAItem |
| FR5 | `services/qa_analyzer.py` + `context_compress.py` + `qa_assessment*` / `qa_critique_improve*` | 会话级语义压缩上下文后，逐题两步串行分析 |
| FR6 | `services/report_generator.py` | → `interview_review.md` |

## 配置说明

日常在侧边栏「设置」配置，写入 `config/settings.json`。打包版不读 `.env`。源码开发可以把根目录 `.env` 当作回退，见 `.env.example` 与 [`模型配置指南.md`](模型配置指南.md)。上传录音时，还要在设置页配置阿里云录音识别。

开发机上这些环境变量仍可覆盖默认行为（见 `config/llm_config.py`）：

- `interview`：API Key；`LLM_BASE_URL` / `LLM_MODEL` 等可覆盖（默认 DeepSeek）
- `QA_ANALYSIS_CONCURRENCY`：逐题并发数（默认 5；可按模型限额调整为 3–6）
- `PERSIST_INTERMEDIATE`：是否额外写入 `output/` 兼容目录
- `SESSIONS_DIR`：会话根目录（默认 `data/sessions`）
- `LOG_DIR` / `LOG_LEVEL`：后台日志目录与级别（默认 `logs/` + INFO）

## 后台日志

启动后日志落在 `logs/`：

| 文件 | 内容 |
|------|------|
| `app.log` | 流水线 FR1–FR6、LLM 调用耗时/重试、业务异常 |
| `access.log` | HTTP 方法、路径、状态码、耗时、request_id |

可用环境变量 `LOG_LEVEL=DEBUG` 提高详细程度。日志滚动默认单文件约 5MB、保留 5 份。

## 隐私

按需求**不脱敏**。界面/接口会提示用户自行注意隐私；可通过 `persist=false` 减少落盘。

## 测试

```bash
pip install pytest
pytest tests/ -q
```
