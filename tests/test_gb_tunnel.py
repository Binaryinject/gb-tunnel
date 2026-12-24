"""Unit tests for gb-tunnel."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from gb_tunnel import (
    format_check_outcome,
    format_tunnel_color,
    format_watcher_status_label,
    watcher_script_path,
)


class TestGbTunnel(unittest.TestCase):
    def test_colors_and_watcher_labels(self):
        self.assertEqual(format_tunnel_color("online", False), "#6fd8a0")
        self.assertEqual(format_tunnel_color("starting", False), "#f5c96e")
        self.assertEqual(format_tunnel_color("offline", False), "#f48c84")
        self.assertEqual(format_watcher_status_label(False, False), "窗口监听: 未安装")
        self.assertEqual(format_watcher_status_label(True, False), "窗口监听: 未启动")
        self.assertEqual(format_watcher_status_label(True, True, "链路正常"), "窗口监听: 运行中  ·  链路正常")
        self.assertEqual(format_check_outcome("healthy: ok"), "链路正常")
        self.assertEqual(format_check_outcome("would_recover: stopped"), "检测到待恢复")
        self.assertEqual(format_check_outcome("timeout: net"), "探测超时(已保留进程)")
        self.assertEqual(format_check_outcome("skipped: other"), "已跳过")
        self.assertEqual(format_check_outcome("recovered: ok"), "已恢复")
        self.assertTrue(str(watcher_script_path(Path("C:/tmp"))).endswith("watch_gemini_window.pyw"))


if __name__ == "__main__":
    unittest.main()
