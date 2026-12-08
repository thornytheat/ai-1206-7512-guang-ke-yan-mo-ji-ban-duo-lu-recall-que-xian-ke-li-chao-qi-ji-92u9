"""Standard-library ThreadingHTTPServer exposing photomask recall and quarantine APIs."""

from __future__ import annotations

import argparse
import json
import os
import sys
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from photomask_blank_recall.blank_ban_registry import PolicyRegistryError
from photomask_blank_recall.blank_wal_store import StalePolicyRevisionError
from photomask_blank_recall.cassette_quota_divider import CassetteQuotaError
from photomask_blank_recall.mask_dispatch_log import DispatchLogError
from photomask_blank_recall.mask_intent_lexer import MaskIntentError
from photomask_blank_recall.pipeline import PhotomaskRecallPipeline
from photomask_blank_recall.shipping_manifest import ShippingManifestError

ROUTE_MANIFEST: tuple[dict[str, str], ...] = (
    {"method": "GET", "path": "/healthz", "summary": "Service liveness and storage mode probe"},
    {"method": "GET", "path": "/routes", "summary": "List registered HTTP JSON endpoints"},
    {"method": "GET", "path": "/api/v1/rules/active", "summary": "Fetch active pinhole/resist policy revision"},
    {"method": "GET", "path": "/api/v1/dispatch/journal", "summary": "Read hash-chained dispatch log entries"},
    {"method": "POST", "path": "/api/v1/blanks/recall", "summary": "Run full recall, quarantine, IPS rank, and quota"},
    {"method": "POST", "path": "/api/v1/shipping/manifest", "summary": "Build spec-protected shipping manifest from multi-hit recall"},
    {"method": "POST", "path": "/api/v1/shipping/recheck", "summary": "Submit flatness recheck and replan with retention decisions"},
    {"method": "POST", "path": "/api/v1/shipping/confirm", "summary": "Idempotently confirm the current shipping manifest to the ledger"},
    {"method": "POST", "path": "/api/v1/shipping/run-scenario", "summary": "Run the canonical before/after recheck verification scenario"},
    {"method": "POST", "path": "/api/v1/quarantine/arbitrate", "summary": "Screen a blank batch against active gate rules"},
    {"method": "POST", "path": "/api/v1/rank/debias", "summary": "Run batch-invariant IPS debiasing over candidate scores"},
    {"method": "POST", "path": "/api/v1/cassettes/allocate", "summary": "Compute Hamilton integer lot allocation across SMIF pods"},
    {"method": "POST", "path": "/api/v1/rules/publish", "summary": "Publish policy revision with optimistic WAL lock"},
    {"method": "POST", "path": "/api/v1/rules/rollback", "summary": "Rollback policy to target revision and clear caches"},
    {"method": "POST", "path": "/api/v1/dispatch/export", "summary": "Atomically export verified dispatch journal JSON"},
    {"method": "POST", "path": "/api/v1/eval/probe", "summary": "Compute Recall@k, NDCG@k, and MRR on benchmark slices"},
)


