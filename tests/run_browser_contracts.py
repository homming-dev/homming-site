"""Check the site's public alpha entry in an isolated local Chromium context."""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

SITE = Path(__file__).resolve().parents[1]
FIXTURE = Path("tests/fixtures/alpha-access-v1.json")


class HarnessError(Exception):
    def __init__(self, code):
        self.details = {"code": code}
        super().__init__(code)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def inside(path, directory):
    return path == directory or directory in path.parents


def local_file(root, name):
    path = (root / name).resolve()
    if not inside(path, root) or not path.is_file():
        raise HarnessError("invalid_local_fixture_path")
    return path


def output_directory(value, site):
    path = Path(value).expanduser().resolve()
    if any(inside(path, root) for root in (SITE, site)):
        raise HarnessError("output_must_be_outside_source_repositories")
    if any((parent / ".git").exists() for parent in (path, *path.parents)):
        raise HarnessError("output_must_be_outside_git_repositories")
    if path.exists():
        raise HarnessError("output_directory_already_exists")
    path.mkdir(parents=True)
    return path


def load_suite(site, hashes):
    fixture_path = local_file(site, FIXTURE)
    source_path = local_file(site, "index.html")
    inputs = {path: path.read_bytes() for path in (fixture_path, source_path)}
    hashes["fixture_sha256"] = digest(inputs[fixture_path])
    hashes["source_sha256"] = {"index.html": digest(inputs[source_path])}
    fixture = json.loads(inputs[fixture_path])
    if fixture.get("kind") != "static_site_browser_fixture":
        raise HarnessError("unsupported_fixture_kind")
    cases = fixture["cases"]
    if not cases or len({case["id"] for case in cases}) != len(cases):
        raise HarnessError("invalid_case_ids")
    return cases, inputs


class QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, *_args):
        pass  # Never log URLs, query values or request bodies.


@contextmanager
def local_server(site):
    server = ThreadingHTTPServer(
        ("127.0.0.1", 0), partial(QuietHandler, directory=str(site))
    )
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        yield "http://127.0.0.1:" + str(server.server_port)
    finally:
        server.shutdown()
        server.server_close()
        worker.join()


def is_public_join(url):
    parts = urlsplit(url)
    hostname = parts.hostname or ""
    return (
        parts.scheme in {"tel", "sms", "kakaotalk"}
        or hostname.endswith((".kakao.com", ".kakao.link"))
        or bool(
            {"start", "join", "signup", "onboarding", "invite"}
            & set(parts.path.split("/"))
        )
    )


