# gb-tunnel

Standalone Pipi `frpc` tunnel controller, logon starter, and event-driven Gemini window watcher.

## Layout

- `src/gb_tunnel/controller.py`: `TunnelController`, `format_tunnel_color`, `is_installed`, `tunnel_dir`, and window-watcher status/lifecycle helpers.
- `scripts/start_bridge_pipi.pyw`: Windows logon starter script for Bridge + Pipi tunnel.
- `scripts/watch_gemini_window.pyw`: Event-driven window watcher that monitors Gemini window state and Pipi link health.

## Install

```powershell
uv pip install --python <venv>\Scripts\python.exe -e ..\gb-core -e .
```
