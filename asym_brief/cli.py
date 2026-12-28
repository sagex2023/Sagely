"""Command line entry: python -m asym_brief.cli --provider yahoo --out out --publish"""
from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

from .providers import get_provider
from .render import render_issue
from .screener import run_screen
from .track import log_picks, mark_log


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Generate the daily options brief")
    ap.add_argument("--provider", default="fixture", help="fixture | yahoo | tradier | snapshot:<path.json>")
    ap.add_argument("--config", default="config.json")
    ap.add_argument("--out", default="out")
    ap.add_argument("--log", default="data/picks_log.csv")
    ap.add_argument("--publish", action="store_true", help="push to Buttondown (draft unless config says otherwise)")
    ap.add_argument("--dry-run", action="store_true", help="screen and print counts, write nothing")
    ap.add_argument("--push-only", action="store_true", help="push the newest rendered issue in --out to Buttondown, skip screening")
    ap.add_argument("--send", action="store_true",
                    help="with --push-only: send to subscribers if every safety gate passed, else save a draft and exit 2")
    ap.add_argument("--log-sent", action="store_true",
                    help="append the picks of the issue in --out to the public log (run only after a real send)")
    ap.add_argument("--market-open-today", action="store_true",
                    help="exit 0 if the US market is open today (Tradier calendar), 3 if closed, 1 if it could not be checked")
    ap.add_argument("--week-needs-send", action="store_true",
                    help="exit 0 if no issue has been logged as sent this week (New York time), 4 if one has")
    ap.add_argument("--tickers", help="comma-separated override of the configured universe")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    cfg = json.loads(Path(args.config).read_text())
    if args.tickers:
        cfg["universe"]["tickers"] = [t.strip().upper() for t in args.tickers.split(",")]
    if args.week_needs_send:
        from datetime import datetime
        from zoneinfo import ZoneInfo

        from .track import sent_this_week

        sent = sent_this_week(Path(args.log), datetime.now(ZoneInfo("America/New_York")).date())
        print("issue already sent this week:", sent)
        return 4 if sent else 0
    if args.market_open_today:
        from .providers import market_open_today

        try:
            is_open = market_open_today()
        except Exception as exc:
            print("could not check the market calendar:", exc)
            return 1
        print("market open today:", is_open)
        return 0 if is_open else 3
    if args.log_sent:
        from .track import append_rows

        f = Path(args.out) / "picks-to-log.json"
        if not f.exists():
            print("no picks-to-log.json in", args.out)
            return 1
        print(f"logged {append_rows(Path(args.log), json.loads(f.read_text()))} sent picks to {args.log}")
        return 0
    if args.push_only:
        from .publish import push_draft

        latest = sorted(Path(args.out).glob("issue-*.html"))
        if not latest:
            print("no rendered issue found in", args.out)
            return 1
        stamp = latest[-1].stem.replace("issue-", "")
        status = cfg["publish"]["buttondown_status"]
        gate = None
        if args.send:
            from .gates import read_report

            gate = read_report(Path(args.out))
            status = "about_to_send" if gate["ok"] else "draft"
        subject = f"{cfg['brand']['name']} - {stamp}"
        try:
            resp = push_draft(subject, latest[-1], status)
        except RuntimeError as exc:
            print("ERROR:", exc)
            if status == "draft":
                return 1
            resp = push_draft(subject, latest[-1], "draft")  # never lose the issue: keep it as a draft
            print("Send failed; saved as a draft instead:", resp.get("id", resp))
            return 2
        print(("sent:" if status == "about_to_send" else "draft saved:"), resp.get("id", resp))
        if gate is not None and not gate["ok"]:
            print("NOT SENT, needs your review. Failed gates:", "; ".join(gate["reasons"]))
            return 2
        return 0
    provider = get_provider(args.provider)
    from .rates import load_curve

    curve = load_curve(cfg, live=not provider.synthetic and not args.provider.startswith("snapshot"))
    result = run_screen(provider, cfg, curve)

    print(f"{result['asof']}: {result['n_candidates']} candidates, "
          f"{len(result['collars'])} Risk Limiter, {len(result['puts'])} Entry Optimizer, {len(result['covered_calls'])} Rent Check, "
          f"{len(result['skipped'])} skipped, up to {result['n_expiries']} expiries in range")
    if args.dry_run:
        return 0

    log_path = Path(args.log)
    scorecard = mark_log(log_path, provider)
    paths = render_issue(result, cfg, provider, scorecard, Path(args.out))
    print("wrote", ", ".join(str(p) for p in paths.values()))

    if provider.synthetic:
        print("Synthetic data: pick log NOT updated, publish disabled.")
        return 0
    from .track import pick_rows

    # picks are logged only after the issue is really sent (see --log-sent), never at build time
    rows = pick_rows(result["collars"] + result["puts"] + result["covered_calls"] + result["call_spreads"], result["asof"])
    (Path(args.out) / "picks-to-log.json").write_text(json.dumps(rows))
    print(f"{len(rows)} picks queued; they are logged only if the issue is sent")
    from .track import render_track_record

    print("wrote", render_track_record(mark_log(log_path, provider), cfg, result["asof"], Path(args.out) / "track-record.html"))
    from .gates import check_issue, write_report

    reasons = check_issue(result, cfg, curve.source, paths["txt"].read_text())
    write_report(Path(args.out), reasons)
    print("safety gates:", "all passed" if not reasons else "FAILED: " + "; ".join(reasons))
    if args.publish:
        from .publish import push_draft

        subject = f"{cfg['brand']['name']} - {result['asof']:%b %d}"
        resp = push_draft(subject, paths["html"], cfg["publish"]["buttondown_status"])
        print("published:", resp.get("id", resp))
    return 0


if __name__ == "__main__":
    sys.exit(main())