def run_case(browser, origin, case, blocked_hosts, timeout_error):
    context = browser.new_context(
        java_script_enabled=case["javascript_enabled"],
        locale=case["locale"],
        viewport=case["viewport"],
        reduced_motion="reduce",
        service_workers="block",
        accept_downloads=False,
    )
    join_requests, writes, errors = [], [], []
    origin_parts = urlsplit(origin)

    def route(request_route):
        request = request_route.request
        parts = urlsplit(request.url)
        if is_public_join(request.url):
            join_requests.append(True)
        non_read = request.method not in {"GET", "HEAD"}
        if non_read:
            writes.append(True)
        if (parts.scheme, parts.netloc) != (origin_parts.scheme, origin_parts.netloc):
            if parts.hostname:
                blocked_hosts.add(parts.hostname)
            request_route.abort()
        elif non_read:
            request_route.abort()
        else:
            request_route.continue_()

    context.route("**/*", route)
    if hasattr(context, "route_web_socket"):
        context.route_web_socket("**/*", lambda socket: socket.close())
    page = context.new_page()
    page.set_default_timeout(3000)
    page.on("pageerror", lambda _error: errors.append(True))
    try:
        landing = origin + "/index.html"
        notice = page.locator("#pilot")
        page.goto(landing, wait_until="domcontentloaded")
        expected = case["expected"]
        checks = {
            "language": page.locator("html").get_attribute("lang") == expected["lang"],
            "notice_title": notice.get_by_role(
                "heading", name=expected["title"], exact=True
            ).is_visible(),
            "private_link_instruction": notice.get_by_text(
                expected["instruction"], exact=True
            ).is_visible(),
            "no_public_signup_fields": page.locator(
                'form, input, textarea, select, button[type="submit"], [contenteditable="true"]'
            ).count()
            == 0,
            "no_public_join_link": notice.locator("a, button").count() == 0
            and not any(
                is_public_join(href)
                for href in page.locator("a[href]").evaluate_all(
                    "(anchors) => anchors.map((anchor) => anchor.href)"
                )
            ),
        }
        if not case["javascript_enabled"]:
            checks["korean_fallback"] = notice.locator(
                "noscript [lang=ko]"
            ).is_visible()

        for key, selector in (("main", ".cta-row a"), ("footer", ".foot-left a")):
            cta = page.locator(selector)
            label = cta.locator("[data-i18n]")
            expected_label = label.text_content() == expected[key + "_cta"]
            try:
                cta.click()
                page.wait_for_url(landing + "#pilot")
            except timeout_error:
                checks[key + "_cta"] = False
            else:
                checks[key + "_cta"] = expected_label
            page.goto(landing, wait_until="domcontentloaded")

        checks.update(
            no_public_join_request=not join_requests,
            no_write_request=not writes,
            no_script_error=not errors,
        )
        return {"id": case["id"], "passed": all(checks.values()), "checks": checks}
    finally:
        context.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--browser-executable",
        required=True,
        type=Path,
        help="Existing Chromium executable; no download or installation is attempted",
    )
    parser.add_argument(
        "--out-dir",
        required=True,
        help="New result directory outside every Git repository",
    )
    parser.add_argument(
        "--site-root",
        type=Path,
        default=SITE,
        help="Local site copy containing the landing and fixture (default: this checkout)",
    )
    args = parser.parse_args()
    site = args.site_root.expanduser().resolve()
    report = {
        "observed_at_utc": datetime.now(timezone.utc).isoformat(),
        "status": "harness_error",
        "results": [],
        "browser_version": None,
        "blocked_external_hostnames": [],
        "external_network_sent": False,
        "live_signup_sent": False,
        "hashes": {"runner_sha256": digest(Path(__file__).read_bytes())},
    }
    out = None
    blocked = set()
    browser_error_type = RuntimeError
    try:
        out = output_directory(args.out_dir, site)
        cases, inputs = load_suite(site, report["hashes"])
        executable = args.browser_executable.expanduser().resolve()
        if not executable.is_file():
            raise HarnessError("browser_executable_missing")
        try:
            from playwright.sync_api import Error as BrowserError
            from playwright.sync_api import TimeoutError as BrowserTimeout
            from playwright.sync_api import sync_playwright
        except ImportError:
            raise HarnessError(
                "playwright_not_installed_in_selected_interpreter"
            ) from None
        browser_error_type = BrowserError
        with local_server(site) as origin, sync_playwright() as runtime:
            browser = runtime.chromium.launch(
                headless=True,
                executable_path=str(executable),
                args=[
                    "--disable-background-networking",
                    "--disable-component-update",
                    "--disable-sync",
                ],
            )
            try:
                report["browser_version"] = browser.version
                for case in cases:
                    report["results"].append(
                        run_case(browser, origin, case, blocked, BrowserTimeout)
                    )
            finally:
                browser.close()
        report["blocked_external_hostnames"] = sorted(blocked)
        if any(path.read_bytes() != data for path, data in inputs.items()):
            raise HarnessError("source_or_fixture_changed_during_run")
        report["passed"] = sum(result["passed"] for result in report["results"])
        report["total"] = len(cases)
        report["status"] = (
            "passed" if report["passed"] == report["total"] else "contract_failed"
        )
    except HarnessError as error:
        report["harness_error"] = error.details
    except (KeyError, TypeError, ValueError):
        report["harness_error"] = {"code": "malformed_fixture_or_registry"}
    except (OSError, RuntimeError, browser_error_type):
        # Avoid persisting Playwright tracebacks containing URLs or input values.
        report["harness_error"] = {"code": "browser_or_local_server_error"}
    report["blocked_external_hostnames"] = sorted(blocked)
    if out is not None:
        (out / "report.json").write_text(json.dumps(report, indent=2) + "\n")
    print(
        json.dumps(
            {
                "status": report["status"],
                "passed": report.get("passed", 0),
                "total": report.get("total", 0),
                "harness_error": report.get("harness_error"),
            }
        )
    )
    return (
        0
        if report["status"] == "passed"
        else 1
        if report["status"] == "contract_failed"
        else 2
    )


if __name__ == "__main__":
    sys.exit(main())
