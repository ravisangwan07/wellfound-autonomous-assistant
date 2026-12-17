"""Playwright Wellfound automation worker (--login-only, --dry-run, --live, --resume)."""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import random
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from playwright.sync_api import BrowserContext, Page, TimeoutError as PlaywrightTimeoutError, sync_playwright

from src.database import WellfoundDatabase
from src.gemini_brain import GeminiBrain
from src.notifier import Notifier

logger = logging.getLogger("wellfound_worker")
WELLFOUND_LOGIN_URL = "https://wellfound.com/login"
WELLFOUND_JOBS_URL = "https://wellfound.com/jobs"
WELLFOUND_SEARCH_URLS = [
    "https://wellfound.com/jobs",
    "https://wellfound.com/role/r/python-developer",
    "https://wellfound.com/role/r/machine-learning-engineer",
    "https://wellfound.com/role/r/backend-engineer",
    "https://wellfound.com/role/r/software-engineer",
    "https://wellfound.com/role/r/full-stack-engineer",
]
DEFAULT_USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"


class SecurityGateTriggered(RuntimeError):
    pass


class CircuitBreakerTripped(RuntimeError):
    pass


def human_delay(min_s: float = 5.0, max_s: float = 11.0) -> None:
    time.sleep(random.uniform(min_s, max_s))


def load_profile(path: str | Path = "profile.json") -> dict[str, Any]:
    return json.loads(Path(path).read_text(encoding="utf-8"))


