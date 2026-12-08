"""Standard library ThreadingHTTPServer JSON API and pure dispatch router."""

from __future__ import annotations

import argparse
import json
import os
import sys
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

from graphite_elec_query.canary_release_arbiter import (
    AnnotationSample,
    CanaryArbitrationError,
    QueryProbe,
)
from graphite_elec_query.pipeline import GraphiteQueryPipeline
from graphite_elec_query.wal_vault_db import StaleEditionError


ROUTE_CATALOG: list[dict[str, str]] = [
    {"method": "GET", "path": "/healthz", "summary": "Liveness, active edition, and storage health"},
    {"method": "GET", "path": "/routes", "summary": "List available JSON HTTP endpoints"},
    {"method": "GET", "path": "/api/editions", "summary": "List dictionary editions and active/canary state"},
    {"method": "POST", "path": "/api/editions/publish", "summary": "Publish dictionary edition with optimistic lock"},
    {"method": "POST", "path": "/api/editions/canary", "summary": "Set canary edition routing percentage"},
    {"method": "POST", "path": "/api/editions/rollback", "summary": "Rollback active edition to prior version"},
    {"method": "POST", "path": "/api/canary/release", "summary": "Open idempotent canary release arbitration scope"},
    {"method": "POST", "path": "/api/canary/arbitrate", "summary": "Compare a query batch across stable and canary editions"},
    {"method": "POST", "path": "/api/canary/annotation", "summary": "Submit a late annotation sample that may revoke a decision"},
    {"method": "POST", "path": "/api/canary/rollback", "summary": "Withdraw a canary release so late PASS cannot reopen it"},
    {"method": "GET", "path": "/api/canary/report", "summary": "Inspect canary release scope and per-query decisions"},
    {"method": "POST", "path": "/api/query/rewrite", "summary": "Rewrite EDM query and block incompatible coarse grades"},
    {"method": "POST", "path": "/api/compat/check", "summary": "Check grade physical compatibility for EDM mode"},
    {"method": "GET", "path": "/api/ledger/receipts", "summary": "Inspect hash-chained rewrite receipts and integrity"},
    {"method": "POST", "path": "/api/eval/probe", "summary": "Run offline MRR/NDCG@k/Recall@k evaluation"},
]


