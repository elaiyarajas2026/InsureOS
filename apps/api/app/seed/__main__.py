"""CLI: python -m app.seed [--seed 42] [--as-of 2026-12-01] [--no-reset] [--database-url URL] [--manifest-out FILE]"""
from __future__ import annotations

import argparse
import asyncio
import json
from datetime import date
from pathlib import Path

from app import db
from app.seed.run import AlreadySeededError, seed_database


def main() -> None:
    ap = argparse.ArgumentParser(description="Seed the InsureOS Core Insurance Mock Engine with synthetic data.")
    ap.add_argument("--seed", type=int, default=None, help="RNG seed (default: settings.seed = 42)")
    ap.add_argument("--as-of", type=date.fromisoformat, default=None, help="Reference 'today' (default: current date)")
    ap.add_argument("--no-reset", action="store_true", help="Fail instead of dropping existing data")
    ap.add_argument("--database-url", default=None)
    ap.add_argument("--manifest-out", type=Path, default=None, help="Write demo scenario manifest JSON here")
    args = ap.parse_args()

    async def _run():
        db.configure(args.database_url)
        try:
            return await seed_database(seed=args.seed, as_of=args.as_of, reset=not args.no_reset)
        finally:
            await db.get_engine().dispose()

    try:
        summary = asyncio.run(_run())
    except AlreadySeededError as exc:
        raise SystemExit(f"error: {exc}") from exc

    print(f"Seeded InsureOS (seed={summary['seed']}, as_of={summary['as_of']}) in {summary['elapsed_sec']}s")
    width = max(map(len, summary["counts"]))
    for table, n in summary["counts"].items():
        print(f"  {table:<{width}}  {n:>6}")
    kb = summary["knowledge_base"]
    print(f"Knowledge base: {kb['documents']} documents, {kb['chunks']} chunks indexed")
    print("Demo scenarios:")
    for key, refs in summary["demo_scenarios"].items():
        ids = ", ".join(f"{k}={v}" for k, v in refs.items() if k != "description")
        print(f"  {key:<28} {ids}")
    if args.manifest_out:
        args.manifest_out.write_text(json.dumps(summary["demo_scenarios"], indent=2))
        print(f"Manifest written to {args.manifest_out}")


if __name__ == "__main__":
    main()
