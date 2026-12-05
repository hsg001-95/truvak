# Truvak Project Improvement Roadmap

**Goal:** Turn Truvak from a demo (simulated signal, single-worker SQLite, ~39 req/s) into a credible, production-shaped **order-completion (RTO) risk platform** with real-data validation, a scalable backend, a closed feedback loop, and a pilot-ready merchant product.

---

## Current Baseline
- **ML:** Random Forest–style models at ROC-AUC ~0.75 on semi-synthetic labels (`data/synthetic_rto.csv`, `N=97,916`). On unmodified Olist outcomes without seller/product time-aware features, baseline signal is ~0.57.
- **Backend:** FastAPI `/v1/score` (`backend/main.py`), single `uvicorn` worker, synchronous SQLite writes (`39.0 req/s`, `p99 = 1245.74 ms` under 8-thread concurrency; `29.46 ms` sequential p50).
- **Product:** Rule engine (`backend/rule_engine.py`), merchant & customer dashboards (`dashboard/`, `customer/`), browser extension (`extension/`), and Shopify webhook integration (`backend/shopify_integration.py`).
- **Key Gaps:** Train/serve feature skew risk, no outcome feedback loop, no drift monitoring or retraining pipeline, and cross-seller intelligence is limited to raw hashed IDs.

---

## Workstreams

### Workstream 1: ML Core *(Highest Priority)*
- **Real labels:** Train on observed outcomes (`canceled`, `unavailable`, late delivery, low review) with strictly causal, time-aware features (seller/region rolling history, distance/tier, freight ratio, product weight/volume).
- **Shared feature store:** Single definition of each feature (`ml/feature_store.py`) used identically in training and serving to prevent train/serve skew.
- **Model set:** Simple baseline (**Logistic Regression**) + boosted model (**LightGBM**) + post-hoc **Isotonic Calibration** as the production candidate.
- **Segmented evaluation:** Evaluate performance across payment type (COD vs. prepaid) and region tier (Tier 1/2/3).
- **Explainability in product:** Top-3 per-order reason codes from **TreeSHAP** surfaced in `/v1/score` and merchant UI.
- **Targets:** Measurable lift over the rule baseline on **PR-AUC** and **Precision@Top-10%**, with calibrated probabilities (**ECE** bounded).

### Workstream 2: Backend & Architecture
- **Database:** Migrate SQLite $\rightarrow$ PostgreSQL (`backend/db_adapter.py`) with connection pooling and async writes.
- **Scoring path:** Keep `/v1/score` read-light, load the model once at startup, and offload event/audit writes to an async queue (Redis Streams / Kafka-lite).
- **Caching:** Explicit TTL cache policy with invalidation by buyer/order and cache-hit telemetry per endpoint.
- **Concurrency:** Multi-worker deployment behind a reverse proxy, load-tested against explicit targets (**300–500 req/s**, **p99 < 150 ms**).
- **Reliability:** Idempotent webhooks, retries with exponential backoff, timeouts, and a safe fallback heuristic score if the model is unavailable.
- **API design:** Versioned endpoints (`/v1/...`), strict request validation, and standardized error codes.

### Workstream 3: Feedback Loop & MLOps
- **Outcome capture:** Record real order outcomes (`delivered`, `rto`, `canceled`) via merchant/Shopify webhooks.
- **Monitoring:** Track score drift, feature drift, calibration drift, and flag rate by region/tier.
- **Retraining:** Scheduled retraining with champion/challenger comparison and automated rollback.
- **Model registry:** Version every model artifact, data snapshot, and threshold set; log the scoring model version per order.
- **Shadow mode:** Run challenger models in shadow before they affect live merchant decisions.

### Workstream 4: Decision Engine
- **Cost-based thresholds:** Merchants configure `cost_rto`, `cost_lost_sale`, and `cost_verification`; decision thresholds derive directly from expected-cost minimization.
- **Actions:** `approve`, `otp_or_prepay_nudge`, `manual_review`, or `block_cod` driven by configurable policies.
- **Policy testing:** Replay historical orders to estimate impact and net savings before enabling a policy change.
- **Human-in-the-loop:** Reviewer queue, manual overrides, and audit log with overrides fed back as training labels.

### Workstream 5: Fairness, Privacy & Compliance
- **Fairness:** Continuous audit by region and PIN tier (flag rate, FPR, TPR, demographic-parity gap), per-group calibration, and documented mitigations.
- **Privacy:** Salted per-tenant hashing (`backend/privacy.py`), data minimization, retention limits, and purpose logging.
- **Cross-seller layer:** Privacy-preserving aggregated risk signals (thresholded counts / noise) instead of exchanging raw identifiers.
- **Consent & legal:** Map to India's **DPDP Act** obligations and provide an appeal/dispute path for flagged customers.
- **Language:** Consistently describe the score as **Order-Completion Risk**, never customer trustworthiness.

### Workstream 6: Product & UX
- **Merchant dashboard:** Risk distribution, estimated net savings, flagged orders with top-3 SHAP reason codes, and policy settings.
- **Browser extension:** Fast-lookup tool with clear reason codes and zero sensitive data exposure.
- **Customer side:** Transparent verification explanation ("why verification is needed") and dispute flow.
- **Onboarding:** Shopify app flow with one-click historical backfill for cold-start calibration.

### Workstream 7: Testing & Quality
- **Automated tests:** Unit tests for features and thresholds, API contract tests, and train-only leakage tests.
- **CI gates:** Load tests in CI with regression gates on p99 latency and PR-AUC / ROC-AUC.
- **Reproducibility:** Golden datasets and deterministic runs with fixed seeds.
- **Chaos checks:** Database outage, slow/unavailable model, and malformed webhook tests.

### Workstream 8: Validation & Pilot
- **Offline:** Temporal-split backtests on real Olist outcomes.
- **Pilot:** 1–2 real merchants (e.g., small Shopify stores), starting in shadow mode.
- **Measurement:** RTO rate among flagged vs. unflagged orders, verification conversion rate, false-block complaints, and net savings.
- **Cold start:** Start with priors and rule engine, transitioning to the learned model as merchant outcomes accumulate.

---

## Suggested 10-Week Sequencing
| Weeks | Focus |
|---|---|
| **1–2** | Real-label ML core, shared feature definitions, baseline benchmark |
| **3–4** | PostgreSQL, async writes, queue, load testing |
| **5** | Outcome capture, monitoring, model registry |
| **6–7** | Decision engine, cost-based policies, reason codes |
| **8** | Fairness audit and privacy redesign |
| **9** | Dashboard and extension polish, Shopify onboarding |
| **10** | Pilot in shadow mode, final measurement |

## Short-Timeline Priorities
1. Real-label ML core (`Workstream 1`)
2. PostgreSQL + async writes (`Workstream 2`)
3. Outcome feedback loop (`Workstream 3`)
4. Cost-based decision engine (`Workstream 4`)
5. Fairness & privacy design (`Workstream 5`)
