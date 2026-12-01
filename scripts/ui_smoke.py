"""Automated browser smoke test for the VoxEval UI.

Uses a throwaway headless Chrome with fake microphone flags and the agent-browser CLI.
Requires: agent-browser on PATH, Chrome/Chromium, and a running server on localhost:7860.
Prints PASS/FAIL per step; exits non-zero if any step fails.
"""

import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

BASE = os.getenv("VOXEVAL_BASE_URL", "http://localhost:7860")
CDP_PORT = int(os.getenv("VOXEVAL_CDP_PORT", "9333"))
SESSION = f"voxeval-smoke-{int(time.time())}"


def ab(*args: str) -> str:
    result = subprocess.run(
        ["agent-browser", "--session", SESSION, *args],
        capture_output=True,
        text=True,
        timeout=90,
    )
    if result.returncode != 0:
        raise RuntimeError(f"agent-browser {args} failed: {result.stderr.strip()}")
    return result.stdout.strip()


def check(name: str, condition: bool, detail: str = "") -> bool:
    print(f"[{'PASS' if condition else 'FAIL'}] {name}{(' — ' + detail) if detail else ''}")
    return condition


def wait_for_text(text: str, timeout: int = 60) -> str:
    deadline = time.time() + timeout
    last = ""
    while time.time() < deadline:
        last = ab("snapshot", "-i", "-c")
        if text.lower() in last.lower():
            return last
        time.sleep(2)
    return last


def main() -> None:
    if not shutil.which("agent-browser"):
        print("SKIP: agent-browser not installed")
        return

    chrome = shutil.which("google-chrome") or shutil.which("chromium")
    if not chrome:
        print("SKIP: no Chrome/Chromium binary found")
        return

    profile = tempfile.mkdtemp(prefix="voxeval-smoke-")
    browser = subprocess.Popen(
        [
            chrome,
            "--headless=new",
            "--no-sandbox",
            "--disable-gpu",
            f"--remote-debugging-port={CDP_PORT}",
            f"--user-data-dir={profile}",
            "--use-fake-ui-for-media-stream",
            "--use-fake-device-for-media-stream",
            "--autoplay-policy=no-user-gesture-required",
            "about:blank",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    failures = 0
    try:
        time.sleep(3)
        ab("connect", str(CDP_PORT))
        ab("open", f"{BASE}/prebuilt/")
        snapshot = ab("snapshot", "-i", "-c")
        failures += not check("UI renders", "Pipecat Playground" in snapshot)
        failures += not check("Connect button present", "Connect" in snapshot)

        ab("find", "role", "button", "click", "--name", "Connect")
        connected = wait_for_text("Disconnect")
        failures += not check("WebRTC connected", "Disconnect" in connected)

        convo = ab("snapshot", "-i", "-c")
        failures += not check("Bot audio active", "Bot Audio" in convo)

        ab("find", "role", "button", "click", "--name", "Disconnect")
        time.sleep(3)
        final = ab("snapshot", "-i", "-c")
        failures += not check("Disconnected cleanly", "Connect" in final)
    except Exception as exc:
        print(f"[FAIL] smoke run: {exc}")
        failures += 1
    finally:
        try:
            ab("close")
        except Exception:
            pass
        browser.terminate()
        try:
            browser.wait(timeout=10)
        except subprocess.TimeoutExpired:
            browser.kill()
        shutil.rmtree(profile, ignore_errors=True)

    print(f"\nUI smoke: {'PASS' if failures == 0 else f'{failures} failure(s)'}")
    raise SystemExit(1 if failures else 0)


if __name__ == "__main__":
    main()
