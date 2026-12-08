# Fixed render check, shared by the run_demo tool and the output guardrail. The model never writes this code.

# The policy a demo runs under, both in this check and where the app serves it (GET /api/figures/{id}/file), so that a
# demo that passes here also works in the chat. `sandbox` gives it an origin of its own: it can run its script but cannot
# reach the app, and localStorage, sessionStorage and cookies throw. `default-src 'none'` allows nothing from the network.
DEMO_POLICY = (
    "sandbox allow-scripts allow-forms allow-modals; default-src 'none'; script-src 'unsafe-inline' 'unsafe-eval'; "
    "style-src 'unsafe-inline'; img-src data: blob:; font-src data:; media-src data: blob:; form-action 'none'; base-uri 'none'"
)

# Runs inside the sandbox: python _demo_check.py <html path> <policy>. The sandbox has no network access.
# The verdict fails on a load error, a console error, an uncaught error or any attempt to reach another address.
DEMO_CHECK = r'''
import json, sys
from playwright.sync_api import sync_playwright

html_path, policy = sys.argv[1], sys.argv[2]
URL = "http://demo.invalid/demo.html"
console_errors, page_errors, blocked = [], [], []
loaded, title = False, ""

def route(r):
    url = r.request.url
    if url == URL:
        r.fulfill(status=200, body=html, headers={"content-type": "text/html; charset=utf-8", "content-security-policy": policy})
    elif url.endswith("/favicon.ico"):
        r.fulfill(status=204, body="")
    else:
        blocked.append(url)
        r.abort()

try:
    with open(html_path, "rb") as f:
        html = f.read()
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_context(viewport={"width": 760, "height": 600}).new_page()  # about the size of the chat card
        page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
        page.on("pageerror", lambda e: page_errors.append(str(e)))
        page.route("**/*", route)
        page.goto(URL, wait_until="load", timeout=15000)
        page.wait_for_timeout(500)
        loaded, title = True, page.title()
        browser.close()
except Exception as e:
    page_errors.append(f"load failed: {str(e)[-300:]}")

report = {
    "passed": loaded and not console_errors and not page_errors and not blocked,
    "title": title,
    "console_errors": [m[:300] for m in console_errors[:10]],
    "page_errors": [m[:300] for m in page_errors[:10]],
    "blocked_external_requests": len(blocked),
}
print("===DEMO_CHECK===")
print(json.dumps(report))
'''
