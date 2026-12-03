---
doc_code: CL-SIU
title: SIU Fraud Indicators, Scoring Weights & Referral Guidelines
category: CLAIMS_FRAUD_RULES
lines_of_business: ALL
version: 2026.2
effective_date: 2026-01-01
---
# SIU Fraud Indicators, Scoring Weights & Referral Guidelines

## 1. Principles
Fraud scoring must identify opportunistic and organized fraud while minimizing false positives on legitimate claimants. No single indicator proves fraud; indicators are additive. Protected characteristics (race, religion, national origin, gender, age, disability, zip code as a proxy) must never be used as indicators.

## 2. Claim and Policy Timing Indicators

### 2.1 Loss Soon After Inception (+20)
Loss date within **30 days** of the policy's original inception date (not renewal dates).

### 2.2 Recent Coverage Increase (+15)
Coverage limits increased, coverages added (e.g. comprehensive added, Coverage C increased), or deductible lowered within **60 days** before the loss.

### 2.3 Late Reporting (+10)
Loss reported more than **30 days** after the loss date without a reasonable explanation.

### 2.4 Financial Distress (+10)
Billing account past due or in grace period at the time of loss, or policy cancelled for non-payment and reinstated within 30 days before the loss.

## 3. Narrative, Evidence and Network Indicators

### 3.1 Narrative Inconsistency (+15)
The loss description conflicts with other evidence: damage pattern inconsistent with described impact, weather data shows no storm on the claimed date, timeline changes between statements, or police report contradicts the statement.

### 3.2 Attorney Involvement at FNOL (+10)
Claimant represented by an attorney at first notice on a low-impact collision, or attorney letter received before medical treatment begins.

### 3.3 Watchlist Matches
- Claimant, insured or witness on the SIU watchlist: **+30**.
- Repair shop, clinic, chiropractor or attorney on the watchlist: **+25**.
- VIN or property address on the watchlist (prior total loss, prior theft recovery, NICB alert): **+25**.

### 3.4 Shared Contact Details Across Claims (+15)
The same phone number, email or address appears for unrelated claimants across different claims in the past 36 months.

### 3.5 Provider Ring Concentration (+15)
Three or more claims in 12 months share the same combination of attorney + medical clinic, or the same body shop + tow company, with claimants who are otherwise unrelated.

### 3.6 Frequent Claimant (+10)
Three or more claims by the same insured or claimant within 36 months.

### 3.7 Duplicate Photo Evidence (+25)
Photo hashes or EXIF metadata identical to images submitted on a different claim, or photo capture dates earlier than the reported loss date.

### 3.8 High-Value Theft without Recovery (+10)
Vehicle theft with a vehicle value over $40,000, no keys produced, and no recovery within 14 days, or personal property theft without proof of ownership for items over $5,000.

## 4. Score Bands and Actions
The fraud probability score is the sum of indicator weights, capped at 100.
- **LOW (0–29)**: normal handling; STP eligible if other criteria met.
- **MEDIUM (30–59)**: adjuster review required; no STP; desk-level verification of flagged items.
- **HIGH (60–79)**: automatic payment hold and SIU referral; SIU Investigation Case opened.
- **CRITICAL (80–100)**: payment hold, SIU case, and same-day SIU supervisor notification; consider NICB referral.

## 5. SIU Dossier Contents
An SIU referral dossier contains: claim summary, each triggered indicator with evidence, watchlist hits with source and reason, network graph of shared entities, prior claims of involved parties, recommended investigative steps (recorded statement, EUO, scene inspection, records canvass), and estimated exposure.

## 6. Disposition Feedback Loop
Investigators close each case as `CONFIRMED_FRAUD`, `FALSE_POSITIVE` or `INCONCLUSIVE`. Confirmed fraud adds involved entities to the internal watchlist. False positives are used as negative examples to recalibrate indicator weights quarterly. Payment holds are released immediately on a `FALSE_POSITIVE` disposition.

## 7. Regulatory Reporting
Suspected fraud must be reported to the state fraud bureau within the statutory period (commonly 30–60 days) once SIU has a reasonable belief of fraud. Customer communications must not allege fraud before a disposition.