class PhotomaskHttpHandler(BaseHTTPRequestHandler):
    """HTTP JSON request handler backed by a shared PhotomaskRecallPipeline."""

    server_version = "PhotomaskBlankRecall/0.1"

    @property
    def pipeline(self) -> PhotomaskRecallPipeline:
        return self.server.pipeline  # type: ignore[attr-defined]

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def _write_json(self, status: int, payload: dict[str, Any]) -> None:
        encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def _read_json_body(self) -> dict[str, Any]:
        raw_len = self.headers.get("Content-Length", "").strip()
        if not raw_len:
            raise MaskIntentError("EMPTY_BODY", "Content-Length header is required")
        try:
            length = int(raw_len)
        except ValueError as exc:
            raise MaskIntentError("INVALID_CONTENT_LENGTH", f"invalid Content-Length: {raw_len}") from exc
        if length <= 0 or length > 2_097_152:
            raise MaskIntentError("INVALID_BODY_SIZE", f"request body length out of bounds: {length}")
        raw_bytes = self.rfile.read(length)
        try:
            decoded = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise MaskIntentError("MALFORMED_JSON", f"invalid JSON payload: {exc}") from exc
        if not isinstance(decoded, dict):
            raise MaskIntentError("JSON_OBJECT_REQUIRED", "JSON root must be an object")
        return decoded

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path
        if path == "/healthz":
            self._write_json(HTTPStatus.OK, self.pipeline.status_snapshot())
            return
        if path == "/routes":
            self._write_json(HTTPStatus.OK, {"routes": list(ROUTE_MANIFEST)})
            return
        if path == "/api/v1/rules/active":
            snap = self.pipeline.ban_registry.active_snapshot()
            revisions = [v.to_dict() for v in self.pipeline.ban_registry.list_revision_views()]
            self._write_json(
                HTTPStatus.OK,
                {
                    "active_policy": snap.to_dict(),
                    "revisions": revisions,
                },
            )
            return
        if path == "/api/v1/dispatch/journal":
            qs = parse_qs(parsed.query)
            try:
                limit = int((qs.get("limit") or ["100"])[0])
            except ValueError:
                self._write_json(HTTPStatus.BAD_REQUEST, {"error": "INVALID_LIMIT", "detail": "limit must be int"})
                return
            if limit <= 0:
                self._write_json(HTTPStatus.BAD_REQUEST, {"error": "INVALID_LIMIT", "detail": "limit must be > 0"})
                return
            entries = [e.to_dict() for e in self.pipeline.dispatch_log.list_entries(limit=limit)]
            integrity = self.pipeline.dispatch_log.verify_chain(limit=limit).to_dict()
            self._write_json(HTTPStatus.OK, {"entries": entries, "chain_integrity": integrity})
            return
        self._write_json(HTTPStatus.NOT_FOUND, {"error": "ROUTE_NOT_FOUND", "path": path})

    def do_POST(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        try:
            body = self._read_json_body()
            if path == "/api/v1/blanks/recall":
                top_k = int(body.get("top_k", 12))
                record = bool(body.get("record_journal", True))
                result = self.pipeline.execute_dispatch_recall(body, top_k=top_k, record_journal=record)
                self._write_json(HTTPStatus.OK, result)
                return

            if path == "/api/v1/shipping/manifest":
                manifest = self.pipeline.build_shipping_manifest(
                    body,
                    shipping_order_id=str(body.get("shipping_order_id") or "") or None,
                    quantity=(int(body["quantity"]) if body.get("quantity") is not None else None),
                    top_k=int(body.get("top_k", 24)),
                    allow_cross_spec_fallback=bool(body.get("allow_cross_spec_fallback", False)),
                    extra_blanks=body.get("extra_blanks") or (),
                )
                self._write_json(HTTPStatus.OK, manifest.to_dict())
                return

            if path == "/api/v1/shipping/recheck":
                order_id = str(body.get("shipping_order_id") or "").strip()
                if not order_id:
                    raise ShippingManifestError("MISSING_SHIPPING_ORDER_ID", "shipping_order_id is required")
                report = self.pipeline.shipping.replan_after_recheck(order_id, body)
                self._write_json(HTTPStatus.OK, report.to_dict())
                return

            if path == "/api/v1/shipping/confirm":
                order_id = str(body.get("shipping_order_id") or "").strip()
                if not order_id:
                    raise ShippingManifestError("MISSING_SHIPPING_ORDER_ID", "shipping_order_id is required")
                receipt = self.pipeline.shipping.confirm_current(
                    order_id,
                    idempotency_key=str(body["idempotency_key"]) if body.get("idempotency_key") else None,
                    status=str(body.get("status", "CONFIRMED")),
                    revoked_blank_ids=body.get("revoked_blank_ids") or (),
                    extra_meta=body.get("extra_meta") or None,
                )
                self._write_json(HTTPStatus.OK, receipt.to_dict())
                return

            if path == "/api/v1/shipping/run-scenario":
                scenario_doc = body if body.get("order") else None
                report = self.pipeline.run_shipping_recheck_scenario(scenario_doc=scenario_doc)
                status_code = HTTPStatus.OK if report.get("all_checks_passed") else HTTPStatus.UNPROCESSABLE_ENTITY
                self._write_json(status_code, report)
                return

            if path == "/api/v1/quarantine/arbitrate":
                intent = self.pipeline.lexer.normalize(body.get("request") or body)
                blank_ids = body.get("blank_ids")
                if blank_ids is not None:
                    if not isinstance(blank_ids, list):
                        raise MaskIntentError("INVALID_BLANK_IDS", "blank_ids must be an array")
                    selected = [
                        self.pipeline.catalog_by_id[bid]
                        for bid in blank_ids
                        if bid in self.pipeline.catalog_by_id
                    ]
                else:
                    selected = list(self.pipeline.catalog)
                summary = self.pipeline.gate.screen_batch(selected, intent)
                self._write_json(HTTPStatus.OK, summary.to_dict())
                return

            if path == "/api/v1/rank/debias":
                intent = self.pipeline.lexer.normalize(body.get("request") or body)
                top_k = int(body.get("top_k", 8))
                recalled = self.pipeline.multi_hit.recall(intent, top_k=top_k)
                ranked = self.pipeline.ranker.rank_candidates(
                    request_id=intent.request_id,
                    candidates=recalled.candidates,
                    is_out_of_domain=intent.is_out_of_domain,
                )
                self._write_json(HTTPStatus.OK, ranked.to_dict())
                return

            if path == "/api/v1/cassettes/allocate":
                if "requested_lots" not in body:
                    raise CassetteQuotaError("MISSING_REQUESTED_LOTS", "requested_lots is required")
                lots = int(body["requested_lots"])
                weights = body.get("weights_by_cassette")
                if weights is not None and not isinstance(weights, dict):
                    raise CassetteQuotaError("INVALID_WEIGHTS", "weights_by_cassette must be an object")
                plan = self.pipeline.quota_divider.allocate(lots, weights_by_cassette=weights)
                self._write_json(HTTPStatus.OK, plan.to_dict())
                return

            if path == "/api/v1/rules/publish":
                exp = body.get("expected_revision")
                if exp is None:
                    raise PolicyRegistryError("MISSING_EXPECTED_REVISION", "expected_revision is required")
                receipt = self.pipeline.publish_rules(
                    new_rules=body.get("quarantine_rules"),
                    ips_overrides=body.get("ips_settings"),
                    expected_revision=int(exp),
                    operator=str(body.get("operator", "api-operator")),
                    note=str(body.get("note", "api publish")),
                )
                self._write_json(HTTPStatus.OK, receipt.to_dict())
                return

            if path == "/api/v1/rules/rollback":
                if "target_revision" not in body or "expected_revision" not in body:
                    raise PolicyRegistryError(
                        "MISSING_ROLLBACK_PARAMS",
                        "target_revision and expected_revision are required",
                    )
                receipt = self.pipeline.rollback_rules(
                    target_revision=int(body["target_revision"]),
                    expected_revision=int(body["expected_revision"]),
                    operator=str(body.get("operator", "api-operator")),
                    reason=str(body.get("reason", "api rollback")),
                )
                self._write_json(HTTPStatus.OK, receipt.to_dict())
                return

            if path == "/api/v1/dispatch/export":
                out_path = str(body.get("output_path", "")).strip()
                if not out_path:
                    raise DispatchLogError("MISSING_OUTPUT_PATH", "output_path is required")
                receipt = self.pipeline.export_journal(Path(out_path))
                self._write_json(HTTPStatus.OK, receipt.to_dict())
                return

            if path == "/api/v1/eval/probe":
                slices = body.get("slices")
                if not isinstance(slices, list):
                    raise MaskIntentError("INVALID_EVAL_SLICES", "slices must be a list")
                k_val = int(body.get("k", 3))
                if k_val <= 0:
                    raise MaskIntentError("INVALID_EVAL_K", "k must be positive")
                report = self.pipeline.evaluate_slices(slices, k=k_val)
                self._write_json(HTTPStatus.OK, report.to_dict())
                return

            self._write_json(HTTPStatus.NOT_FOUND, {"error": "ROUTE_NOT_FOUND", "path": path})
        except StalePolicyRevisionError as exc:
            self._write_json(
                HTTPStatus.CONFLICT,
                {
                    "error": exc.code,
                    "detail": str(exc),
                    "expected_revision": exc.expected_revision,
                    "current_revision": exc.current_revision,
                },
            )
        except ShippingManifestError as exc:
            self._write_json(
                exc.http_status if isinstance(exc.http_status, int) else HTTPStatus.BAD_REQUEST,
                {"error": exc.code, "detail": str(exc)},
            )
        except (
            MaskIntentError,
            CassetteQuotaError,
            PolicyRegistryError,
            DispatchLogError,
            ValueError,
            TypeError,
        ) as exc:
            code = getattr(exc, "code", "INVALID_REQUEST")
            self._write_json(HTTPStatus.BAD_REQUEST, {"error": code, "detail": str(exc)})


def create_http_server(
    host: str = "0.0.0.0",
    port: int = 8000,
    db_path: str | Path | None = None,
    config_root: str | Path | None = None,
) -> ThreadingHTTPServer:
    """Create a bound ThreadingHTTPServer with attached PhotomaskRecallPipeline."""
    pipeline = PhotomaskRecallPipeline(db_path=db_path, config_root=config_root)
    server = ThreadingHTTPServer((host, port), PhotomaskHttpHandler)
    server.pipeline = pipeline  # type: ignore[attr-defined]
    return server


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Photomask Blank Recall HTTP API server")
    parser.add_argument("--host", default=os.environ.get("PHOTOMASK_BIND_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("PHOTOMASK_BIND_PORT", "8000")))
    parser.add_argument("--db-path", default=os.environ.get("PHOTOMASK_WAL_DB", ""))
    parser.add_argument("--config-dir", default=os.environ.get("PHOTOMASK_CFG_ROOT", ""))
    args = parser.parse_args(argv)

    server = create_http_server(
        host=args.host,
        port=args.port,
        db_path=args.db_path or None,
        config_root=args.config_dir or None,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.pipeline.close()  # type: ignore[attr-defined]
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
