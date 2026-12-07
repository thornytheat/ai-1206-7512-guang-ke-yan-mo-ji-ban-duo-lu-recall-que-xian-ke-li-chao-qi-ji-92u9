# Photomask Blank Recall & Quarantine System Specification

## 1. Data Contracts & Physical Units

### 1.1 Normalized Mask Request (`NormalizedMaskIntent`)
| Field | Canonical Type / Unit | Normalization Rule |
|---|---|---|
| `substrate_code` | Enum string (`6025`, `5009`, `9025`) | Maps `6x6x0.25in`, `152.4mm`, `152x152x6.35` -> `6025`; `5x5x0.09` -> `5009` |
| `absorber_family` | Enum string (`CR_BINARY`, `MOSI_ATT_PSM`, `TABN_EUV`) | Normalizes vendor/process aliases (`OMOG`, `EPSM`, `TaBN-EUV`) |
| `litho_node` | Enum string (`EUV`, `ArFi`, `ArF`, `KrF`, `i-line`) | Maps wavelength tokens (`13.5nm`, `193i`, `248nm`, `365nm`) |
| `max_defect_nm` | `float` (nanometers, `> 0`) | Converts `um`/`µm`/`μm` by `× 1000.0`; rejects `<= 0` with `INVALID_METRIC_BOUND` |
| `target_flatness_tir_nm` | `float` (nanometers, `> 0`) | Substrate flatness TIR envelope |
| `eval_time_utc` | ISO-8601 UTC (`YYYY-MM-DDTHH:MM:SSZ`) | Converts `±HH:MM` offsets to UTC |
| `token_spans` | `list[TokenSpan]` | Exact `[start_char, end_char)` offsets in `raw_query` |

### 1.2 Policy & Quarantine Rules (`GateRule`)
- **Active Interval**: Half-open `[effective_from_utc, effective_until_utc)`.
- **Resist Shelf Life**: Uncoated blanks (`UNCOATED` or empty `resist_coated_utc`) bypass expiry; coated blanks compute `age_hours = (eval_epoch - coated_epoch) / 3600.0` and `remaining_hours = resist_shelf_hours - age_hours`, triggering expiry when `remaining_hours <= -grace_hours`.
- **Arbitration Total Order**:
  $$\text{key}(r) = (-\text{ACTION\_SEVERITY}[r.\text{action}],\; -r.\text{priority},\; -r.\text{severity\_weight},\; r.\text{effective\_from\_utc},\; r.\text{rule\_id})$$
  where `BLOCK_DISPATCH=4 > QUARANTINE_HOLD=3 > REWORK_RECLEAN=2 > CONDITIONAL_ALLOW=1 > PASS=0`.

## 2. Mathematical Formulations & Numerical Tolerances

### 2.1 Multi-Channel RRF + Empirical Quantile Calibration
For channel $c \in \{\text{flatness\_biref}, \text{resist\_bm25}, \text{shop\_yield}\}$ with normalized weights $w_c$:
- **Mid-rank empirical quantile**: for $N > 1$ sorted items with tie group $[i, j)$, $q = \frac{(i + j - 1) / 2}{N - 1} \in [0, 1]$. Strictly invariant to any positive scalar multiplier $s_c > 0$.
- **Reciprocal Rank Fusion**:
  $$\text{RRF}(b) = \frac{\sum_c \frac{w_c}{k_{\text{rrf}} + \text{rank}_c(b)}}{\sum_c \frac{w_c}{k_{\text{rrf}} + 1}}, \quad \text{fused}(b) = 0.55 \cdot \text{RRF}(b) + 0.45 \cdot \sum_c w_c q_c(b)$$

### 2.2 IPS Debiasing, Shifted Softmax & Helmholtz Free Energy
- Effective propensity: $p_{\text{eff}}(b) = \max(p_{\min}, \min(1.0, p_{\text{raw}}(b)))$ with IPS weight $w_{\text{ips}}(b) = 1 / p_{\text{eff}}(b)$.
- Debiased logit: $z(b) = \alpha_{\text{rel}} \cdot \text{fused}(b) + \alpha_{\text{ips}} \cdot \text{fused}(b) \ln w_{\text{ips}}(b) - 0.12 \cdot (\text{particle\_per\_cm2} / 0.05)$.
- Shifted LogSumExp & Softmax (with $m = \max_i (z_i / T)$):
  $$\text{LSE}_T(z) = T \cdot \left(m + \ln \sum_i \exp\left(\frac{z_i}{T} - m\right)\right), \quad P_i = \frac{\exp(z_i / T - m)}{\sum_j \exp(z_j / T - m)}$$
- **Numerical Tolerance**: At logits in `[-500, +500]`, maximum absolute error against 60-digit `Decimal` reference is strictly `< 1e-6`.
- **Batch Invariance Tolerance**: Single-item batch (`batch=1`) vs padded batch (`batch=8` with `is_pad=True` masks) maximum absolute difference is strictly `< 1e-6`.
- **OOD Free Energy Gate**: Helmholtz free energy $F(z) = -\text{LSE}_T(z)$; if `is_out_of_domain` or $F(z) > \text{ood\_energy\_ceiling}$, `ood_rejected = True`.

### 2.3 Hamilton Largest-Remainder Cassette Allocation
Given pods with `min_reserve`, `max_capacity`, and demand weights $w_i \ge 0$:
$$\text{effective\_target} = \min\left(\max(\text{requested\_lots}, \sum \text{min\_reserve}_i), \sum \text{max\_capacity}_i\right)$$
Water-filling caps saturated pods and allocates residual integer units by descending `(-fractional_remainder, -weight, cassette_id)`, guaranteeing $\sum_i \text{allocated}_i = \text{effective\_target}$.

### 2.4 Offline Evaluation Edge States
- `EMPTY_RELEVANT_SET`: `relevant_count == 0` -> returns `0.0` for all metrics and `included_in_macro = False`.
- `EMPTY_PREDICTIONS`: `relevant_count > 0` and `predicted_count == 0` -> returns `0.0` and `included_in_macro = True`.
- `ALL_NEGATIVE_BUCKET`: `relevant_count > 0` and zero hits in `predicted[:k]` -> returns `0.0` and `included_in_macro = True`.

## 3. Error Codes
- `INVALID_METRIC_BOUND` / `INVALID_LENGTH_SPEC` / `INVALID_TIMESTAMP` / `INVALID_LOT_COUNT` (HTTP 400)
- `STALE_REVISION_CONFLICT` (HTTP 409)
- `EMPTY_CASSETTE_POOL` / `INFEASIBLE_RESERVE_SUM` / `EXPORT_WRITE_FAILED` (HTTP 400)
