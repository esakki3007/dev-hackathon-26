# Vision rules VIS-R01 to VIS-R14: what the engine does

This file defines what `engine.py` does for each rule. The rule wording comes from the
`Business_Rules` sheet of `PlanBuild_Vision_Hackathon_Test_Data_Completed.xlsx`. It is stored in
`vision_rules.json`, which `scripts/extract_rules.py` makes from the workbook and stamps with the
workbook SHA-256. SIT guidance and the Model CP table come from the same workbook. When a rule
changes, change the workbook, re-run the script, then update this file and the tests together.

## Conventions

| Item | Definition |
|---|---|
| PASS | The value is correct, or the rule does not apply. A rule that does not apply says `N/A:` in its message. |
| FAIL | A correction is proposed. Every value to change is a field change: system, screen, CP, field, old value, new value, rule, reason, source. |
| WARNING | A person must look. Data is missing, the rule cannot decide, or the rule raised a routing signal (kick out, route to UW, ask the Onboarder). A routing signal makes the rule WARNING even when it also proposes changes. |
| Field names | Changes use the workbook column names, for example `Enroll_From_Date_1`, `Lock_in_Period`, `GR_OPTS_Pos16`. Blank is `null`. |
| Vision CP | A CP with a blank `Model_CP_No`. A Vision Access CP has a `Model_CP_No`. VIS-R02 to R06 apply to Vision CPs only. |
| Dates | Open enrollment dates are compared as MMDD text. |
| Evaluation order | R07, R02, R03, R04, R05, R06, R11, R08, R09, R10, R12, R13, R01, then R14. R11 runs before R08 because R08 reads the schedule R11 sets. Results are reported in rule-number order. |

## Facts the rules use

The facts come from the grounded SourceFacts (see `docs/LLM_EXTRACTION.md`). Python makes these
decisions, never the model:

| Fact | Decision |
|---|---|
| Non-contributory | Employer % for employee **and** for dependents are both 100. Unknown when either is missing. |
| Tied | At least one grounded statement that this case's Vision is sold with or tied to Dental. |
| Payer unknown | Not tied and non-contributory unknown: VIS-R02 to R05 are WARNING. The plan is never treated as contributory by default. |
| Vision network | The network text normalised to VSP, Davis or Avesis. Anything else, or more than one, is unknown. |
| OE dates | MM/DD values get a year: Transfer is in the anniversary year, From is the date within the 12 months before Transfer, To is the first date on or after From. |
| Standard OE dates | From = anniversary minus 1 month, To = anniversary minus 1 day, Transfer = anniversary. |
| Texas employees | The census count of TX or Texas in the work or resident state column. With no usable census, the Case Profile yes/no answer is used and VIS-R10 is WARNING. A conflict between the two is also a VIS-R10 WARNING. |

## Rules

### VIS-R01 Process every CP
Lists the CPs in the Phoenix pre-fill. WARNING when there are none.

### VIS-R02 Non-contributory or tied
Tied or non-contributory: `Enroll_From_Date_1`, `Enroll_To_Date_1` and `Transfer_Date_1` must be
blank. FAIL with one change per filled date. N/A for contributory, untied plans.

### VIS-R03 Standard OE dates
Contributory and untied, and the sold dates are the standard dates: Phoenix must equal them. FAIL
with a change per differing date. N/A when the sold dates are not standard (R04 decides).

### VIS-R04 Non-standard OE dates
Sold dates that are not standard are accepted when From is on or after Transfer minus 2 months
and To is before Transfer, or when Underwriting approval is stated. Accepted dates become the
expected Phoenix values (FAIL with changes where they differ). Otherwise WARNING with the signal
ROUTE_TO_INITIAL_UW and the note "Non-standard open enrollment dates, please review."

### VIS-R05 Lock-in
Tied or non-contributory: `Lock_in_Period` must be 0 and `Enrollment_No_of_Yrs` blank. FAIL with
changes. Contributory and untied: N/A, the pre-filled value stays, and an open item is listed.

### VIS-R06 Low Vision, Washington
Situs WA only: CP `Low_Vision_Ind` and `Low_Vision_Max_Amt` must equal the Sold Quote values.
FAIL with changes. WARNING when the situs is unknown or the Sold Quote values are missing.

### VIS-R07 Buy Up
Buy Up = Y on the Sold Quote or on any CP: WARNING with the signal KICK_OUT. Missing Sold Quote
value, or a CP value that is not Y or N: WARNING.

### VIS-R08 VSPP03 contact lens maximum
For each CP whose schedule is H (after R11): plan type 43 to 88 needs
`Contact_Lens_Elective_Max` = 120 (FAIL with a change). A non-numeric plan type is N/A with an
open item. N/A when no CP has schedule H.

### VIS-R09 VISBEN state check
VISBEN fields that the SIT guidance lists as not required for the situs state must be blank.
FAIL with one change per filled field. WARNING for an unknown state, a missing VISBEN row, or a
SIT field VISBEN does not have.

### VIS-R10 Texas CPs
Texas employees and situs not TX: every non-TX CP needs a TX CP. Each missing one is listed in
`cps_to_create` with CP No = highest CP + 1, the CP it copies, and State = TX (FAIL, open item).
N/A when the situs is TX or there are no Texas employees. WARNING when data is missing.

### VIS-R11 Vision Access
Include Vision Access = No: N/A. Yes: every Vision Access CP must have
`Out_of_Net_Max_Schedule` = H. When the access vendor differs from the Vision network:
no Onboarder reply is WARNING with the signal COLLABORATE_WITH_ONBOARDER; the reply
"Match with Vision" (case and punctuation ignored) sets `Model_CP_No` to the network's model CP,
`State` to the situs and `RGO` to the SIT RGO; any other reply is WARNING with KICK_OUT.

### VIS-R12 Zeus GR ID cards
Dental or Vision on the plan (a blank coverage list counts, because this is a Vision build):
`GR_OPTS_Pos16` H changes to I (FAIL). I is correct. Anything else, or no Zeus row: WARNING.

### VIS-R13 Zeus CS termination
First-of-month waiting period and coverage ending on the last day worked: `CS_DATA_OPTIONS_Pos2`
must be D. No first-of-month waiting period and coverage ending at the end of the month: M. Any
other combination: N/A. Missing inputs or no Zeus row: WARNING.

### VIS-R14 Outcome
The first routing signal in the configured precedence wins. Default (open question Q30):
KICK_OUT_MANUAL, then ROUTE_TO_INITIAL_UW, then COLLABORATE_WITH_ONBOARDER. With no signal the
outcome is BUILD_COMPLETE_READY_FOR_QA, and any WARNING is listed in `outcome_reasons` for a
person. R14 is PASS for BUILD_COMPLETE_READY_FOR_QA and WARNING otherwise. There is no
"undetermined" outcome.

## Tests

`tests/unit/validation/test_engine.py` runs all 25 workbook cases against
`tests/fixtures/golden_expected.json` (outcome, every field change, every TX CP to create), then
edge cases: buy up spellings, Onboarder replies, precedence, unknown payer, tied plans, non-numeric
plan type, blank Zeus coverages, census conflicts and missing data.
