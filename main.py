"""APScheduler entrypoint for Wellfound Assistant (Asia/Kolkata) with wake-safe catch-up."""

from __future__ import annotations

import argparse
import logging
import os
import threading
import time
from datetime import datetime
from threading import TIMEOUT_MAX
from zoneinfo import ZoneInfo

from apscheduler.schedulers.base import STATE_STOPPED
from apscheduler.schedulers.blocking import BlockingScheduler
from apscheduler.triggers.cron import CronTrigger
from dotenv import load_dotenv

from src.database import WellfoundDatabase, current_ist_date
from src.gemini_brain import GeminiBrain
from src.notifier import Notifier
from src.wellfound_worker import WellfoundWorker, load_profile

logger = logging.getLogger("wellfound_scheduler")
_lock = threading.Lock()
RUN_SLOTS = ("10:30", "13:30", "16:00")
BRIEFING_TIME = "18:20"


class WakeSafeBlockingScheduler(BlockingScheduler):
    """Cap sleep wait to 30s and wait briefly after OS resume so catch-up runs see network ready."""

    def _main_loop(self) -> None:
        wait_seconds = TIMEOUT_MAX
        last_wall = time.time()
        while self.state != STATE_STOPPED:
            self._event.wait(min(wait_seconds, 30.0) if wait_seconds is not None else 30.0)
            self._event.clear()
            now_wall = time.time()
            if now_wall - last_wall > 90.0:
                time.sleep(12.0)
            last_wall = time.time()
            wait_seconds = self._process_jobs()


def _latest_passed_slot(now_dt: datetime) -> str | None:
    now_hhmm = now_dt.strftime("%H:%M")
    passed = [s for s in RUN_SLOTS if s <= now_hhmm]
    return passed[-1] if passed else None


def run_live_pass(skip_if_recent_or_slot_done: bool = True) -> None:
    with _lock:
        profile = load_profile(os.getenv("PROFILE_PATH", "profile.json"))
        db = WellfoundDatabase(os.getenv("DB_PATH", "data/wellfound.db"))
        now_dt = datetime.now(ZoneInfo("Asia/Kolkata"))
        today_str = now_dt.strftime("%Y-%m-%d")
        latest_slot = _latest_passed_slot(now_dt)

        if skip_if_recent_or_slot_done:
            try:
                last_epoch = float(db.get_state("last_live_run_epoch", "0"))
            except ValueError:
                last_epoch = 0.0
            if time.time() - last_epoch < 900:
                logger.info("Skipping duplicate Wellfound pass (<15m cooldown).")
                return
            if latest_slot and db.get_state("last_live_slot_done") == f"{today_str}:{latest_slot}":
                logger.info("Wellfound slot %s already done today.", latest_slot)
                return

        res = WellfoundWorker(
            profile,
            db,
            GeminiBrain(),
            Notifier(),
            headless=os.getenv("WELLFOUND_HEADLESS", "true").lower() != "false",
        ).run("live")
        db.set_state("last_live_run_epoch", str(time.time()))
        if latest_slot:
            db.set_state("last_live_slot_done", f"{today_str}:{latest_slot}")
        logger.info("Wellfound pass finished: %s", res)


def run_briefing(skip_if_done_today: bool = True) -> None:
    with _lock:
        db = WellfoundDatabase(os.getenv("DB_PATH", "data/wellfound.db"))
        today = current_ist_date()
        if skip_if_done_today and db.get_state("last_briefing_date") == today:
            return
        s = db.get_today_summary()
        lines = [
            f"# Wellfound Daily Briefing ({today})",
            "",
            f"- Applied: {s['counts'].get('applied', 0)}",
            f"- Skipped Score: {s['counts'].get('skipped_score', 0)}",
            f"- Skipped External: {s['counts'].get('skipped_external', 0)}",
        ]
        for j in s["applied_jobs"]:
            lines.append(f"- **{j['title']}** at *{j['company']}* ({j['match_score']}/100) — {j['url']}")
        ok, _ = Notifier().send_evening_briefing("\n".join(lines), today)
        if ok:
            db.set_state("last_briefing_date", today)


def catch_up_missed_jobs() -> None:
    now_dt = datetime.now(ZoneInfo("Asia/Kolkata"))
    if now_dt.weekday() == 6:  # mon-sat
        return
    today_str = now_dt.strftime("%Y-%m-%d")
    now_hhmm = now_dt.strftime("%H:%M")
    db = WellfoundDatabase(os.getenv("DB_PATH", "data/wellfound.db"))
    latest_slot = _latest_passed_slot(now_dt)
    if latest_slot and now_hhmm < BRIEFING_TIME and db.get_state("last_live_slot_done") != f"{today_str}:{latest_slot}":
        logger.info("Catching up missed Wellfound pass (slot %s).", latest_slot)
        run_live_pass(skip_if_recent_or_slot_done=True)
    if now_hhmm >= BRIEFING_TIME and db.get_state("last_briefing_date") != today_str:
        run_briefing(skip_if_done_today=True)


def main() -> None:
    load_dotenv()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    parser = argparse.ArgumentParser(description="Wellfound Autonomous Scheduler")
    parser.add_argument("--run-now", action="store_true")
    parser.add_argument("--briefing-now", action="store_true")
    args = parser.parse_args()

    if args.run_now:
        run_live_pass(skip_if_recent_or_slot_done=False)
        return
    if args.briefing_now:
        run_briefing(skip_if_done_today=False)
        return

    try:
        catch_up_missed_jobs()
    except Exception as exc:
        logger.exception("Wellfound startup catch-up error: %s", exc)

    scheduler = WakeSafeBlockingScheduler(timezone="Asia/Kolkata")
    for hhmm in RUN_SLOTS:
        hh, mm = hhmm.split(":")
        scheduler.add_job(
            run_live_pass,
            kwargs={"skip_if_recent_or_slot_done": True},
            trigger=CronTrigger(day_of_week="mon-sat", hour=int(hh), minute=int(mm), timezone="Asia/Kolkata"),
            max_instances=1,
            coalesce=True,
            misfire_grace_time=43200,
        )
    bh, bm = BRIEFING_TIME.split(":")
    scheduler.add_job(
        run_briefing,
        kwargs={"skip_if_done_today": True},
        trigger=CronTrigger(day_of_week="mon-sat", hour=int(bh), minute=int(bm), timezone="Asia/Kolkata"),
        max_instances=1,
        coalesce=True,
        misfire_grace_time=43200,
    )
    logger.info("Wellfound Scheduler started at %s", datetime.now(ZoneInfo("Asia/Kolkata")).isoformat())
    scheduler.start()


if __name__ == "__main__":
    main()
