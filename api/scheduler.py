"""Wall-clock trading loop: refresh bars, then tick every enabled plan.

This is the piece that moves the system from file-replay to a live loop. An
AsyncIOScheduler started in the FastAPI lifespan runs three jobs, each
refreshing its items' datasets from the configured data provider
(RUSTY_FINANCE_DATA_PROVIDER, default yfinance) and then ticking them:

* **Equities** on a weekday cron, default 16:30 America/New_York: after the US
  close, so the day's final bar is settled.
* **Options legs** on a weekday cron, default 09:35 America/New_York: option
  orders are accepted only in regular hours, so this runs just after the open,
  on the previous day's completed bar.
* **Crypto** every day, default 00:05 UTC: crypto trades around the clock and
  its daily bar closes at midnight UTC, so the job runs just after.
  RUSTY_FINANCE_CRYPTO_SCHEDULER=0 turns it off.

A plan may hold all three; each job ticks only its own items. A manual run
(/trade/schedule/run) ticks everything.

Safety notes:

* The broker comes from `get_broker()` and is non-live by default. Nothing
  here can place a real order unless a live adapter is deliberately configured.
* Holidays need no special handling: the cron fires, the refresh returns no new
  bars, the strategy sees the same last bar it saw yesterday, and `decide()` is
  idempotent — so a holiday tick is a no-op rather than a duplicate order.
* A failure on one plan (or one symbol's fetch) is contained and recorded; it
  does not abort the remaining plans.
"""

import asyncio
import logging
import os
from datetime import datetime, timezone

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

import api.db as db
from api.broker import get_broker
from api.datasets import _data_dir

logger = logging.getLogger(__name__)

RUN_KIND = "scheduled_tick"
JOB_ID = "daily_trade_tick"
CRYPTO_JOB_ID = "daily_crypto_tick"
OPTIONS_JOB_ID = "daily_options_tick"

_scheduler: AsyncIOScheduler | None = None


# ─── Configuration ────────────────────────────────────────────────────────────

