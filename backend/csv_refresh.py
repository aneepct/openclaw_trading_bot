from __future__ import annotations

import asyncio
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import config

from csv_signals import refresh_latest_signals
from email_sender import collect_csv_paths, send_csv_report

# Shared by this loop and the /download/csv/deribit endpoint so only one
# Deribit export runs at a time (parallel exports trigger 429 rate limits).
DERIBIT_EXPORT_LOCK = asyncio.Lock()


@dataclass
class CsvRefreshConfig:
    interval_seconds: int
    deribit_depth: int

    polymarket_limit: int


async def _run_cmd(cmd: list[str], *, cwd: Path) -> int:
    # Use a thread so we don't block the event loop.
    def _sync() -> int:
        proc = subprocess.run(
            cmd,
            cwd=str(cwd),
            capture_output=True,
            text=True,
        )
        if proc.stdout:
            print(proc.stdout)
        if proc.stderr:
            print(proc.stderr)
        return proc.returncode

    return await asyncio.to_thread(_sync)


async def export_all_csvs(*, cfg: CsvRefreshConfig) -> None:
    # Works both locally (repo/backend/...) and in Docker (build context = backend/,
    # so files are at /app/... with no extra "backend" prefix).
    backend_root = Path(__file__).resolve().parent
    py = sys.executable
    btc_script = backend_root / "deribit_orderbook_data" / "btc.py"
    eth_script = backend_root / "deribit_orderbook_data" / "eth.py"
    poly_script = backend_root / "polymarket_markets_export" / "export_markets.py"

    # Deribit (today-only)
    async with DERIBIT_EXPORT_LOCK:
        rc = await _run_cmd(
            [
                py,
                str(btc_script),
                "--depth",
                str(cfg.deribit_depth),
                "--max-instruments-per-day",
                "40",
            ],
            cwd=backend_root,
        )
    if rc != 0:
        print(f"[csv_refresh] BTC deribit export failed (rc={rc})")
        return
    # Note: we rely on the scripts to print useful errors. If one fails,
    # signals will not update, so keep this loop resilient.
    async with DERIBIT_EXPORT_LOCK:
        rc = await _run_cmd(
            [
                py,
                str(eth_script),
                "--depth",
                str(cfg.deribit_depth),
                "--max-instruments-per-day",
                "40",
            ],
            cwd=backend_root,
        )
    if rc != 0:
        print(f"[csv_refresh] ETH deribit export failed (rc={rc})")
        return

    # Polymarket markets (script handles pagination internally; no extra args needed)
    rc = await _run_cmd(
        [
            py,
            str(poly_script),
        ],
        cwd=backend_root,
    )
    if rc != 0:
        print(f"[csv_refresh] Polymarket markets export failed (rc={rc})")
        return

    # Compute the current signals for the frontend matrix/summary.
    await refresh_latest_signals()


async def csv_refresh_loop(*, cfg: CsvRefreshConfig) -> None:
    in_progress = False
    while True:
        if not in_progress:
            in_progress = True
            try:
                await export_all_csvs(cfg=cfg)
            finally:
                in_progress = False
        await asyncio.sleep(cfg.interval_seconds)


async def email_scheduler_loop(*, cfg: CsvRefreshConfig) -> None:
    """Independent loop: collect and email the latest CSVs on a fixed interval."""
    backend_root = Path(__file__).resolve().parent
    interval = getattr(config, "EMAIL_INTERVAL_SECONDS", 3600)
    print(f"[email_scheduler] Starting — will send every {interval}s ({interval / 3600:.2g}h)")
    while True:
        await asyncio.sleep(interval)
        csv_paths = collect_csv_paths(backend_root, cfg.deribit_depth)
        await asyncio.to_thread(send_csv_report, csv_paths)


def make_default_cfg() -> CsvRefreshConfig:
    return CsvRefreshConfig(
        interval_seconds=getattr(config, "CSV_REFRESH_INTERVAL_SECONDS", config.SCAN_INTERVAL_SECONDS),
        deribit_depth=config.DERIBIT_DEPTH,
        polymarket_limit=500,
    )

