"""Photomask blank request normalization, unit conversion, and offset-safe lexer."""

from __future__ import annotations

import re
import unicodedata
from datetime import datetime, timezone
from typing import Iterable

from photomask_blank_recall.mask_intent_lexer.contracts import (
    MaskIntentError,
    NormalizedMaskIntent,
    RawMaskRequest,
    TokenSpan,
)

SUBSTRATE_ALIASES: dict[str, str] = {
    "6025": "6025",
    "6x6x0.25": "6025",
    "6x6x0.25in": "6025",
    "152.4mm": "6025",
    "152x152x6.35": "6025",
    "标准6寸": "6025",
    "6025-qz": "6025",
    "5009": "5009",
    "5x5x0.09": "5009",
    "5x5x0.09in": "5009",
    "127mm": "5009",
    "9025": "9025",
    "9x9x0.25": "9025",
}

ABSORBER_ALIASES: dict[str, str] = {
    "cr": "CR_BINARY",
    "arc-cr": "CR_BINARY",
    "binary-cr": "CR_BINARY",
    "binary": "CR_BINARY",
    "铬膜": "CR_BINARY",
    "二进制铬版": "CR_BINARY",
    "mosi": "MOSI_ATT_PSM",
    "omog": "MOSI_ATT_PSM",
    "psm": "MOSI_ATT_PSM",
    "epsm": "MOSI_ATT_PSM",
    "att-psm": "MOSI_ATT_PSM",
    "硅化钼": "MOSI_ATT_PSM",
    "tabn": "TABN_EUV",
    "tan": "TABN_EUV",
    "tabn-euv": "TABN_EUV",
    "euv-abs": "TABN_EUV",
}

LITHO_ALIASES: dict[str, str] = {
    "euv": "EUV",
    "13.5nm": "EUV",
    "arfi": "ArFi",
    "193i": "ArFi",
    "immersion": "ArFi",
    "arf": "ArF",
    "193nm": "ArF",
    "krf": "KrF",
    "248nm": "KrF",
    "i-line": "i-line",
    "iline": "i-line",
    "365nm": "i-line",
}

RESIST_ALIASES: dict[str, str] = {
    "car_euv": "CAR_EUV",
    "euv-car": "CAR_EUV",
    "car_arf": "CAR_ARF",
    "arf-car": "CAR_ARF",
    "ca_krf": "CA_KRF",
    "krf-ca": "CA_KRF",
    "novolak_iline": "NOVOLAK_ILINE",
    "novolak": "NOVOLAK_ILINE",
    "uncoated": "UNCOATED",
    "裸板": "UNCOATED",
}

DEFAULT_LITHO_RESIST: dict[str, str] = {
    "EUV": "CAR_EUV",
    "ArFi": "CAR_ARF",
    "ArF": "CAR_ARF",
    "KrF": "CA_KRF",
    "i-line": "NOVOLAK_ILINE",
}

DEFAULT_FLATNESS_BY_LITHO: dict[str, float] = {
    "EUV": 60.0,
    "ArFi": 200.0,
    "ArF": 240.0,
    "KrF": 330.0,
    "i-line": 900.0,
}

DEFAULT_BIREF_BY_LITHO: dict[str, float] = {
    "EUV": 0.35,
    "ArFi": 1.0,
    "ArF": 1.3,
    "KrF": 1.8,
    "i-line": 3.8,
}

DEFAULT_DEFECT_BY_LITHO: dict[str, float] = {
    "EUV": 20.0,
    "ArFi": 30.0,
    "ArF": 40.0,
    "KrF": 60.0,
    "i-line": 200.0,
}

DEFECT_PATTERN = re.compile(
    r"(?:<=|<|max|defect|缺陷)?\s*(\d+(?:\.\d+)?)\s*(nm|um|µm|μm)\b",
    re.IGNORECASE,
)
TIR_PATTERN = re.compile(
    r"(?:tir|flatness|平坦度)\s*(?:<=|<|=|:)?\s*(\d+(?:\.\d+)?)\s*(nm|um|µm|μm)?",
    re.IGNORECASE,
)


def to_halfwidth_lower(text: str) -> str:
    """Convert full-width ASCII variants via NFKC without shifting length on pure ASCII."""
    normalized = unicodedata.normalize("NFKC", text)
    return normalized.strip()


