# gb-tunnel

独立的 Pipi `frpc` 隧道控制器、Windows 开机自启脚本与事件驱动 Gemini 窗口监听工具。仅依赖 `gb-core`（复用其隐藏子进程封装）。

## 目录结构

- `src/gb_tunnel/controller.py`：`TunnelController`（线程安全的状态缓存与异步启停）、`format_tunnel_color()`、`is_installed()`、`tunnel_dir()`，以及窗口监听状态检测/标签格式化函数（`is_window_watcher_running()`、`format_watcher_status_label()`、`format_check_outcome()`、`watcher_script_path()`）。
- `scripts/start_bridge_pipi.pyw`：Windows 登录自启脚本，负责无控制台拉起 Gemini Bridge 与 Pipi 隧道。
- `scripts/watch_gemini_window.pyw`：事件驱动窗口监听脚本，负责监测 Gemini 窗口状态与 Pipi 链路健康状况。

## 安装

### 从 GitHub 安装到 Gemini Bridge 环境

```powershell
uv pip install --python "$env:LOCALAPPDATA\GeminiBridge\install\venv\Scripts\python.exe" "git+https://github.com/Binaryinject/gb-core.git" "git+https://github.com/Binaryinject/gb-tunnel.git"
```

### 本地开发（可编辑安装）

```powershell
uv pip install --python "$env:LOCALAPPDATA\GeminiBridge\install\venv\Scripts\python.exe" --no-deps -e ..\gb-core -e .
```

## 测试

```powershell
& "$env:LOCALAPPDATA\GeminiBridge\install\venv\Scripts\python.exe" -I tests\test_gb_tunnel.py -v
```

## 安全说明

仓库仅包含代码与脚本，不包含任何本地 `*.toml` 配置文件、证书、私钥或 Token。运行时配置均读取自用户本机 `%LOCALAPPDATA%\GeminiBridge\pipi-tunnel\` 目录。
