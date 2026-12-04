"""Exercise the built desktop frontend against an isolated, restartable local backend."""
import hashlib
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
from urllib.request import build_opener, ProxyHandler

from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[1]
SAMPLE = b"The Puerto Rico field notebook records a tidal range of 0.72 metres at station Palma."
QUESTION = "What tidal range does the field notebook record at station Palma?"


def run():
    with tempfile.TemporaryDirectory() as tmp, sync_playwright() as pw:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        origin = f"http://127.0.0.1:{port}"
        def launch():
            proc = subprocess.Popen(
                [os.getenv("MUCARO_TEST_PYTHON", sys.executable), "-m", "uvicorn", "backend.app.main:app", "--port", str(port)],
                cwd=ROOT, env={**os.environ, "MUCARO_AI_DATA_DIR": tmp, "MUCARO_AI_CORS_ORIGINS": origin})
            for _ in range(100):
                try:
                    with build_opener(ProxyHandler({})).open(origin + "/health", timeout=1):
                        return proc
                except OSError:
                    if proc.poll() is not None:
                        raise RuntimeError("Local service exited")
                    time.sleep(.1)
            proc.kill()
            proc.wait()
            raise RuntimeError("Local service did not start")
        proc = launch()
        try:
            browser = pw.chromium.launch(executable_path=os.getenv("MUCARO_TEST_CHROMIUM"))
            context = browser.new_context(viewport={"width": 1360, "height": 900})
            external = []
            def local_only(route):
                if route.request.url.startswith(origin + "/"):
                    route.continue_()
                else:
                    external.append(route.request.url)
                    route.abort()
            context.route("**/*", local_only)
            context.add_init_script("Object.defineProperty(navigator,'onLine',{get:()=>false})")
            page = context.new_page()
            page.goto(origin)
            expect(page.get_by_role("heading", name="¿En qué trabajamos?")).to_be_visible()
            if output := os.getenv("MUCARO_INICIO_PREVIEW"):
                page.screenshot(path=output)
            page.locator('input[type=file]').set_input_files(dict(name="palma.txt", mimeType="text/plain", buffer=SAMPLE))
            page.get_by_text("Quitar selección").click()
            expect(page.get_by_text("Importar a Fuentes")).to_have_count(0)
            page.get_by_text("Deshacer · palma.txt").click()
            page.get_by_text("Importar a Fuentes").click()
            expect(page.get_by_text("fragmentos añadidos", exact=False)).to_be_visible()
            page.locator("#composer-input").fill(QUESTION)
            page.locator("#composer-input").press("Control+Enter")
            expect(page.get_by_role("button", name="Send message")).to_be_visible()
            chip = page.locator(".citation-chip").first
            chip.click(timeout=25000)
            expect(page.get_by_text(hashlib.sha256(SAMPLE).hexdigest(), exact=True)).to_be_visible()
            assert page.evaluate('localStorage.getItem("mucaro.draft.new")') is None

            def saved_answer():
                page.keyboard.press("Escape")
                page.get_by_role("button", name="Artifacts", exact=True).click()
                with page.expect_download() as ready:
                    page.get_by_role("button", name="Full answer record (.json)").click()
                payload = ready.value.path().read_bytes()
                assert QUESTION.encode() in payload
                return hashlib.sha256(payload).hexdigest()
            record_hash = saved_answer()
            page.close()
            proc.terminate()
            proc.wait(timeout=15)
            proc = launch()
            page = context.new_page()
            page.goto(origin)
            page.get_by_role("button", name="Continuar ·", exact=False).click()
            page.locator(".citation-chip").first.click()
            expect(page.get_by_text(hashlib.sha256(SAMPLE).hexdigest(), exact=True)).to_be_visible()
            assert saved_answer() == record_hash
            assert not external, external
            browser.close()
            print("PASS: local import, selection undo, offline cited answer and source hash after backend restart")
        finally:
            proc.terminate()
            proc.wait(timeout=15)


if __name__ == "__main__":
    run()
