"""Command-line helpers.

  python -m app.cli auth                 # log in to Google (opens browser once)
  python -m app.cli list                 # show GSC sites + GA4 property IDs you can access
  python -m app.cli prefetch --all       # refresh every client (schedule this each morning)
  python -m app.cli prefetch "Client"    # refresh one client
  python -m app.cli facts "Client" "why did traffic drop?"   # see what the AI would get
  python -m app.cli ask "Client" "why did traffic drop?"     # full answer + latency, no UI
"""
import argparse
import asyncio
import sys
import time

from .config import get_client, load_clients
from .google_data import get_creds, list_sources, load_snapshot, prefetch
from .insights import Facts


def _facts(name: str) -> Facts:
    client = get_client(name) or sys.exit(f"Unknown client: {name}")
    snap = load_snapshot(name) or prefetch(client)
    return Facts(snap, client.get("brand_terms"), client.get("brand_regex"))


def main():
    ap = argparse.ArgumentParser(prog="app.cli")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("auth")
    sub.add_parser("list")
    p = sub.add_parser("prefetch"); p.add_argument("name", nargs="?"); p.add_argument("--all", action="store_true")
    f = sub.add_parser("facts"); f.add_argument("name"); f.add_argument("question")
    a = sub.add_parser("ask"); a.add_argument("name"); a.add_argument("question")
    args = ap.parse_args()

    if args.cmd == "auth":
        get_creds(); print("Google login OK. token.json saved.")
    elif args.cmd == "list":
        src = list_sources()
        print("Search Console sites:"); [print("  ", s) for s in src["gsc_sites"]]
        print("GA4 properties:"); [print(f"   {p['id']}  {p['name']}  ({p['account']})") for p in src["ga4_properties"]]
        for e in src["errors"]:
            print("!", e)
    elif args.cmd == "prefetch":
        targets = [c for c in load_clients() if args.all and not c.get("demo") and not c.get("internal")] if args.all else \
                  [get_client(args.name) or sys.exit(f"Unknown client: {args.name}")]
        for c in targets:
            t = time.perf_counter()
            try:
                snap = prefetch(c)
                print(f"OK  {c['name']}: GSC through {snap['anchor']} ({time.perf_counter() - t:.1f}s)"
                      + (f"  warnings: {snap['errors']}" if snap.get("errors") else ""))
            except Exception as e:  # noqa: BLE001
                print(f"ERR {c['name']}: {e}")
    elif args.cmd == "facts":
        text, names, cmp = _facts(args.name).context_for(args.question)
        print(f"[{cmp}] sections: {names}\n\n{text}")
    elif args.cmd == "ask":
        from . import llm
        facts = _facts(args.name)

        async def run():
            t = time.perf_counter()
            text, names, cmp, table = facts.context_and_table(args.question, llm.chat_json)
            if table:
                print(f"{'Metric':<22}{table['prev']:>16}{table['cur']:>16}{'Change':>10}{'YoY':>10}")
                for r in table["rows"]:
                    print(f"{r['metric']:<22}{r['prev']:>16}{r['cur']:>16}{r['chg']:>10}{r['yoy']:>10}")
                print()
            first = None
            async for tok in llm.stream_answer(args.question, text):
                if first is None:
                    first = time.perf_counter() - t
                print(tok, end="", flush=True)
            print(f"\n\n[{cmp} | {names}] first words {first * 1000:.0f} ms, total {(time.perf_counter() - t) * 1000:.0f} ms")

        asyncio.run(run())


if __name__ == "__main__":
    main()