class GraphiteQueryApp:
    """Testable HTTP request dispatcher independent of TCP socket binding."""

    def __init__(self, pipeline: GraphiteQueryPipeline) -> None:
        self.pipeline = pipeline

    def dispatch(
        self,
        method: str,
        raw_path: str,
        payload: Any = None,
    ) -> tuple[int, dict[str, object]]:
        parsed = urlparse(raw_path)
        path = parsed.path.rstrip("/") or "/"
        query_params = parse_qs(parsed.query)
        upper_method = method.upper()

        try:
            if upper_method == "GET" and path == "/healthz":
                state = self.pipeline.vault.get_active_state()
                return HTTPStatus.OK, {
                    "status": "ok",
                    "service": "graphite_elec_query",
                    "active_edition": state.to_dict() if state else None,
                    "storage": self.pipeline.db.storage_status(),
                }

            if upper_method == "GET" and path == "/routes":
                return HTTPStatus.OK, {"routes": ROUTE_CATALOG}

            if upper_method == "GET" and path == "/api/editions":
                state = self.pipeline.vault.get_active_state()
                editions = [e.to_dict() for e in self.pipeline.vault.list_editions()]
                return HTTPStatus.OK, {
                    "active_state": state.to_dict() if state else None,
                    "editions": editions,
                }

            if upper_method == "GET" and path == "/api/ledger/receipts":
                limit_raw = query_params.get("limit", ["50"])[0]
                limit = int(limit_raw)
                cfg_hash = query_params.get("config_hash", [None])[0]
                receipts, cache_hit = self.pipeline.ledger.list_receipts(config_hash=cfg_hash, limit=limit)
                verify = self.pipeline.ledger.verify_chain()
                return HTTPStatus.OK, {
                    "cache_hit": cache_hit,
                    "verification": verify.to_dict(),
                    "receipts": [r.to_dict() for r in receipts],
                }

            if upper_method == "GET" and path == "/api/canary/report":
                release_id = query_params.get("release_id", [None])[0]
                if not release_id:
                    return HTTPStatus.BAD_REQUEST, {
                        "error": "release_id query parameter is required",
                        "code": "INVALID_PAYLOAD",
                    }
                return HTTPStatus.OK, self.pipeline.canary_release_report(release_id)

            if upper_method == "POST":
                body = self._require_dict(payload)
                if path == "/api/query/rewrite":
                    raw_query = body.get("raw_query")
                    if not isinstance(raw_query, str) or not raw_query.strip():
                        return HTTPStatus.BAD_REQUEST, {
                            "error": "Field 'raw_query' must be a non-empty string",
                            "code": "INVALID_PAYLOAD",
                        }
                    res = self.pipeline.rewrite_query(
                        raw_query,
                        process_mode=str(body.get("process_mode", "MIRROR_EDM")),
                        spec_text=str(body.get("spec_text", "")),
                        routing_key=str(body.get("routing_key", "http-operator")),
                        query_id=str(body["query_id"]) if body.get("query_id") else None,
                        raw_logits=body.get("raw_logits"),
                        timestamp_utc=str(body.get("timestamp_utc", "2026-12-10T08:30:00Z")),
                        release_id=str(body["release_id"]) if body.get("release_id") else None,
                    )
                    return HTTPStatus.OK, res

                if path == "/api/compat/check":
                    grades = body.get("candidate_grades")
                    if not isinstance(grades, list) or not all(isinstance(g, str) for g in grades):
                        return HTTPStatus.BAD_REQUEST, {
                            "error": "Field 'candidate_grades' must be a list of strings",
                            "code": "INVALID_PAYLOAD",
                        }
                    res = self.pipeline.check_compat(
                        candidate_grades=grades,
                        process_mode=str(body.get("process_mode", "MIRROR_EDM")),
                        timestamp_utc=str(body.get("timestamp_utc", "2026-12-10T08:30:00Z")),
                        routing_key=str(body.get("routing_key", "http-operator")),
                    )
                    return HTTPStatus.OK, res

                if path == "/api/editions/publish":
                    return self._handle_publish(body)

                if path == "/api/editions/canary":
                    return self._handle_canary(body)

                if path == "/api/editions/rollback":
                    return self._handle_rollback(body)

                if path == "/api/canary/release":
                    return self._handle_canary_release(body)

                if path == "/api/canary/arbitrate":
                    return self._handle_canary_arbitrate(body)

                if path == "/api/canary/annotation":
                    return self._handle_canary_annotation(body)

                if path == "/api/canary/rollback":
                    return self._handle_canary_rollback(body)

                if path == "/api/eval/probe":
                    records = body.get("records")
                    k = body.get("k", 5)
                    if not isinstance(records, list):
                        return HTTPStatus.BAD_REQUEST, {
                            "error": "Field 'records' must be a list",
                            "code": "INVALID_PAYLOAD",
                        }
                    report = self.pipeline.eval_probe.evaluate_dicts(records, k=int(k))
                    return HTTPStatus.OK, report.to_dict()

            return HTTPStatus.NOT_FOUND, {
                "error": f"Route not found: {upper_method} {path}",
                "code": "ROUTE_NOT_FOUND",
            }
        except StaleEditionError as exc:
            return HTTPStatus.CONFLICT, {"error": str(exc), "code": exc.code}
        except CanaryArbitrationError as exc:
            return HTTPStatus.BAD_REQUEST, {"error": str(exc), "code": exc.code}
        except (ValueError, TypeError) as exc:
            return HTTPStatus.BAD_REQUEST, {
                "error": str(exc),
                "code": getattr(exc, "code", "INVALID_PAYLOAD"),
            }

    @staticmethod
    def _require_dict(payload: Any) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ValueError("JSON request body must be an object")
        return payload

    def _handle_publish(self, body: dict[str, Any]) -> tuple[int, dict[str, object]]:
        edition_id = body.get("edition_id")
        expected_version = body.get("expected_version")
        grades = body.get("grades")
        alias_edges = body.get("alias_edges", [])
        if not isinstance(edition_id, str) or not isinstance(expected_version, int) or not isinstance(grades, list):
            return HTTPStatus.BAD_REQUEST, {
                "error": "publish requires edition_id (str), expected_version (int), grades (list)",
                "code": "INVALID_PAYLOAD",
            }
        ed, bcast = self.pipeline.vault.publish_edition(
            edition_id=edition_id,
            expected_version=expected_version,
            grades=grades,
            alias_edges=list(alias_edges),
            effective_start_utc=str(body.get("effective_start_utc", "2026-12-15T00:00:00Z")),
            effective_end_utc=str(body.get("effective_end_utc", "2027-07-01T00:00:00Z")),
            activate=bool(body.get("activate", True)),
            allow_window_overlap=bool(body.get("allow_window_overlap", True)),
        )
        return HTTPStatus.OK, {
            "edition": ed.to_dict(),
            "broadcast": bcast.to_dict() if bcast else None,
        }

    def _handle_canary(self, body: dict[str, Any]) -> tuple[int, dict[str, object]]:
        canary_id = body.get("canary_edition_id")
        pct = body.get("canary_percent")
        expected_ver = body.get("expected_version")
        if not isinstance(canary_id, str) or not isinstance(pct, int) or not isinstance(expected_ver, int):
            return HTTPStatus.BAD_REQUEST, {
                "error": "canary requires canary_edition_id (str), canary_percent (int), expected_version (int)",
                "code": "INVALID_PAYLOAD",
            }
        state, bcast = self.pipeline.vault.set_canary(
            canary_edition_id=canary_id,
            canary_percent=pct,
            expected_version=expected_ver,
        )
        return HTTPStatus.OK, {"active_state": state.to_dict(), "broadcast": bcast.to_dict()}

    def _handle_rollback(self, body: dict[str, Any]) -> tuple[int, dict[str, object]]:
        target_id = body.get("target_edition_id")
        expected_ver = body.get("expected_version")
        if not isinstance(target_id, str) or not isinstance(expected_ver, int):
            return HTTPStatus.BAD_REQUEST, {
                "error": "rollback requires target_edition_id (str), expected_version (int)",
                "code": "INVALID_PAYLOAD",
            }
        state, bcast = self.pipeline.vault.rollback_edition(
            target_edition_id=target_id,
            expected_version=expected_ver,
        )
        return HTTPStatus.OK, {"active_state": state.to_dict(), "broadcast": bcast.to_dict()}

    def _handle_canary_release(self, body: dict[str, Any]) -> tuple[int, dict[str, object]]:
        release_id = body.get("release_id")
        stable_id = body.get("stable_edition_id")
        canary_id = body.get("canary_edition_id")
        if not all(isinstance(v, str) and v for v in (release_id, stable_id, canary_id)):
            return HTTPStatus.BAD_REQUEST, {
                "error": "canary release requires release_id, stable_edition_id, canary_edition_id (str)",
                "code": "INVALID_PAYLOAD",
            }
        result = self.pipeline.open_canary_release(
            release_id=release_id,
            stable_edition_id=stable_id,
            canary_edition_id=canary_id,
        )
        return HTTPStatus.OK, result

    def _handle_canary_arbitrate(self, body: dict[str, Any]) -> tuple[int, dict[str, object]]:
        release_id = body.get("release_id")
        raw_probes = body.get("probes")
        if not isinstance(release_id, str) or not isinstance(raw_probes, list) or not raw_probes:
            return HTTPStatus.BAD_REQUEST, {
                "error": "arbitrate requires release_id (str) and a non-empty probes list",
                "code": "INVALID_PAYLOAD",
            }
        probes: list[QueryProbe] = []
        for item in raw_probes:
            if not isinstance(item, dict) or not isinstance(item.get("query_id"), str):
                return HTTPStatus.BAD_REQUEST, {
                    "error": "each probe needs a string query_id",
                    "code": "INVALID_PAYLOAD",
                }
            tested = item.get("tested_process_modes") or [item.get("process_mode", "MIRROR_EDM")]
            probes.append(
                QueryProbe(
                    query_id=str(item["query_id"]),
                    routing_key=str(item.get("routing_key", f"rk-{item['query_id']}")),
                    process_mode=str(item.get("process_mode", "MIRROR_EDM")),
                    raw_query=str(item.get("raw_query", "")),
                    spec_text=str(item.get("spec_text", "")),
                    raw_logits=item.get("raw_logits"),
                    tested_process_modes=tuple(str(m) for m in tested),
                    timestamp_utc=str(item.get("timestamp_utc", "2026-12-16T08:30:00Z")),
                )
            )
        report = self.pipeline.arbitrate_canary_batch(release_id=release_id, probes=probes)
        return HTTPStatus.OK, report

    def _handle_canary_annotation(self, body: dict[str, Any]) -> tuple[int, dict[str, object]]:
        release_id = body.get("release_id")
        ann = body.get("annotation")
        if not isinstance(release_id, str) or not isinstance(ann, dict):
            return HTTPStatus.BAD_REQUEST, {
                "error": "annotation requires release_id (str) and annotation object",
                "code": "INVALID_PAYLOAD",
            }
        if not isinstance(ann.get("annotation_id"), str) or not isinstance(ann.get("query_id"), str):
            return HTTPStatus.BAD_REQUEST, {
                "error": "annotation requires annotation_id and query_id strings",
                "code": "INVALID_PAYLOAD",
            }
        sample = AnnotationSample(
            annotation_id=str(ann["annotation_id"]),
            query_id=str(ann["query_id"]),
            expected_grade=ann.get("expected_grade"),
            verdict=str(ann.get("verdict", "")),
            arrived_at_utc=str(ann.get("arrived_at_utc", "2026-12-16T08:30:00Z")),
        )
        decision = self.pipeline.submit_canary_annotation(release_id=release_id, annotation=sample)
        return HTTPStatus.OK, decision

    def _handle_canary_rollback(self, body: dict[str, Any]) -> tuple[int, dict[str, object]]:
        release_id = body.get("release_id")
        if not isinstance(release_id, str):
            return HTTPStatus.BAD_REQUEST, {
                "error": "canary rollback requires release_id (str)",
                "code": "INVALID_PAYLOAD",
            }
        result = self.pipeline.rollback_canary_release(release_id)
        return HTTPStatus.OK, result


