import argparse
import asyncio
import logging
import sys

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings, get_settings
from app.core.database import create_db_engine, create_session_factory
from app.schemas.reconciliation import ReconciliationReport
from app.services.reconciliation_service import run_reconciliation

logger = logging.getLogger(__name__)


async def run_reconciliation_cycle(
    session_factory: async_sessionmaker[AsyncSession],
) -> ReconciliationReport:
    async with session_factory() as session:
        return await run_reconciliation(
            session,
            organization_id=None,
            record_audit=True,
        )


async def run_worker_loop(
    settings: Settings,
    *,
    once: bool = False,
    interval_seconds: int | None = None,
) -> int:
    interval = interval_seconds or settings.reconciliation_interval_seconds
    engine = create_db_engine(settings)
    session_factory = create_session_factory(engine)
    try:
        if once:
            report = await run_reconciliation_cycle(session_factory)
            return 0 if report.is_balanced else 1

        logger.info("Starting reconciliation worker loop (interval=%ds)", interval)
        while True:
            report = await run_reconciliation_cycle(session_factory)
            if report.is_balanced:
                logger.info(
                    "Tick ok: wallets=%d entries=%d debits=%d credits=%d",
                    report.wallets_checked,
                    report.entries_checked,
                    report.global_total_debits,
                    report.global_total_credits,
                )
            else:
                logger.error(
                    "Tick discrepancy: debits=%d credits=%d wallet_discrepancies=%d",
                    report.global_total_debits,
                    report.global_total_credits,
                    len(report.wallet_discrepancies),
                )
            await asyncio.sleep(interval)
    except asyncio.CancelledError:
        logger.info("Reconciliation worker cancelled; shutting down cleanly.")
        return 0
    finally:
        await engine.dispose()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run the periodic double-entry ledger reconciliation worker."
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run a single reconciliation pass and exit (0 if balanced, 1 on discrepancy).",
    )
    parser.add_argument(
        "--interval",
        type=int,
        default=None,
        help="Override the polling interval in seconds.",
    )
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    settings = get_settings()
    return asyncio.run(
        run_worker_loop(settings, once=args.once, interval_seconds=args.interval)
    )


if __name__ == "__main__":
    sys.exit(main())
