#!/usr/bin/env python3
"""End-to-end Chromium regression test for real FastAPI auth, sessions, and password reset."""

from __future__ import annotations

import importlib.util
import json
import logging
import re
import socket
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import uvicorn
from playwright.sync_api import expect, sync_playwright

from server.app import create_app
from server.config import Settings

spec = importlib.util.spec_from_file_location("generation_ui", ROOT / "tests/generation-ui.py")
generation_ui = importlib.util.module_from_spec(spec)
spec.loader.exec_module(generation_ui)


class MemoryLogHandler(logging.Handler):
    def __init__(self):
        super().__init__()
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(record.getMessage())


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def main() -> None:
    port = free_port()
    base = f"http://127.0.0.1:{port}"
    log_capture = MemoryLogHandler()
    auth_logger = logging.getLogger("brick_it.auth")
    auth_logger.setLevel(logging.INFO)
    auth_logger.addHandler(log_capture)

    with tempfile.TemporaryDirectory(prefix="brickit-auth-ui-") as tmp:
        settings = Settings(records_dir=Path(tmp) / "records", model="", demo_account_enabled=True)
        app = create_app(settings)
        config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
        server = uvicorn.Server(config)
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        for _ in range(100):
            if server.started:
                break
            time.sleep(0.05)
        assert server.started, "Local FastAPI server failed to start"

        errors: list[str] = []
        try:
            with sync_playwright() as p:
                browser = p.chromium.launch(**generation_ui.browser_options(p, False))
                context = browser.new_context(viewport={"width": 1440, "height": 900})
                page = context.new_page()
                page.on("pageerror", lambda err: errors.append(str(err)))

                # 1. Guest lands on studio home -> sees login prompt & AI settings auth guard
                page.goto(base, wait_until="networkidle")
                expect(page.locator("body")).to_have_attribute("data-ready", "true")
                expect(page.locator("#generation-status")).to_contain_text("请先登录工作室通行证")
                expect(page.locator('#generation-status a[href="./login.html"]')).to_be_visible()
                page.locator("#user-settings-button").click()
                expect(page.locator("#ai-settings-badge")).to_have_text("需登录")
                expect(page.locator("#ai-settings-status")).to_contain_text("请先登录工作室通行证")

                # 2. Navigate to login.html and sign in using local demo account button
                page.locator('#studio-pass-strip a[href="./login.html"]').click()
                page.wait_for_url(f"{base}/login.html")
                expect(page.locator("body")).to_have_attribute("data-ready", "true")
                page.locator("#demo-fill-btn").click()
                page.locator("#login-submit").click()
                page.wait_for_url(f"{base}/")
                expect(page.locator("#header-pass-link")).to_contain_text("builder")

                # 3. Sign out from user panel
                page.locator("#user-settings-button").click()
                expect(page.locator("#studio-pass-strip")).to_contain_text("builder@brick.it")
                page.locator('[data-action="signout-pass"]').click()
                expect(page.locator("#header-pass-link")).to_contain_text("登录")
                expect(page.locator("#generation-status")).to_contain_text("请先登录工作室通行证")

                # 4. Register a brand-new user and verify session persists across reload
                page.goto(f"{base}/login.html?tab=register", wait_until="networkidle")
                page.locator("#register-name").fill("林间搭砖人")
                page.locator("#register-email").fill("lin@example.com")
                page.locator("#register-password").fill("BrickStudio2026!")
                page.locator("#register-submit").click()
                page.wait_for_url(f"{base}/")
                expect(page.locator("#header-pass-link")).to_contain_text("林间搭砖人")
                page.reload(wait_until="networkidle")
                expect(page.locator("#header-pass-link")).to_contain_text("林间搭砖人")

                # 5. Revisit login.html -> active pass card -> switch account -> sign in by creator name
                page.goto(f"{base}/login.html", wait_until="networkidle")
                expect(page.locator("#active-pass-view")).to_be_visible()
                expect(page.locator("#active-pass-name")).to_have_text("林间搭砖人")
                page.locator("#switch-account-btn").click()
                expect(page.locator("#login-form")).to_be_visible()
                page.locator("#login-account").fill("林间搭砖人")
                page.locator("#login-password").fill("BrickStudio2026!")
                page.locator("#login-submit").click()
                page.wait_for_url(f"{base}/")
                expect(page.locator("#header-pass-link")).to_contain_text("林间搭砖人")

                # 6. Password reset via dev log link -> confirm new password -> sign in
                page.locator("#user-settings-button").click()
                page.locator('[data-action="signout-pass"]').click()
                expect(page.locator("#header-pass-link")).to_contain_text("登录")

                page.goto(f"{base}/login.html", wait_until="networkidle")
                page.locator("#open-recover-btn").click()
                page.locator("#recover-email").fill("lin@example.com")
                page.locator("#recover-submit").click()
                expect(page.locator("#recover-status")).to_contain_text("重置指引已发送")

                reset_urls = [
                    m.group(0)
                    for msg in log_capture.messages
                    for m in [re.search(r"http://127\.0\.0\.1:\d+/login\.html\?reset_token=[^\s]+", msg)]
                    if m
                ]
                assert reset_urls, f"Expected reset URL in server logs, got: {log_capture.messages}"
                page.goto(reset_urls[-1], wait_until="networkidle")
                expect(page.locator("#reset-confirm-form")).to_be_visible()
                page.locator("#reset-new-password").fill("NewBrickPass2026!")
                page.locator("#reset-confirm-submit").click()
                page.wait_for_url(f"{base}/")
                expect(page.locator("#header-pass-link")).to_contain_text("林间搭砖人")

                browser.close()
            assert not errors, errors
            print(json.dumps({"passed": [
                "访客态AI权限门禁与登录引导",
                "本地演示账号一键填入与真实会话登录",
                "退出登录即时清除Cookie与状态",
                "新用户注册及刷新会话保持",
                "已检录通行证卡片与创作者称呼登录",
                "密码重置申请、日志链接与新密码设置闭环",
            ]}, ensure_ascii=False))
        finally:
            server.should_exit = True
            thread.join(timeout=5)
            auth_logger.removeHandler(log_capture)


if __name__ == "__main__":
    main()
