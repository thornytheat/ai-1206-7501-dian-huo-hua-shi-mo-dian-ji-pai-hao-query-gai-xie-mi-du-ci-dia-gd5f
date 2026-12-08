"""Command-line interface for graphite_elec_query emitting structured JSON."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from graphite_elec_query.pipeline import GraphiteQueryPipeline
from graphite_elec_query.wal_vault_db import StaleEditionError


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="graphite_elec_query",
        description="EDM isostatic graphite electrode query rewriter and compatibility gate CLI",
    )
    parser.add_argument("--db", default=":memory:", help="Path to SQLite WAL database (default: :memory:)")
    parser.add_argument("--config-dir", default=None, help="Directory containing edm_policy.json and graphite_seed.json")

    sub = parser.add_subparsers(dest="command", required=True)

    p_demo = sub.add_parser("demo", help="Run normal and coarse-grain trap EDM demo")
    p_demo.add_argument("--sample", default=None, help="Optional path to queries JSON")

    sub.add_parser("degraded", help="Run dirty input, OOD, stale lock, empty eval, and fallback scenarios")

    p_rw = sub.add_parser("rewrite", help="Rewrite a single EDM graphite electrode query")
    p_rw.add_argument("--query", required=True, help="Raw EDM workshop query string")
    p_rw.add_argument("--mode", default="MIRROR_EDM", help="MIRROR_EDM | FINE_FINISHING | SEMI_FINISH | ROUGHING")
    p_rw.add_argument("--spec", default="", help="Optional physical specification string")
    p_rw.add_argument("--routing-key", default="cli-operator", help="Deterministic canary routing key")
    p_rw.add_argument("--timestamp", default="2026-12-10T08:30:00Z", help="UTC ISO-8601 timestamp")

    p_ed = sub.add_parser("edition", help="Inspect or mutate dictionary editions in SQLite WAL vault")
    p_ed.add_argument("action", choices=["list", "active", "publish", "canary", "rollback"])
    p_ed.add_argument("--edition-id", default=None, help="Target or new edition ID")
    p_ed.add_argument("--expected-version", type=int, default=None, help="Optimistic version lock")
    p_ed.add_argument("--percent", type=int, default=10, help="Canary traffic percentage [0..100]")
    p_ed.add_argument("--payload-file", default=None, help="JSON file with grades and alias_edges for publish")

    p_ev = sub.add_parser("eval", help="Run offline MRR/NDCG@k/Recall@k evaluation probe")
    p_ev.add_argument("--input", required=True, help="Path to evaluation JSON file")
    p_ev.add_argument("--k", type=int, default=5, help="Ranking cutoff k")
    p_ev.add_argument("--slice-key", default="records", help="JSON key holding evaluation records")

    return parser


def _handle_edition(pipeline: GraphiteQueryPipeline, args: argparse.Namespace) -> dict[str, object]:
    if args.action == "active":
        state = pipeline.vault.get_active_state()
        return {"active_edition": state.to_dict() if state else None}
    if args.action == "list":
        return {"editions": [e.to_dict() for e in pipeline.vault.list_editions()]}
    if args.action == "publish":
        if not args.edition_id or args.expected_version is None or not args.payload_file:
            raise ValueError("publish requires --edition-id, --expected-version, and --payload-file")
        payload = json.loads(Path(args.payload_file).read_text(encoding="utf-8"))
        ed, bcast = pipeline.vault.publish_edition(
            edition_id=args.edition_id,
            expected_version=args.expected_version,
            grades=list(payload.get("grades") or []),
            alias_edges=list(payload.get("alias_edges") or []),
            effective_start_utc=str(payload.get("effective_start_utc") or "2026-12-15T00:00:00Z"),
            effective_end_utc=str(payload.get("effective_end_utc") or "2027-07-01T00:00:00Z"),
        )
        return {"edition": ed.to_dict(), "broadcast": bcast.to_dict() if bcast else None}
    if args.action == "canary":
        if not args.edition_id or args.expected_version is None:
            raise ValueError("canary requires --edition-id and --expected-version")
        state, bcast = pipeline.vault.set_canary(
            canary_edition_id=args.edition_id,
            canary_percent=args.percent,
            expected_version=args.expected_version,
        )
        return {"active_edition": state.to_dict(), "broadcast": bcast.to_dict()}
    if args.action == "rollback":
        if not args.edition_id or args.expected_version is None:
            raise ValueError("rollback requires --edition-id and --expected-version")
        state, bcast = pipeline.vault.rollback_edition(
            target_edition_id=args.edition_id,
            expected_version=args.expected_version,
        )
        return {"active_edition": state.to_dict(), "broadcast": bcast.to_dict()}
    raise ValueError(f"Unsupported edition action: {args.action}")


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    pipeline = GraphiteQueryPipeline(db_path=args.db, config_dir=args.config_dir)
    try:
        if args.command == "demo":
            out = pipeline.run_demo(args.sample)
        elif args.command == "degraded":
            out = pipeline.run_degraded()
        elif args.command == "rewrite":
            out = pipeline.rewrite_query(
                args.query,
                process_mode=args.mode,
                spec_text=args.spec,
                routing_key=args.routing_key,
                timestamp_utc=args.timestamp,
            )
        elif args.command == "edition":
            out = _handle_edition(pipeline, args)
        elif args.command == "eval":
            raw = json.loads(Path(args.input).read_text(encoding="utf-8"))
            rows = list(raw.get(args.slice_key) or [])
            out = pipeline.eval_probe.evaluate_dicts(rows, k=args.k).to_dict()
        else:
            raise ValueError(f"Unknown command: {args.command}")
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0
    except StaleEditionError as exc:
        print(json.dumps({"error": str(exc), "code": exc.code}, ensure_ascii=False, indent=2))
        return 2
    except Exception as exc:
        print(json.dumps({"error": str(exc), "code": getattr(exc, "code", "CLI_ERROR")}, ensure_ascii=False, indent=2))
        return 1
    finally:
        pipeline.close()


if __name__ == "__main__":
    sys.exit(main())
