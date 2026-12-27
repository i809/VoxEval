"""Automated browser smoke test for the VoxEval UI.

Uses a throwaway headless Chrome with fake microphone flags and the agent-browser CLI.
Requires: agent-browser on PATH, Chrome/Chromium, and a running server on localhost:7860.
Prints PASS/FAIL per step; exits non-zero if any step fails.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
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


def post_json(path: str, payload: dict, timeout: int = 120) -> tuple[int, dict]:
    request = urllib.request.Request(
        f"{BASE}{path}",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read() or b"{}")


def wait_eval(expression: str, needle: str, timeout: int = 120) -> str:
    """Poll a DOM expression until it contains the needle (snapshots omit static text)."""
    deadline = time.time() + timeout
    last = ""
    while time.time() < deadline:
        last = ab("eval", expression)
        if needle.lower() in last.lower():
            return last
        time.sleep(2)
    return last


def submit_setup_form() -> None:
    """Fill and submit the real /setup form, then wait for the rubric review."""
    ab("fill", "#candidate_name", "Smoke Candidate")
    ab("fill", "#role_title", "Backend Engineer")
    ab("fill", "#resume_text", "Built a Raft-backed KV store with fsync-batched WAL and snapshot compaction.")
    ab("find", "role", "button", "click", "--name", "Prepare interview")
    review = wait_eval("document.getElementById('review').innerText", "expected concepts", 180)
    if "check the questions" not in review.lower():
        raise RuntimeError(f"Rubric review did not appear: {review[:300]}")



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
        status, _ = post_json("/start", {"transport": "webrtc"})
        failures += not check("Unprepared /start is gated", status == 403, f"status={status}")

        ab("connect", str(CDP_PORT))
        ab("open", f"{BASE}/setup")
        submit_setup_form()
        failures += not check("Rubric review shown before call", True)

        ab("find", "role", "button", "click", "--name", "Start interview")
        heading = wait_eval("document.querySelector('h1').textContent", "Interview room", 30)
        failures += not check(
            "Interview room renders", "interview room" in heading.lower()
        )
        progress = wait_eval("document.getElementById('progress').textContent", "Question", 30)
        failures += not check("Question progress shown", "question" in progress.lower(), progress)

        ab("find", "role", "button", "click", "--name", "Join interview")
        status = wait_eval(
            "document.getElementById('status').textContent", "Connected", 120
        )
        failures += not check("WebRTC connected", "connected" in status.lower(), status)

        transcript = wait_eval(
            "document.querySelectorAll('.turn.bot').length >= 1 ? 'BOT_TURN' : 'WAIT'",
            "BOT_TURN",
            90,
        )
        failures += not check("Bot turn recorded", "BOT_TURN" in transcript, transcript)

        ab("find", "role", "button", "click", "--name", "End interview")
        ready = wait_eval(
            "document.getElementById('status').textContent", "Scorecard ready", 180
        )
        failures += not check(
            "Scorecard generated", "scorecard ready" in ready.lower(), ready
        )
        ab("find", "role", "link", "click", "--name", "Open scorecard")
        page = wait_eval("document.body.innerText", "question ledger", 60)
        failures += not check("Scorecard page renders", "question ledger" in page.lower())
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