def _env_flag(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def scheduler_enabled() -> bool:
    """Whether to start the in-process scheduler. Set RUSTY_FINANCE_SCHEDULER=0 to disable."""
    return _env_flag("RUSTY_FINANCE_SCHEDULER", True)


def cron_config() -> dict:
    """Cron fields for the daily tick, overridable by environment."""
    return {
        "day_of_week": os.getenv("RUSTY_FINANCE_SCHEDULER_DAYS", "mon-fri"),
        "hour": int(os.getenv("RUSTY_FINANCE_SCHEDULER_HOUR", "16")),
        "minute": int(os.getenv("RUSTY_FINANCE_SCHEDULER_MINUTE", "30")),
        "timezone": os.getenv("RUSTY_FINANCE_SCHEDULER_TZ", "America/New_York"),
    }


def crypto_scheduler_enabled() -> bool:
    """The crypto job. Set RUSTY_FINANCE_CRYPTO_SCHEDULER=0 to run equities only."""
    return _env_flag("RUSTY_FINANCE_CRYPTO_SCHEDULER", True)


def crypto_cron_config() -> dict:
    """Cron fields for the daily crypto tick, overridable by environment."""
    return {
        "day_of_week": os.getenv("RUSTY_FINANCE_CRYPTO_SCHEDULER_DAYS", "*"),
        "hour": int(os.getenv("RUSTY_FINANCE_CRYPTO_SCHEDULER_HOUR", "0")),
        "minute": int(os.getenv("RUSTY_FINANCE_CRYPTO_SCHEDULER_MINUTE", "5")),
        "timezone": os.getenv("RUSTY_FINANCE_CRYPTO_SCHEDULER_TZ", "UTC"),
    }


def options_cron_config() -> dict:
    """Cron fields for the options job. Options orders are only accepted in
    regular market hours, so it runs shortly after the open on yesterday's
    completed bar, which is the same signal the 16:30 job would have computed."""
    return {
        "day_of_week": os.getenv("RUSTY_FINANCE_OPTIONS_SCHEDULER_DAYS", "mon-fri"),
        "hour": int(os.getenv("RUSTY_FINANCE_OPTIONS_SCHEDULER_HOUR", "9")),
        "minute": int(os.getenv("RUSTY_FINANCE_OPTIONS_SCHEDULER_MINUTE", "35")),
        "timezone": os.getenv("RUSTY_FINANCE_OPTIONS_SCHEDULER_TZ", "America/New_York"),
    }


def _item_class(item: dict) -> str:
    """Which job ticks an item: "option" for an options leg, else its asset class."""
    if item.get("options"):
        return "option"
    from api.assets import asset_for

    return asset_for(item["dataset"]).asset_class


def _refresh_enabled() -> bool:
    """Whether the scheduled job should pull fresh bars before ticking."""
    return _env_flag("RUSTY_FINANCE_SCHEDULER_REFRESH", True)


# ─── Data refresh ─────────────────────────────────────────────────────────────

def plan_symbols(plans: list[dict]) -> list[str]:
    """Distinct dataset symbols referenced by a set of plans, in stable order."""
    seen: list[str] = []
    for plan in plans:
        for item in plan.get("items", []):
            symbol = str(item.get("dataset", "")).removesuffix(".csv").upper()
            if symbol and symbol not in seen:
                seen.append(symbol)
    return seen


async def refresh_symbols(symbols: list[str]) -> list[dict]:
    """Incrementally refresh each symbol's CSV. Network I/O runs off the event loop.

    The provider comes from RUSTY_FINANCE_DATA_PROVIDER. Per-symbol failures
    are contained by `fetch_incremental`; a provider that can't even be built
    (missing package, missing credentials) fails every symbol, legibly.
    """
    if not symbols:
        return []
    from api import marketdata

    out_dir = _data_dir()

    def _run() -> list[dict]:
        provider = marketdata.provider_from_env()
        return [marketdata.fetch_incremental(s, out_dir, provider) for s in symbols]

    try:
        return await asyncio.to_thread(_run)
    except Exception as e:  # a broken fetcher must not stop the tick
        logger.exception("data refresh failed")
        return [{"ticker": s, "status": "error", "error": str(e)} for s in symbols]


# ─── The loop ─────────────────────────────────────────────────────────────────

def _only_class(plans: list[dict], asset_class: str | None) -> list[dict]:
    """Each plan cut down to its items of `asset_class`; plans left empty dropped."""
    if asset_class is None:
        return plans
    out = []
    for plan in plans:
        items = [i for i in plan.get("items", []) if _item_class(i) == asset_class]
        if items:
            out.append({**plan, "items": items})
    return out


async def run_all_plans(refresh: bool | None = None, asset_class: str | None = None) -> dict:
    """Run one full cycle: refresh bars for every enabled plan, then tick each plan.

    `asset_class` restricts the cycle to that class's items ("equity" or
    "crypto"); None runs everything. Returns a summary dict which is also
    persisted to the `runs` table under kind="scheduled_tick" so
    /trade/schedule can report the last run.
    """
    from api import trading

    started = datetime.now(timezone.utc).isoformat()
    do_refresh = _refresh_enabled() if refresh is None else refresh

    plans = _only_class(await db.list_plans(enabled_only=True), asset_class)
    symbols = plan_symbols(plans)

    refreshed: list[dict] = []
    if do_refresh and symbols:
        refreshed = await refresh_symbols(symbols)

    broker = get_broker()
    plan_results: list[dict] = []

    for plan in plans:
        plan_id = plan["plan_id"]
        try:
            resolved = await asyncio.to_thread(trading.resolve_items, plan["items"])
            tick = await trading.run_tick(plan_id, resolved, broker)
            plan_results.append({"plan_id": plan_id, "status": "ok", **tick})
        except Exception as e:
            logger.exception("plan %s failed", plan_id)
            plan_results.append({"plan_id": plan_id, "status": "error", "error": str(e)})

    summary = {
        "asset_class": asset_class,
        "started_at": started,
        "finished_at": datetime.now(timezone.utc).isoformat(),
        "refreshed": refreshed,
        "plans_run": len(plan_results),
        "plans_failed": sum(1 for p in plan_results if p["status"] == "error"),
        "intents_emitted": sum(
            1
            for p in plan_results
            for r in p.get("results", [])
            if r.get("intent") is not None
        )
        # An options item reports its (close, open) orders instead of one intent.
        + sum(len(r.get("orders", [])) for p in plan_results for r in p.get("results", [])),
        "results": plan_results,
    }

    await db.save_run(
        RUN_KIND,
        {"refresh": do_refresh, "asset_class": asset_class, "symbols": symbols,
         "plan_ids": [p["plan_id"] for p in plans]},
        summary,
    )
    logger.info(
        "scheduled tick: %d plan(s), %d intent(s), %d failure(s)",
        summary["plans_run"], summary["intents_emitted"], summary["plans_failed"],
    )
    return summary


async def _job(asset_class: str = "equity") -> None:
    """APScheduler entrypoint — never let an exception kill the job."""
    try:
        await run_all_plans(asset_class=asset_class)
    except Exception:
        logger.exception("scheduled %s tick failed", asset_class)


# ─── Lifecycle ────────────────────────────────────────────────────────────────

def start_scheduler() -> AsyncIOScheduler | None:
    """Start the in-process scheduler. Returns None when disabled by env."""
    global _scheduler
    if not scheduler_enabled():
        logger.info("scheduler disabled (RUSTY_FINANCE_SCHEDULER=0)")
        return None
    if _scheduler is not None:
        return _scheduler

    cfg = cron_config()
    sched = AsyncIOScheduler(timezone=cfg["timezone"])
    jobs = [(JOB_ID, "equity", cfg), (OPTIONS_JOB_ID, "option", options_cron_config())]
    if crypto_scheduler_enabled():
        jobs.append((CRYPTO_JOB_ID, "crypto", crypto_cron_config()))
    for job_id, asset_class, c in jobs:
        sched.add_job(
            _job,
            CronTrigger(
                day_of_week=c["day_of_week"],
                hour=c["hour"],
                minute=c["minute"],
                timezone=c["timezone"],
            ),
            kwargs={"asset_class": asset_class},
            id=job_id,
            replace_existing=True,
            max_instances=1,
            coalesce=True,  # a missed window fires once, not once per miss
        )
    sched.start()
    _scheduler = sched
    logger.info(
        "scheduler started: %s %02d:%02d %s",
        cfg["day_of_week"], cfg["hour"], cfg["minute"], cfg["timezone"],
    )
    return sched


def shutdown_scheduler() -> None:
    global _scheduler
    if _scheduler is not None:
        _scheduler.shutdown(wait=False)
        _scheduler = None


async def schedule_status() -> dict:
    """Current scheduler state for GET /trade/schedule."""
    def next_run(job_id: str) -> str | None:
        job = _scheduler.get_job(job_id) if _scheduler is not None else None
        if job is None or job.next_run_time is None:
            return None
        return job.next_run_time.isoformat()

    return {
        "enabled": scheduler_enabled(),
        "running": _scheduler is not None,
        "refresh_data": _refresh_enabled(),
        # The top-level cron and next_run are the equities job, as before.
        "cron": cron_config(),
        "next_run": next_run(JOB_ID),
        "crypto": {
            "enabled": crypto_scheduler_enabled(),
            "cron": crypto_cron_config(),
            "next_run": next_run(CRYPTO_JOB_ID),
        },
        "options": {"cron": options_cron_config(), "next_run": next_run(OPTIONS_JOB_ID)},
        "last_run": await db.last_run_of_kind(RUN_KIND),
    }