def parse_length_nm(raw_value: str | float | int | None, default_nm: float, field_name: str) -> float:
    """Parse numeric or string length specification (nm or um/μm) into nanometers."""
    if raw_value is None or str(raw_value).strip() == "":
        return default_nm
    if isinstance(raw_value, (int, float)):
        val = float(raw_value)
        if val <= 0.0:
            raise MaskIntentError("INVALID_METRIC_BOUND", f"{field_name} must be positive, got {raw_value}")
        return val
    cleaned = to_halfwidth_lower(str(raw_value)).lower().replace(",", "")
    match = re.fullmatch(r"([+-]?\d+(?:\.\d+)?)\s*(nm|um|µm|μm)?", cleaned)
    if not match:
        raise MaskIntentError("INVALID_LENGTH_SPEC", f"cannot parse {field_name}: {raw_value}")
    magnitude = float(match.group(1))
    unit = match.group(2) or "nm"
    if magnitude <= 0.0:
        raise MaskIntentError("INVALID_METRIC_BOUND", f"{field_name} must be positive, got {raw_value}")
    if unit in {"um", "µm", "μm"}:
        return round(magnitude * 1000.0, 6)
    return round(magnitude, 6)


def parse_utc_timestamp(raw_ts: str, fallback_utc: str = "2026-12-06T08:00:00Z") -> tuple[str, float]:
    """Parse ISO-8601 timestamps (Z or +HH:MM/-HH:MM) into canonical UTC ISO and epoch seconds."""
    candidate = raw_ts.strip() or fallback_utc
    if candidate.endswith("Z"):
        candidate = candidate[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(candidate)
    except ValueError as exc:
        raise MaskIntentError("INVALID_TIMESTAMP", f"invalid eval_time format: {raw_ts}") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    utc_dt = dt.astimezone(timezone.utc)
    return utc_dt.strftime("%Y-%m-%dT%H:%M:%SZ"), utc_dt.timestamp()


class MaskIntentLexerService:
    """Parses and normalizes semiconductor photomask blank retrieval requests."""

    def __init__(self, default_eval_utc: str = "2026-12-06T08:00:00Z") -> None:
        self.default_eval_utc = default_eval_utc

    def _scan_spans(self, raw_query: str) -> list[TokenSpan]:
        spans: list[TokenSpan] = []
        if not raw_query:
            return spans
        alias_tables: tuple[tuple[str, dict[str, str]], ...] = (
            ("substrate", SUBSTRATE_ALIASES),
            ("absorber", ABSORBER_ALIASES),
            ("litho", LITHO_ALIASES),
            ("resist", RESIST_ALIASES),
        )
        # Scan word-like chunks with exact character indices in the original raw_query.
        for match in re.finditer(r"[^\s,;，；]+", raw_query):
            surface = match.group(0)
            folded = to_halfwidth_lower(surface).lower()
            matched_cat = ""
            canonical = ""
            for category, table in alias_tables:
                if folded in table:
                    matched_cat = category
                    canonical = table[folded]
                    break
            if not matched_cat:
                # Check embedded alias fragments such as "缺陷<=0.035um" or "TIR<=210nm"
                for category, table in alias_tables:
                    for key, canon_val in table.items():
                        if len(key) >= 3 and key in folded:
                            matched_cat = category
                            canonical = canon_val
                            break
                    if matched_cat:
                        break
            if matched_cat:
                spans.append(
                    TokenSpan(
                        surface=surface,
                        canonical=canonical,
                        category=matched_cat,
                        start_char=match.start(),
                        end_char=match.end(),
                    )
                )
        return spans

    def _resolve_alias(self, explicit_val: str, spans: Iterable[TokenSpan], category: str) -> str:
        if explicit_val.strip():
            folded = to_halfwidth_lower(explicit_val).lower()
            if category == "substrate" and folded in SUBSTRATE_ALIASES:
                return SUBSTRATE_ALIASES[folded]
            if category == "absorber" and folded in ABSORBER_ALIASES:
                return ABSORBER_ALIASES[folded]
            if category == "litho" and folded in LITHO_ALIASES:
                return LITHO_ALIASES[folded]
            if category == "resist" and folded in RESIST_ALIASES:
                return RESIST_ALIASES[folded]
            return explicit_val.strip()
        for span in spans:
            if span.category == category:
                return span.canonical
        return ""

    def normalize(self, request: RawMaskRequest | dict[str, Any]) -> NormalizedMaskIntent:
        """Normalize raw mask-shop payload into canonical constraints and domain tokens."""
        req = request if isinstance(request, RawMaskRequest) else RawMaskRequest.from_dict(request)
        if req.requested_lots <= 0:
            raise MaskIntentError("INVALID_LOT_COUNT", f"requested_lots must be > 0, got {req.requested_lots}")
        if req.max_pinhole_count < 0:
            raise MaskIntentError("INVALID_PINHOLE_CAP", f"max_pinhole_count cannot be negative")

        spans = self._scan_spans(req.raw_query)
        substrate = self._resolve_alias(req.substrate, spans, "substrate")
        absorber = self._resolve_alias(req.absorber, spans, "absorber")
        litho = self._resolve_alias(req.litho_node, spans, "litho")
        resist = self._resolve_alias(req.resist_grade, spans, "resist")

        warnings: list[str] = []
        recognized_count = sum(1 for item in (substrate, absorber, litho, resist) if item)
        is_ood = recognized_count == 0
        if is_ood:
            warnings.append("NO_PHOTOMASK_DOMAIN_SIGNAL")

        if not substrate:
            substrate = "6025"
            warnings.append("DEFAULTED_SUBSTRATE_6025")
        if not litho:
            litho = "ArFi" if absorber == "MOSI_ATT_PSM" else ("EUV" if absorber == "TABN_EUV" else "ArF")
            warnings.append(f"INFERRED_LITHO_{litho}")
        if not absorber:
            absorber = "TABN_EUV" if litho == "EUV" else ("MOSI_ATT_PSM" if litho == "ArFi" else "CR_BINARY")
            warnings.append(f"INFERRED_ABSORBER_{absorber}")
        if not resist:
            resist = DEFAULT_LITHO_RESIST.get(litho, "CAR_ARF")

        query_folded = to_halfwidth_lower(req.raw_query)
        inferred_defect = DEFAULT_DEFECT_BY_LITHO.get(litho, 40.0)
        if req.max_defect_spec is None or str(req.max_defect_spec).strip() == "":
            m_def = DEFECT_PATTERN.search(query_folded)
            if m_def:
                inferred_defect = parse_length_nm(f"{m_def.group(1)}{m_def.group(2)}", inferred_defect, "raw_query_defect")
        max_defect_nm = parse_length_nm(req.max_defect_spec, inferred_defect, "max_defect_spec")

        inferred_tir = DEFAULT_FLATNESS_BY_LITHO.get(litho, 250.0)
        if req.max_flatness_tir_nm is None or str(req.max_flatness_tir_nm).strip() == "":
            m_tir = TIR_PATTERN.search(query_folded)
            if m_tir:
                unit = m_tir.group(2) or "nm"
                inferred_tir = parse_length_nm(f"{m_tir.group(1)}{unit}", inferred_tir, "raw_query_tir")
        target_tir_nm = parse_length_nm(req.max_flatness_tir_nm, inferred_tir, "max_flatness_tir_nm")

        default_biref = DEFAULT_BIREF_BY_LITHO.get(litho, 1.5)
        if req.max_birefringence_nm_cm is None or str(req.max_birefringence_nm_cm).strip() == "":
            max_biref = default_biref
        else:
            try:
                max_biref = float(req.max_birefringence_nm_cm)
            except (TypeError, ValueError) as exc:
                raise MaskIntentError("INVALID_BIREFRINGENCE", f"invalid max_birefringence_nm_cm: {req.max_birefringence_nm_cm}") from exc
            if max_biref <= 0.0:
                raise MaskIntentError("INVALID_BIREFRINGENCE", "max_birefringence_nm_cm must be positive")

        eval_utc, eval_epoch = parse_utc_timestamp(req.eval_time, self.default_eval_utc)

        raw_tokens = [
            substrate,
            absorber,
            litho,
            resist,
            *[s.canonical for s in spans],
            *[tok.lower() for tok in re.findall(r"[A-Za-z0-9_.-]+", query_folded) if len(tok) >= 2],
        ]
        dedup_tokens: list[str] = []
        seen: set[str] = set()
        for tok in raw_tokens:
            low = tok.strip().lower()
            if low and low not in seen:
                seen.add(low)
                dedup_tokens.append(low)

        return NormalizedMaskIntent(
            request_id=req.request_id,
            substrate_code=substrate,
            absorber_family=absorber,
            litho_node=litho,
            resist_grade=resist,
            max_defect_nm=max_defect_nm,
            target_flatness_tir_nm=target_tir_nm,
            max_birefringence_nm_cm=max_biref,
            max_pinhole_count=req.max_pinhole_count,
            requested_lots=req.requested_lots,
            eval_time_utc=eval_utc,
            eval_epoch_sec=eval_epoch,
            query_tokens=tuple(dedup_tokens),
            token_spans=tuple(spans),
            is_out_of_domain=is_ood,
            warnings=tuple(warnings),
        )