class WellfoundWorker:
    def __init__(
        self,
        profile: dict[str, Any],
        db: WellfoundDatabase,
        brain: GeminiBrain | None,
        notifier: Notifier,
        chrome_profile_dir: str | Path = "data/chrome_profile",
        headless: bool = True,
    ) -> None:
        self.profile = profile
        self.db = db
        self.brain = brain
        self.notifier = notifier
        self.chrome_profile_dir = Path(chrome_profile_dir)
        self.chrome_profile_dir.mkdir(parents=True, exist_ok=True)
        self.headless = headless
        limits = profile.get("limits", {})
        self.daily_cap = int(limits.get("wellfound_daily_cap", 15))
        self.min_delay = float(limits.get("min_action_delay_seconds", 5.0))
        self.max_delay = float(limits.get("max_action_delay_seconds", 12.0))
        self.max_selector_failures = int(limits.get("max_consecutive_selector_failures", 3))

    def _launch_context(self, playwright: Any, headless: bool) -> BrowserContext:
        kwargs: dict[str, Any] = {
            "user_data_dir": str(self.chrome_profile_dir),
            "channel": "chromium",
            "headless": headless,
            "user_agent": DEFAULT_USER_AGENT,
            "viewport": {"width": 1366, "height": 860},
            "args": ["--disable-blink-features=AutomationControlled"],
        }
        if not Path(playwright.chromium.executable_path).exists():
            cands = sorted(Path.home().glob(".cache/ms-playwright/chromium-*/chrome-linux*/chrome"))
            if cands:
                kwargs["executable_path"] = str(cands[-1])
        return playwright.chromium.launch_persistent_context(**kwargs)

    @staticmethod
    def _first_visible(root: Any, selectors: list[str], timeout_ms: int = 2500) -> Any | None:
        for sel in selectors:
            try:
                loc = root.locator(sel).first
                if loc.count() > 0:
                    loc.wait_for(state="visible", timeout=timeout_ms)
                    return loc
            except Exception:
                continue
        return None

    @staticmethod
    def _get_tailored_resume_path(title: str, company: str, jd_text: str) -> Path | None:
        career_dir = Path(__file__).resolve().parents[2] / "career-ops-assistant"
        py_bin = career_dir / ".venv/bin/python"
        cli = career_dir / "resume_cli.py"
        if not py_bin.exists() or not cli.exists():
            return None
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile("w", suffix=".txt", encoding="utf-8", delete=False) as tf:
                tf.write(jd_text or title)
                tmp_path = Path(tf.name)
            proc = subprocess.run([str(py_bin), str(cli), "--title", title, "--company", company, "--jd-file", str(tmp_path)], capture_output=True, text=True, timeout=45, check=False)
            if proc.returncode == 0:
                out = Path((proc.stdout or "").strip().splitlines()[-1])
                if out.exists():
                    return out
        except Exception:
            pass
        finally:
            if tmp_path and tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
        return None

    def _check_gate(self, page: Page) -> None:
        url = (page.url or "").lower()
        title = (page.title() or "").lower()
        if "/login" in url or "verify you are human" in title or "just a moment" in title:
            msg = f"Wellfound login/security gate detected at {page.url}. Run --login-only then --resume."
            self.db.pause_worker(msg)
            self.notifier.send_urgent_alert("Login / Security Gate", msg)
            raise SecurityGateTriggered(msg)

    def _record_selector_failure(self, reason: str) -> None:
        cnt = self.db.increment_selector_failures(reason)
        if cnt >= self.max_selector_failures:
            msg = f"Paused after {cnt} consecutive selector failures: {reason}"
            self.db.pause_worker(msg)
            self.notifier.send_urgent_alert("Selectors Failed 3x", msg)
            raise CircuitBreakerTripped(msg)

    def login_only(self, timeout_seconds: int = 600) -> None:
        logger.info("Opening Wellfound login at %s", WELLFOUND_LOGIN_URL)
        with sync_playwright() as p:
            ctx = self._launch_context(p, headless=False)
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.goto(WELLFOUND_LOGIN_URL, wait_until="domcontentloaded", timeout=45000)
            print("\n=== MANUAL WELLFOUND LOGIN ===")
            print("1. Log in manually in the browser window.")
            print("2. Close the browser window once your Wellfound Jobs feed loads.")
            deadline = time.time() + timeout_seconds
            try:
                while time.time() < deadline and not page.is_closed():
                    time.sleep(2)
            except KeyboardInterrupt:
                pass
            finally:
                try:
                    ctx.close()
                except Exception:
                    pass

    def _collect_urls_from_page(
        self,
        page: Page,
        target_url: str,
        mode: str,
        seen_urls: set[str],
    ) -> tuple[list[tuple[str, str]], int]:
        """Load a Wellfound search/role URL, scroll for lazy results, and collect unseen job URLs."""
        page.goto(target_url, wait_until="domcontentloaded", timeout=45000)
        human_delay(self.min_delay, self.max_delay)
        self._check_gate(page)

        for _ in range(3):
            try:
                page.mouse.wheel(0, 2200)
                time.sleep(1.5)
            except Exception:
                break

        cards = None
        for sel in ("[data-test='StartupResult']", "div[class*='styles_component'] a[href*='/jobs/']", "a[href*='/jobs/']"):
            try:
                page.wait_for_selector(sel, timeout=7000)
                loc = page.locator(sel)
                if loc.count() > 0:
                    cards = loc
                    break
            except PlaywrightTimeoutError:
                continue
        if cards is None:
            return [], 0

        raw_count = cards.count()
        collected: list[tuple[str, str]] = []
        for idx in range(min(raw_count, 80)):
            card = cards.nth(idx)
            try:
                link = card if card.evaluate("el => el.tagName === 'A'") else card.locator("a[href*='/jobs/']").first
                if link.count() == 0:
                    continue
                href = (link.get_attribute("href") or "").split("?")[0]
            except Exception:
                continue
            if not href or "/jobs/" not in href:
                continue
            if href.startswith("/"):
                href = f"https://wellfound.com{href}"
            if href in seen_urls:
                continue
            seen_urls.add(href)
            job_id = hashlib.sha1(href.encode("utf-8")).hexdigest()[:16]
            if self.db.is_job_seen(job_id, ignore_statuses=() if mode == "dry-run" else ("dry_run",)):
                continue
            collected.append((job_id, href))
        return collected, raw_count

    def run(self, mode: str = "dry-run", max_jobs: int | None = None) -> dict[str, Any]:
        assert self.brain is not None
        paused, reason = self.db.is_worker_paused()
        if paused:
            return {"status": "paused", "reason": reason}

        limit = max_jobs if max_jobs is not None else (5 if mode == "dry-run" else 30)
        results: list[dict[str, Any]] = []
        evaluated = 0
        applied = 0
        search_urls: list[str] = self.profile.get("search", {}).get("wellfound_urls") or WELLFOUND_SEARCH_URLS

        with sync_playwright() as p:
            ctx = self._launch_context(p, headless=self.headless)
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            try:
                seen_urls: set[str] = set()
                candidate_jobs: list[tuple[str, str]] = []
                total_raw_cards = 0
                for target_url in search_urls:
                    try:
                        found, raw_cnt = self._collect_urls_from_page(page, target_url, mode, seen_urls)
                        total_raw_cards += raw_cnt
                        candidate_jobs.extend(found)
                        logger.info("Wellfound URL %s yielded %d raw cards (%d unseen).", target_url, raw_cnt, len(found))
                        if len(candidate_jobs) >= limit * 2:
                            break
                    except (SecurityGateTriggered, CircuitBreakerTripped):
                        raise
                    except Exception as exc:
                        logger.warning("Failed collecting Wellfound URL %s: %s", target_url, exc)

                if total_raw_cards == 0:
                    self._record_selector_failure(f"No Wellfound job listings found across {len(search_urls)} URLs")
                    return {"status": "failed", "evaluated": 0, "applied": 0}
                self.db.reset_selector_failures()

                for job_id, href in candidate_jobs:
                    if evaluated >= limit:
                        break
                    can_apply, _ = self.db.can_apply_today(self.daily_cap)
                    if mode == "live" and not can_apply:
                        break

                    try:
                        page.goto(href, wait_until="domcontentloaded", timeout=45000)
                        human_delay(3.0, 6.0)
                        self._check_gate(page)
                        title_loc = self._first_visible(page, ["h1", "h2"], timeout_ms=3000)
                        title = (title_loc.inner_text(timeout=1500) if title_loc else "Startup Role").strip()
                        jd_text = (page.locator("main").inner_text(timeout=3000) if page.locator("main").count() > 0 else page.locator("body").inner_text(timeout=3000) or "").strip()
                        comp_loc = self._first_visible(page, ["a[href*='/company/']", "h2"], timeout_ms=1500)
                        company = (comp_loc.inner_text(timeout=1000) if comp_loc else "Startup").strip()
                    except (SecurityGateTriggered, CircuitBreakerTripped):
                        raise
                    except Exception as exc:
                        logger.warning("Failed loading Wellfound job %s: %s", href, exc)
                        continue

                    if self._first_visible(page, ["main button:text-is('Applied')", "main button:has-text('Already applied')"], timeout_ms=800) is not None:
                        self.db.record_job(job_id, title, company, href, "already_applied", "", 0, "Already applied on Wellfound", jd_text, "")
                        continue

                    try:
                        ev = self.brain.evaluate_and_pitch(title, company, "Remote/Hybrid", jd_text, self.profile)
                    except Exception as exc:
                        self.db.log_error("wellfound_gemini", "eval_error", str(exc), href)
                        continue
                    evaluated += 1

                    if mode == "dry-run":
                        self.db.record_job(job_id, title, company, href, "dry_run", "", ev.match_score, ev.reason, jd_text, ev.pitch_note)
                        results.append({"title": title, "company": company, "score": ev.match_score, "should_apply": ev.should_apply})
                        continue

                    if not ev.should_apply:
                        self.db.record_job(job_id, title, company, href, "skipped_score", "", ev.match_score, ev.reason, jd_text, "")
                        continue

                    apply_btn = self._first_visible(page, ["button:has-text('Apply')", "a:has-text('Apply')"], timeout_ms=2500)
                    if apply_btn is None:
                        self.db.record_job(job_id, title, company, href, "skipped_external", "", ev.match_score, ev.reason, jd_text, ev.pitch_note)
                        continue

                    tailored_pdf = self._get_tailored_resume_path(title, company, jd_text)
                    apply_btn.click()
                    human_delay(1.5, 3.0)

                    if tailored_pdf and tailored_pdf.exists():
                        f_inp = page.locator("input[type='file']").first
                        if f_inp.count() > 0:
                            try:
                                f_inp.set_input_files(str(tailored_pdf))
                            except Exception:
                                pass

                    note_box = self._first_visible(page, ["textarea"], timeout_ms=2500)
                    if note_box is not None:
                        note_box.fill(ev.pitch_note)

                    sub_btn = self._first_visible(page, ["button:has-text('Send application')", "button:has-text('Submit')", "button[type='submit']"], timeout_ms=2500)
                    if sub_btn is not None:
                        sub_btn.click()
                        human_delay(2.0, 4.0)
                        self.db.record_job(job_id, title, company, href, "applied", "", ev.match_score, ev.reason, jd_text, ev.pitch_note)
                        applied += 1
                        results.append({"title": title, "company": company, "score": ev.match_score, "status": "applied"})
                    else:
                        self.db.record_job(job_id, title, company, href, "failed", "", ev.match_score, "Submit button not found", jd_text, ev.pitch_note)
                        results.append({"title": title, "company": company, "score": ev.match_score, "status": "failed"})

                return {"status": "completed", "evaluated": evaluated, "applied": applied, "results": results}
            except (SecurityGateTriggered, CircuitBreakerTripped) as exc:
                return {"status": "paused", "reason": str(exc)}
            finally:
                try:
                    ctx.close()
                except Exception:
                    pass


def main() -> None:
    load_dotenv()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    parser = argparse.ArgumentParser(description="Wellfound Autonomous Worker")
    g = parser.add_mutually_exclusive_group(required=True)
    g.add_argument("--login-only", action="store_true")
    g.add_argument("--dry-run", action="store_true")
    g.add_argument("--live", action="store_true")
    g.add_argument("--resume", action="store_true")
    parser.add_argument("--max-jobs", type=int, default=None)
    args = parser.parse_args()

    profile = load_profile(os.getenv("PROFILE_PATH", "profile.json"))
    db = WellfoundDatabase(os.getenv("DB_PATH", "data/wellfound.db"))
    notifier = Notifier()
    headless = os.getenv("WELLFOUND_HEADLESS", "true").lower() != "false"

    if args.resume:
        db.resume_worker()
        print("Wellfound worker pause cleared.")
        return
    if args.login_only:
        WellfoundWorker(profile, db, None, notifier, headless=False).login_only()
        return
    w = WellfoundWorker(profile, db, GeminiBrain(), notifier, headless=headless)
    print(json.dumps(w.run("dry-run" if args.dry_run else "live", max_jobs=args.max_jobs), indent=2))


if __name__ == "__main__":
    main()
