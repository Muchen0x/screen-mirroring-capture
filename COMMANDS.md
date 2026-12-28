# ScreenMirroringCapture 命令大全

## CLI 命令

| 命令 | 作用 |
|---|---|
| `python -m screen_mirroring_capture` | 命令行模式，启动所有协议捕获投屏 URL，打印到 stdout |
| `python -m screen_mirroring_capture --gui` | 启动 PySide6 图形界面 |
| `screen-mirroring-capture` | pip 安装后的 CLI 入口，同上 |
| `screen-mirroring-capture-gui` | pip 安装后的 GUI 入口，直接启动图形界面 |

## CLI 参数（`screen-mirroring-capture` / `python -m screen_mirroring_capture`）

| 参数 | 作用 |
|---|---|
| `--name NAME` | 设备名称（默认 MAGI） |
| `--port PORT` | DLNA 基础 HTTP 端口（默认 9090） |
| `--protocol PROTO [PROTO ...]` | 启用指定协议，如 `--protocol dlna airplay cast`（默认全开） |
| `--record FILE` | 捕获后用 ffmpeg 自动录制到文件 |
| `--duration HH:MM:SS` | 录制时长（ffmpeg 格式），如 `01:00:00` |
| `-v` / `--verbose` | 启用调试日志 |
| `--gui` | 启动图形界面 |
| `--diagnose` | 运行局域网发现与运行环境自检（UDP 1900 / mDNS / 协议端口 / VPN 虚拟网卡 / FFmpeg） |
| `--export-diagnostics [PATH]` | 一键导出脱敏诊断包（`.zip`，自动抹除 URL/日志中的鉴权参数） |

## 安装命令

| 命令 | 作用 |
|---|---|
| `pip install -e .` | 以可编辑模式安装项目到当前虚拟环境 |
| `pip install .` | 以正常模式安装项目 |
| `pip install screen-mirroring-capture` | 从 PyPI 安装（如已发布） |

## 构建命令（PyInstaller）

以下命令在项目根目录的 venv 中执行（`venv\Scripts\python.exe`），需先 `pip install -e .` 并安装 pyinstaller。

| 命令 | 作用 | 输出 |
|---|---|---|
| `venv\Scripts\python.exe scripts\generate_version_file.py` | 从 `pyproject.toml` 同步生成 Windows `version.txt`（支持 `--check` 校验） | `version.txt` |
| `venv\Scripts\python.exe -m PyInstaller --noconfirm ScreenMirroringCapture.spec` | 使用 spec 构建瘦身后的 PySide6 单文件 exe | `dist\ScreenMirroringCapture.exe` |
| `Compress-Archive -Path dist\ScreenMirroringCapture -DestinationPath dist\ScreenMirroringCapture-<版本>-OneDir.zip -Force` | 打包 OneDir 目录为 zip | `dist\ScreenMirroringCapture-<版本>-OneDir.zip` |

## 辅助脚本

| 命令 | 作用 |
|---|---|
| `run.bat` | 自动创建 venv → `pip install -e .` → 启动 GUI |
| `launch.vbs` | Windows 无控制台静默启动 `run.bat` |
| `python run.py` | PyInstaller 入口包装，启动 GUI（直接运行也可） |

## 开发与验证命令

以下命令在项目根目录执行（Windows 可使用 `venv\Scripts\python.exe`，需先安装开发依赖 `pip install -e ".[dev]"`）：

| 命令 | 作用 |
|---|---|
| `python -m ruff check screen_mirroring_capture tests scripts run.py` | 运行 Ruff 静态代码风格与导入检查 |
| `python -m mypy --show-error-codes` | 运行全包静态类型检查（`screen_mirroring_capture` / `scripts` / `run.py`，可附加 `--platform linux` 做跨平台校验） |
| `python -m compileall -q screen_mirroring_capture tests scripts run.py` | 编译校验全仓 Python 语法 |
| `python -m unittest discover -s tests -v` | 运行全量单元测试与三协议本地回环 E2E 集成测试 |
