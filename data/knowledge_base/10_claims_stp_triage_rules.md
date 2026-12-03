---
doc_code: CL-STP
title: Claims Intake, Triage, Straight-Through Processing & Adjuster Assignment Rules
category: CLAIMS_FRAUD_RULES
lines_of_business: ALL
version: 2026.2
effective_date: 2026-01-01
---
# Claims Intake, Triage, STP & Adjuster Assignment Rules

## 1. First Notice of Loss (FNOL)

### 1.1 Minimum FNOL Data
A claim may be registered once we have: policy number or insured identity, date and approximate time of loss, loss location, cause of loss, a description of what happened, and whether anyone was injured. Missing items are requested in the acknowledgement.

### 1.2 Coverage Verification at Loss Date
Before registration, confirm the policy was in force on the loss date (loss date between effective and expiration dates and status not cancelled/lapsed at that date). Outcomes:
- `IN_FORCE_COVERED`: in force, cause of loss is a covered peril.
- `EXCLUSION_WARNING`: in force but an exclusion may apply (e.g. flood under HO-3, rideshare Period 2, wear and tear, vacancy > 60 days). Register the claim and flag for adjuster coverage review; never deny at FNOL.
- `LAPSED_POLICY`: not in force on the loss date. Register as a record-only claim and route to coverage counsel review.

### 1.3 Acknowledgement
Claimants receive an empathetic acknowledgement within 15 minutes of FNOL (24 hours in all cases) with the claim number, next steps, adjuster contact timing and any documents needed. State fair claims practices require acknowledgement within 10–15 days at most.

## 2. Straight-Through Processing (STP)

### 2.1 STP Eligibility Criteria
A claim may be auto-adjudicated only when **all** of the following hold:
1. Coverage status is `IN_FORCE_COVERED`.
2. No injuries reported and no attorney representation.
3. Single-vehicle or no-liability-dispute loss (comprehensive, glass, or collision with clear liability).
4. Estimated loss within STP thresholds: auto physical damage ≤ **$5,000**, glass ≤ **$1,500**, property ≤ **$7,500**.
5. Fraud risk classification is `LOW` (fraud score < 30).
6. Categorization confidence ≥ **0.90**.
7. Policy has been in force for at least **60 days** (or is a renewal).
8. No catastrophe code assigned (CAT claims use the CAT desk workflow).

### 2.2 STP Payment
STP payments are issued for the estimate less the applicable deductible, via direct deposit or to a preferred-network repair shop. STP claims are closed automatically 30 days after payment unless supplemented.

## 3. Complexity and Severity

### 3.1 Complexity Tiers
- **SIMPLE**: single party, no injury, coverage clear, estimate within STP limits.
- **MODERATE**: multiple vehicles with liability to determine, property damage between STP limit and $25,000, or minor injuries treated and released.
- **COMPLEX**: bodily injury with ongoing treatment, attorney representation, disputed coverage, commercial losses, total losses with lienholder disputes, or estimate above $25,000.
- **CATASTROPHIC**: fatality, permanent injury, loss above $250,000, or a declared catastrophe event (CAT code).

### 3.2 Severity Levels (by estimated loss)
- **LOW**: under $5,000
- **MEDIUM**: $5,000 – $24,999
- **HIGH**: $25,000 – $99,999
- **SEVERE**: $100,000 and above

### 3.3 Subrogation Potential
Flag subrogation when another identified party is at fault (rear-ended, ran red light), when a product or contractor caused the loss (appliance fire, plumber error), or when a utility caused the damage.

## 4. Adjuster Assignment

### 4.1 Skill Matching
Assign to an adjuster whose specialties include the claim type (auto physical damage, auto bodily injury, property, liability, commercial, life), who is licensed in the loss state, and whose maximum complexity is at or above the claim's complexity tier.

### 4.2 Workload Balancing
Among qualified adjusters, choose the one with the lowest workload-to-capacity ratio. Adjusters at or above 100% capacity are skipped unless no other qualified adjuster exists, in which case route to the supervisor queue.

### 4.3 Authority Limits
Desk adjusters hold settlement authority up to $25,000; senior adjusters up to $100,000; major case adjusters up to $500,000. Payments above authority require supervisor approval (GOV-AUTH §2.3).

### 4.4 SIU Routing
Claims with fraud classification `HIGH` or `CRITICAL` are assigned an SIU investigator in addition to the handling adjuster, and payment is held.

## 5. Reserving
Initial reserve placeholders: STP-eligible claims reserve at the estimate; other claims reserve at the estimate plus 20% for development; bodily injury claims use a minimum reserve of $15,000 until medical records are received.
