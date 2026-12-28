"""CLI: python -m mira_flats {search,serve,run-alerts}"""

from __future__ import annotations

import argparse
import asyncio
import logging

from .app import Container
from .config import Settings
from .models import SearchQuery
from .notify import format_listing_line


def _query(args: argparse.Namespace) -> SearchQuery:
    return SearchQuery(
        operation=args.operation,
        min_price=args.min_price,
        max_price=args.max_price,
        min_size=args.min_size,
        min_bedrooms=args.min_bedrooms,
        areas=args.area or [],
        furnished=True if args.furnished else None,
        elevator=True if args.elevator else None,
        lease_term=args.lease_term,
        sort=args.sort,
        limit=args.limit,
    )


async def _search(args: argparse.Namespace) -> None:
    container = Container(Settings.from_env())
    try:
        query = _query(args)
        if not args.no_refresh:
            result = await container.service.refresh(query)
            for name, r in result.sources.items():
                if name.startswith("_"):
                    continue
                status = f"error: {r.error}" if r.error else f"{r.fetched} fetched, {r.new} new"
                print(f"[{name}] {status}")
        results = container.service.search(query)
        print(f"\n{len(results)} matching apartments\n")
        for l in results:
            print(f"#{l.id} " + format_listing_line(l))
            if l.also_listed_on:
                print("  also on: " + ", ".join(f"{o.source} ({o.price or '?'} €)" for o in l.also_listed_on))
            print()
    finally:
        await container.aclose()


async def _run_alerts() -> None:
    container = Container(Settings.from_env())
    try:
        print(await container.service.run_all_saved_searches())
    finally:
        await container.aclose()


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    parser = argparse.ArgumentParser(prog="mira-flats")
    sub = parser.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("search", help="Refresh sources and print matching apartments")
    s.add_argument("--operation", choices=["rent", "sale"], default="rent")
    s.add_argument("--min-price", type=float)
    s.add_argument("--max-price", type=float)
    s.add_argument("--min-size", type=float)
    s.add_argument("--min-bedrooms", type=int)
    s.add_argument("--area", action="append", help="District or barri; repeatable")
    s.add_argument("--furnished", action="store_true")
    s.add_argument("--elevator", action="store_true")
    s.add_argument("--lease-term", choices=["short", "long"], help="Rentals of 1-11 months (short) or 12+ (long)")
    s.add_argument("--sort", default="newest", choices=["newest", "price_asc", "price_desc", "eur_per_m2", "deal"])
    s.add_argument("--limit", type=int, default=30)
    s.add_argument("--no-refresh", action="store_true", help="Only query the local database")

    sv = sub.add_parser("serve", help="Run the HTTP API")
    sv.add_argument("--host", default="127.0.0.1")
    sv.add_argument("--port", type=int, default=8000)

    sub.add_parser("run-alerts", help="Run all saved searches once (for cron)")

    args = parser.parse_args()
    if args.cmd == "search":
        asyncio.run(_search(args))
    elif args.cmd == "run-alerts":
        asyncio.run(_run_alerts())
    else:
        import uvicorn

        uvicorn.run("mira_flats.app:app", host=args.host, port=args.port)


if __name__ == "__main__":
    main()