def make_handler(app: GraphiteQueryApp) -> type[BaseHTTPRequestHandler]:
    class _Handler(BaseHTTPRequestHandler):
        def _send_json(self, status_code: int, body: dict[str, object]) -> None:
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            status_code, body = app.dispatch("GET", self.path)
            self._send_json(status_code, body)

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0") or "0")
            raw_bytes = self.rfile.read(length) if length > 0 else b"{}"
            try:
                payload = json.loads(raw_bytes.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {"error": f"Invalid JSON body: {exc}", "code": "INVALID_JSON"},
                )
                return
            status_code, body = app.dispatch("POST", self.path, payload)
            self._send_json(status_code, body)

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

    return _Handler


def create_server(
    *,
    host: str = "0.0.0.0",
    port: int = 8000,
    db_path: str | None = None,
    config_dir: str | None = None,
) -> tuple[ThreadingHTTPServer, GraphiteQueryPipeline, GraphiteQueryApp]:
    pipeline = GraphiteQueryPipeline(db_path=db_path, config_dir=config_dir)
    app = GraphiteQueryApp(pipeline)
    httpd = ThreadingHTTPServer((host, port), make_handler(app))
    return httpd, pipeline, app


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Graphite EDM Query HTTP JSON Server")
    parser.add_argument("--host", default=os.environ.get("EDM_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("EDM_PORT", "8000")))
    parser.add_argument("--db", default=os.environ.get("EDM_VAULT_DB", "/tmp/graphite_vault.sqlite"))
    parser.add_argument("--config-dir", default=os.environ.get("EDM_CONFIG_DIR"))
    args = parser.parse_args(argv)

    httpd, pipeline, _ = create_server(
        host=args.host,
        port=args.port,
        db_path=args.db,
        config_dir=args.config_dir,
    )
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
        pipeline.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
