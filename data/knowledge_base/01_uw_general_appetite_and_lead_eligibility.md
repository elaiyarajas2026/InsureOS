---
doc_code: UW-GEN
title: General Underwriting Appetite & Lead Eligibility Rules
category: UNDERWRITING_GUIDELINES
lines_of_business: ALL
version: 2026.2
effective_date: 2026-01-01
---
# General Underwriting Appetite & Lead Eligibility Rules

## 1. Purpose
These rules apply to every line of business before line-specific guidelines (UW-PA, UW-HO, UW-CL) are consulted. They are also the baseline screen used by the Lead Qualification Agent.

## 2. Licensed Jurisdictions

### 2.1 Admitted States
The company writes business only in: Arizona (AZ), California (CA), Colorado (CO), Florida (FL), Georgia (GA), Illinois (IL), North Carolina (NC), New York (NY), Ohio (OH), Pennsylvania (PA), Texas (TX) and Washington (WA). Leads and submissions from any other state are **INELIGIBLE** and must be routed to the partner referral program, not quoted.

### 2.2 Line-Specific State Restrictions
- Homeowners (HO-3) is **not available in California** due to the wildfire capacity moratorium. California property leads may be offered Renters (HO-4) or referred to the partner program.
- Commercial Auto is not available in New York or Florida.
- All other products are available in every admitted state.

## 3. Lead Baseline Eligibility

### 3.1 Contact Validity
A lead must contain at least one valid contact method: a syntactically valid email address or a 10-digit phone number. Leads with neither are `INELIGIBLE` (invalid contact record).

### 3.2 Applicant Age
Personal lines applicants must be at least 18 years old.

### 3.3 Excluded Risks at Lead Stage
Leads are ineligible when the stated interest is an excluded class: commercial classes listed as out of appetite in UW-CL §2.3, vehicles used for livery/for-hire other than rideshare, or dwellings vacant more than 60 days.

### 3.4 Lead Tiering
The qualification score (0-100) combines intent signals (quote started, return visits, time on site), fit (product eligibility, credit, prior coverage), source quality and timing. Tiers:
- **HOT**: score ≥ 75 — assign to a licensed rep within 15 minutes.
- **WARM**: score 50–74 — assign to a licensed rep within 4 business hours.
- **NURTURE**: score < 50 — enroll in automated nurture campaign.
- **INELIGIBLE**: fails §2 or §3.

### 3.5 Source Quality Weights
Referral and existing-customer CRM leads convert at roughly 2x the rate of aggregator leads. Web quote funnel leads that completed a quote start convert at 1.6x. Aggregator leads with no site engagement are typically NURTURE.

### 3.6 Rep Assignment
HOT and WARM leads must be assigned to a sales rep licensed in the lead's state, preferring reps whose specialties include the requested line, with current workload below capacity. Ties are broken by conversion rate.

## 4. Universal Declination Reasons
The following are declined in every line: applicant on an internal SIU watchlist with confirmed fraud, material misrepresentation on a prior application, sanctions-list matches, and risks with unpaid premium owed to the company from a prior policy cancelled for non-payment within 24 months.

## 5. Underwriting Service Levels

### 5.1 SLA Targets
- Personal lines submissions: decision within **2 business days** of receipt.
- Commercial lines submissions: decision within **5 business days**.
- Referrals pending broker information: clock pauses until information is received.

### 5.2 Aging Alerts
Submissions with less than 25% of SLA remaining are flagged `AT_RISK`; past due submissions are flagged `BREACHED` and move to the top of the underwriter queue.

## 6. Decision Types
- **APPROVE**: in appetite, within auto-approval authority.
- **APPROVE_WITH_CONDITIONS**: in appetite subject to stated conditions (inspection, endorsement, deductible).
- **REFER**: requires underwriter judgment or additional information.
- **DECLINE**: out of appetite; requires human sign-off per GOV-AUTH §2.2.
