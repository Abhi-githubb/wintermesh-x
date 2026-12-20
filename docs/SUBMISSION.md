# WinterMesh X — Hackathon Submission Pack

**Team:** Forsaken  
**Event:** AWS Winter Hacks 2026  
**Live App:** https://main.d15wg9qn4c3zez.amplifyapp.com  
**API Endpoint:** `https://6x76m9r515.execute-api.us-east-1.amazonaws.com/v1`

---

## Concise Project Description (Copy-Paste Ready)

**Tagline:** *Reliability-aware passenger disruption recovery for winter transit — built on AWS with atomic seat guarantees, accessibility protection, and offline-first driver sync.*

**Summary (≈140 words):**  
Winter storms don't just delay buses — they break connections, knock out vehicle accessibility bays, and drop driver connectivity. **WinterMesh X** is an event-driven disruption recovery platform (not a booking clone or chatbot) that automatically generates auditable passenger reassignment recommendations when vehicles are cancelled, delayed, capacity-reduced, or restored.

Its pure-Python optimization engine models transit networks as directed graphs and solves lexicographic objectives: maximizing fulfilled journeys, protecting wheelchair-accessible capacity from unnecessary consumption by unrestricted passengers, minimizing delay, and minimizing reassignments — using exact min-cost max-flow for unit-seat subproblems and a deterministic regret-greedy heuristic for unsplittable groups.

Deployed on **AWS Amplify, API Gateway HTTP API v2, Cognito JWT Auth, AWS Lambda, Amazon DynamoDB (`TransactWriteItems`), and CloudWatch**, WinterMesh X guarantees zero double bookings, survives offline driver reloads via an IndexedDB outbox, and enforces human-in-the-loop operator approval before committing changes.

---

## 2-Minute-50-Second Demo Video Script (`0:00` – `2:50`)

> **Before recording:** Open two browser profiles (Operator signed into Amplify; Driver Console ready) and clear no audit logs. Clearly mention that network data is `SIMULATED`.

### `0:00 – 0:20` (20s) · Hook & Problem
**Visual:** Show the **Operations Center** (`https://main.d15wg9qn4c3zez.amplifyapp.com`) with the React Flow hub-and-spoke topology and `SIMULATED` pill visible.  
**Voiceover:**  
"When a winter storm cancels a shuttle or drops a wheelchair bay, transit dispatchers juggle spreadsheets while passengers wait in the cold and driver tablets lose signal. I'm showing **WinterMesh X** by Team Forsaken — a reliability-aware disruption recovery platform running live on AWS. Every assignment is a planning recommendation requiring operator approval, never autonomous vehicle control."

### `0:20 – 0:45` (25s) · Architecture & Security Baseline
**Visual:** Briefly flash the architecture diagram in `README.md`, then return to **Operations Center** showing KPI cards (Total Bookings vs Seated Passengers, Active Trips, Capacity Util.) and Cognito JWT badge in the header.  
**Voiceover:**  
"The frontend runs on AWS Amplify with Cognito OAuth2 PKCE authentication. API Gateway validates JWTs and fails closed with `401` on any unauthenticated mutation. Behind it, AWS Lambda runs a pure-Python optimizer with zero SDK coupling, writing to a single-table Amazon DynamoDB store using `TransactWriteItems`, optimistic concurrency, and durable SHA-256 idempotency records."

### `0:45 – 1:25` (40s) · Live Disruption → Recovery Plan → Commit
**Visual:** Navigate to **Recovery Center**. Select an active upcoming `SIM-W...` trip with passengers, choose `VEHICLE_CANCELLED`, enter a winter icing reason, click **Trigger & Auto-Plan**. Show the `PROPOSED` plan preview, affected bookings, proposed assignments, runtime (`~39.2 ms` measured live on AWS), and unassigned reason codes (noting historical expired wave rows if present). Click **Approve & Commit** and show `COMMITTED`.  
**Voiceover:**  
"Let's inject a real winter cancellation through AWS. WinterMesh X records the disruption atomically, checks hard feasibility constraints — stop order, departure windows, max wait, features, group size, and wheelchair bays — and runs tiered min-cost max-flow plus our unsplittable-group heuristic. In our live AWS verification, cancelling a busy trip recovered **6 bookings and 10 passengers in 39.2 milliseconds**. Notice plan preview is strictly separated from commit: nothing mutates reservations until an operator approves. We commit now — DynamoDB aggregates per-trip deltas atomically with zero double bookings."

### `1:25 – 2:00` (35s) · Offline Driver Console & IndexedDB Sync
**Visual:** Open **Driver Console**. Disconnect network (or DevTools Offline toggle). Submit a `VEHICLE_DELAYED` update. Show `PENDING` in the outbox. **Reload the page** to prove persistence. Restore network, click sync, and show server acknowledgement `APPLIED` (plus duplicate replay returning `DUPLICATE_IGNORED` if time permits).  
**Voiceover:**  
"Winter routes lose cell service. On the mobile-first Driver Console, let's go offline and report a delay. It gets a unique event ID and per-device sequence number inside IndexedDB and stays strictly `PENDING` — even after a full browser reload. When connectivity returns, the batch sync API processes updates per producer, rejects stale out-of-order events, and only clears the queue after explicit server confirmation — `APPLIED`."

### `2:00 – 2:25` (25s) · Benchmark Lab & Algorithmic Honesty
**Visual:** Open **Benchmark Lab**. Switch across seeds (`2026`, `99`, `7`). Point to `0` overbooking and `0` accessibility violations, and point out the honest wait-time trade-off on seeds like `7` and `99`.  
**Voiceover:**  
"In Benchmark Lab, we run our optimizer head-to-head against a greedy first-come-first-served baseline across five deterministic 1,000-booking synthetic seeds. Both keep zero overbooking and zero accessibility violations. On seed 99 we fulfill an extra booking; on several seeds, protecting wheelchair capacity adds roughly one minute of wait time for unrestricted riders — and we report every unfavorable trade-off transparently rather than cherry-picking."

### `2:25 – 2:50` (25s) · Audit Trail & Closing
**Visual:** Open **Audit & Health**. Scroll recent entries showing `NETWORK_SEEDED`, `DISRUPTION_APPLIED`, `PLAN_COMMITTED`, and `DATA_ORIGIN` tags. Return briefly to the live **Operations Center**.  
**Voiceover:**  
"Every decision is append-only and auditable — our Lambda role intentionally omits `dynamodb:DeleteItem`. Between Cognito RBAC, atomic DynamoDB seat guarantees, offline-safe driver sync, and transparent recovery optimization, WinterMesh X turns chaotic winter disruptions into verifiable operations. Thank you for watching — Team Forsaken, AWS Winter Hacks 2026."

---

## Pre-Recording Checklist

- [ ] Browser signed in via Cognito Hosted UI (`https://main.d15wg9qn4c3zez.amplifyapp.com`)
- [ ] DevTools Network tab closed/clean so no JWT tokens appear on screen
- [ ] Do **not** show `frontend/.env.production`, AWS Console credentials, or presigned URLs
- [ ] Confirm fresh `SIM-W...` future-dated trip is selected in Recovery Center before hitting record
