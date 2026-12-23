"""The deterministic rule engine: VIS-R01 .. VIS-R14.

Pure functions of (Facts, RulesStore). No I/O, no model calls: the same facts always give the
same report. Rules run in the order of spec section 9 (constants.EVALUATION_ORDER) and are
reported in rule-number order.

  FAIL     a pre-filled value is wrong; the correction is in `changes`
  WARNING  a person is needed (routing, Onboarder question, kick-out, missing fact)
  PASS     correct, or not applicable ("N/A: ...")

A rule that raises a routing signal is WARNING even when it also proposes corrections: the
corrections are still listed, and the case needs a person first."""

from __future__ import annotations

import calendar
import re
from datetime import date, timedelta

from app.validation.constants import (
    CPSPKG,
    DEFAULT_PRECEDENCE,
    EVALUATION_ORDER,
    OPEN_ITEMS,
    OUTCOME_LABELS,
    PHOENIX,
    UW_NOTE,
    VISBEN,
    VSPP01,
    VSPP03,
    ZEUS,
    ZEUS_CS,
    ZEUS_GR,
    Outcome,
)
from app.validation.facts import CP, Facts, blank, mmdd, num
from app.validation.models import (
    SIGNAL_OUTCOME,
    CPCreate,
    Decisions,
    FieldChange,
    OutcomeReason,
    RuleResult,
    RuleStatus,
    Signal,
    ValidationReport,
)
from app.validation.rules_store import RulesStore

_MATCH_REPLY_RE = re.compile(r"^\W*match with vision\W*$", re.IGNORECASE)


def buy_up_value(value: object) -> bool | None:
    """True / False for a recognised Y/N spelling, None when blank or unrecognised."""
    t = str(value or "").strip().lower()
    if t in ("y", "yes", "true"):
        return True
    if t in ("n", "no", "false"):
        return False
    return None


def add_months(d: date, months: int) -> date:
    y, m = divmod(d.year * 12 + d.month - 1 + months, 12)
    m += 1
    return date(y, m, min(d.day, calendar.monthrange(y, m)[1]))


def standard_oe(anniversary: date) -> tuple[str, str, str]:
    """(From, To, Transfer) as MMDD: one month before, the day before, the anniversary."""
    return (
        mmdd(add_months(anniversary, -1)),
        mmdd(anniversary - timedelta(days=1)),
        mmdd(anniversary),
    )


def _same_num(a: object, b: object) -> bool:
    x, y = num(a), num(b)
    if x is not None and y is not None:
        return x == y
    return str(a or "").strip() == str(b or "").strip()


def _v(value: object) -> str | None:
    """Blank -> None, anything else -> its text."""
    return None if blank(value) else str(value).strip()


class _Rule:
    """Collects the outcome of one rule."""

    def __init__(self, store: RulesStore, code: str):
        d = store.rule(code)
        self.code, self.topic = code, d.topic
        self.open_questions = list(d.open_questions)
        self.status = RuleStatus.PASS
        self.messages: list[str] = []
        self.changes: list[FieldChange] = []
        self.creates: list[CPCreate] = []
        self.signals: list[Signal] = []
        self.open_items: list[str] = []
        self.applicable = True

    def note(self, text: str) -> None:
        self.messages.append(text)

    def fail(self, text: str) -> None:
        if self.status is RuleStatus.PASS:
            self.status = RuleStatus.FAIL
        self.messages.append(text)

    def warn(self, text: str) -> None:
        self.status = RuleStatus.WARNING
        self.messages.append(text)

    def route(self, sig: Signal, text: str) -> None:
        self.signals.append(sig)
        self.warn(text)

    def not_applicable(self, text: str) -> None:
        self.applicable = False
        self.messages.append(f"N/A: {text}")

    def open_item(self) -> None:
        if self.code in OPEN_ITEMS and OPEN_ITEMS[self.code] not in self.open_items:
            self.open_items.append(OPEN_ITEMS[self.code])

    def change(
        self,
        cp: CP | None,
        system: str,
        screen: str,
        name: str,
        old: object,
        new: object,
        reason: str,
        src: str | None = None,
    ) -> None:
        self.changes.append(
            FieldChange(
                system=system,
                screen=screen,
                cp_no=cp.cp_no if cp else None,
                field=name,
                old_value=_v(old),
                new_value=_v(new),
                rule_id=self.code,
                reason=reason,
                source=src or (cp.source if cp else None),
            )
        )

    def result(self) -> RuleResult:
        return RuleResult(
            rule_id=self.code,
            topic=self.topic,
            result=self.status,
            message=" ".join(self.messages) or "Rule met.",
            applicable=self.applicable,
            changes=self.changes,
            cps_to_create=self.creates,
            signals=self.signals,
            open_questions=self.open_questions,
            open_items=self.open_items,
        )


class Engine:
    def __init__(self, facts: Facts, store: RulesStore):
        self.f, self.store = facts, store
        self.schedule_after_r11: dict[str, str] = {}  # cp_no -> schedule VIS-R11 asks for

    # ----- helpers -----

    def _vision_cps(self) -> list[CP]:
        return [c for c in self.f.cps if not c.is_vision_access]

    def _schedule(self, cp: CP) -> str:
        return self.schedule_after_r11.get(cp.cp_no, cp.oon_schedule)

    def _payer_unknown(self, r: _Rule) -> bool:
        if self.f.non_contributory is None and not self.f.tied:
            r.warn(
                "Cannot decide: who pays for Vision (employer % for employee / dependents) is unknown."
            )
            return True
        return False

    def _why_exempt(self) -> str | None:
        if self.f.tied:
            return "Tied: " + (
                self.f.tied_evidence[0] if self.f.tied_evidence else "Vision is sold with Dental"
            )
        if self.f.non_contributory:
            return "Non-contributory: employer pays 100% for employee and dependents"
        return None

    # ----- the rules -----

    def r01(self) -> _Rule:
        r = _Rule(self.store, "VIS-R01")
        if not self.f.cps:
            r.warn("No CP was found in the Phoenix pre-fill for this case.")
        else:
            nos = ", ".join(c.cp_no for c in self.f.cps)
            r.note(f"{len(self.f.cps)} CP(s) evaluated ({nos}).")
        return r

    def r02(self) -> _Rule:
        r = _Rule(self.store, "VIS-R02")
        if self._payer_unknown(r):
            return r
        why = self._why_exempt()
        if why is None:
            r.not_applicable("contributory and not tied to Dental.")
            return r
        for cp in self._vision_cps():
            for name, val in (
                ("Enroll_From_Date_1", cp.enroll_from),
                ("Enroll_To_Date_1", cp.enroll_to),
                ("Transfer_Date_1", cp.transfer),
            ):
                if not blank(val):
                    r.change(cp, PHOENIX, VSPP01, name, val, None, why)
        if r.changes:
            r.fail(
                f"{why}: open enrollment dates must be blank; {len(r.changes)} value(s) to clear."
            )
        else:
            r.note(f"{why}: open enrollment dates are blank as required.")
        return r

    def _dob_dates(self) -> tuple[str, str, str] | None:
        f = self.f
        if f.dob_from and f.dob_to and f.dob_transfer:
            return mmdd(f.dob_from), mmdd(f.dob_to), mmdd(f.dob_transfer)
        return None

    def _compare_oe(self, r: _Rule, expected: tuple[str, str, str], basis: str) -> None:
        for cp in self._vision_cps():
            for name, cur, exp in zip(
                ("Enroll_From_Date_1", "Enroll_To_Date_1", "Transfer_Date_1"),
                (cp.enroll_from, cp.enroll_to, cp.transfer),
                expected,
                strict=True,
            ):
                if mmdd(cur) != exp:
                    r.change(cp, PHOENIX, VSPP01, name, cur, exp, f"Open enrollment: {basis} dates")
        if r.changes:
            r.fail(
                f"Open enrollment dates differ from the {basis} dates ({'/'.join(expected)}); "
                f"{len(r.changes)} value(s) to correct."
            )
        else:
            r.note(f"Open enrollment dates match the {basis} dates ({'/'.join(expected)}).")

    def _is_standard(self) -> bool | None:
        dob, f = self._dob_dates(), self.f
        if dob is None or f.anniversary is None:
            return None
        return dob == standard_oe(f.anniversary)

    def _oe_rule(self, code: str) -> _Rule | None:
        r = _Rule(self.store, code)
        if self._payer_unknown(r):
            return r
        if self._why_exempt():
            r.not_applicable(
                "tied or non-contributory plans have no open enrollment dates (VIS-R02)."
            )
            return r
        return None

    def r03(self) -> _Rule:
        early = self._oe_rule("VIS-R03")
        if early:
            return early
        r = _Rule(self.store, "VIS-R03")
        std = self._is_standard()
        if std is None:
            r.warn("Cannot decide: open enrollment dates or the anniversary date are missing.")
        elif not std:
            r.not_applicable(
                "the sold open enrollment dates are not the standard dates; VIS-R04 decides."
            )
        else:
            self._compare_oe(r, standard_oe(self.f.anniversary), "standard")  # type: ignore[arg-type]
        return r

    def r04(self) -> _Rule:
        early = self._oe_rule("VIS-R04")
        if early:
            return early
        r = _Rule(self.store, "VIS-R04")
        std = self._is_standard()
        if std is None:
            r.warn("Cannot decide: open enrollment dates or the anniversary date are missing.")
            return r
        if std:
            r.not_applicable("the sold dates are the standard dates (VIS-R03).")
            return r
        f = self.f
        if not (f.dob_from and f.dob_to and f.dob_transfer):  # guaranteed by _is_standard
            r.warn("Cannot decide: open enrollment dates are missing.")
            return r
        in_window = f.dob_from >= add_months(f.dob_transfer, -2) and f.dob_to < f.dob_transfer
        dob = self._dob_dates()
        if in_window:
            self._compare_oe(r, dob, "sold (within 2 months before the transfer date)")  # type: ignore[arg-type]
        elif f.uw_approved:
            self._compare_oe(r, dob, "sold (approved by Underwriting)")  # type: ignore[arg-type]
        else:
            r.route(
                Signal.ROUTE_INITIAL_UW,
                f"Sold dates {f.dob_from:%m/%d}-{f.dob_to:%m/%d} are outside the 2 months before "
                f'transfer {f.dob_transfer:%m/%d} and no Underwriting approval was found. "{UW_NOTE}"',
            )
        return r

    def r05(self) -> _Rule:
        r = _Rule(self.store, "VIS-R05")
        if self._payer_unknown(r):
            return r
        why = self._why_exempt()
        if why is None:
            r.not_applicable("contributory and not tied; the pre-filled lock-in is left as is.")
            r.open_item()
            return r
        for cp in self._vision_cps():
            if not _same_num(cp.lock_in, "0"):
                r.change(cp, PHOENIX, VSPP01, "Lock_in_Period", cp.lock_in, "0", why)
            if not blank(cp.years):
                r.change(cp, PHOENIX, VSPP01, "Enrollment_No_of_Yrs", cp.years, None, why)
        if r.changes:
            r.fail(
                f"{why}: Lock-in must be 0 and Enrollment # of Yrs blank; {len(r.changes)} value(s) to correct."
            )
        else:
            r.note("Lock-in is 0 and Enrollment # of Yrs is blank as required.")
        return r

    def r06(self) -> _Rule:
        r = _Rule(self.store, "VIS-R06")
        f = self.f
        if f.situs is None:
            r.warn("Situs state is unknown.")
            return r
        if f.situs != "WA":
            r.not_applicable(f"situs is {f.situs}, not WA.")
            return r
        if f.low_vision_ind is None:
            r.warn("Situs is WA but the Sold Quote Low Vision values are missing.")
            return r
        why = f"WA plan: Low Vision from the Sold Quote ({f.low_vision_ind}/{f.low_vision_max or '-'})"
        for cp in self._vision_cps():
            if (cp.low_vision_ind or "").upper() != f.low_vision_ind.upper():
                r.change(
                    cp, PHOENIX, VSPP01, "Low_Vision_Ind", cp.low_vision_ind, f.low_vision_ind, why
                )
            if f.low_vision_max is not None and not _same_num(cp.low_vision_max, f.low_vision_max):
                r.change(
                    cp,
                    PHOENIX,
                    VSPP01,
                    "Low_Vision_Max_Amt",
                    cp.low_vision_max,
                    f.low_vision_max,
                    why,
                )
        if r.changes:
            r.fail(f"{why}; {len(r.changes)} value(s) differ.")
        else:
            r.note("WA plan: Low Vision values match the Sold Quote.")
        return r

    def r07(self) -> _Rule:
        r = _Rule(self.store, "VIS-R07")
        flagged = [c.cp_no for c in self.f.cps if buy_up_value(c.buy_up) is True]
        unknown = [
            c.cp_no for c in self.f.cps if not blank(c.buy_up) and buy_up_value(c.buy_up) is None
        ]
        if self.f.buy_up is True or flagged:
            where = ("Sold Quote" if self.f.buy_up else "") + (
                (" and " if self.f.buy_up else "") + f"CP {', '.join(flagged)}" if flagged else ""
            )
            r.route(
                Signal.KICK_OUT,
                f"Buy Up = Y ({where}). Not automated: kick out for manual handling.",
            )
        elif self.f.buy_up is None:
            r.warn("The Sold Quote Buy Up value is missing.")
        elif unknown:
            r.warn(f"Buy Up value on CP {', '.join(unknown)} is not Y or N.")
        else:
            r.note("Buy Up is N.")
        return r

    def r08(self) -> _Rule:
        r = _Rule(self.store, "VIS-R08")
        checked = 0
        for cp in self.f.cps:
            if self._schedule(cp) != "H":
                continue
            checked += 1
            pt = num(cp.plan_type)
            if pt is None:
                r.note(f"CP {cp.cp_no}: plan type '{cp.plan_type}' is not numeric; not applicable.")
                r.open_item()
            elif 43 <= pt <= 88 and not _same_num(cp.contact_lens_max, "120"):
                r.change(
                    cp, PHOENIX, VSPP03, "Contact_Lens_Elective_Max", cp.contact_lens_max, "120",
                    f"Schedule H and plan type {cp.plan_type} (43-88)",
                )  # fmt: skip
        if r.changes:
            r.fail(
                f"Schedule H with plan type 43-88 needs Contact Lens Elective Max = 120; {len(r.changes)} value(s) to correct."
            )
        elif checked == 0:
            r.not_applicable("no CP has Out-of-Net Max Schedule H.")
        else:
            r.note("Contact lens maximum is correct for every CP with schedule H.")
        return r

    def r09(self) -> _Rule:
        r = _Rule(self.store, "VIS-R09")
        situs = self.f.situs
        sit = self.store.sit.get(situs or "")
        if sit is None:
            r.warn(f"No SIT guidance for situs state '{situs}'.")
            return r
        for cp in self.f.cps:
            if not cp.visben:
                r.warn(f"CP {cp.cp_no}: no VISBEN row found.")
                continue
            for name in sit.blank_fields:
                key = next((k for k in cp.visben if k.lower() == name.lower()), None)
                if key is None:
                    r.warn(
                        f"CP {cp.cp_no}: VISBEN has no field '{name}' named in the SIT guidance."
                    )
                elif not blank(cp.visben[key]):
                    r.change(
                        cp, PHOENIX, VISBEN, key, cp.visben[key], None,
                        f"Not required for situs {situs} (SIT guidance)", cp.visben_source,
                    )  # fmt: skip
        if r.changes:
            r.fail(
                f"VISBEN fields not required for {situs} must be blank; {len(r.changes)} field(s) to clear."
            )
        elif r.status is RuleStatus.PASS:
            r.note(f"VISBEN fields not required for {situs} are blank.")
        return r

    def r10(self) -> _Rule:
        r = _Rule(self.store, "VIS-R10")
        f = self.f
        for note in f.texas_notes:
            r.warn(note)
        if f.situs is None or f.texas_employees is None:
            r.warn("Cannot decide: situs state or the Texas employee count is missing.")
            return r
        if f.situs == "TX":
            r.not_applicable("situs is TX; no extra TX CP is needed.")
            return r
        if f.texas_employees == 0:
            r.not_applicable("there are no Texas employees.")
            return r
        base = [c for c in f.cps if c.state != "TX"]
        have = [c for c in f.cps if c.state == "TX"]
        missing = base[len(have) :]
        last = max((int(c.cp_no) for c in f.cps if c.cp_no.isdigit()), default=0)
        for i, ref in enumerate(missing, start=1):
            r.creates.append(CPCreate(cp_no=f"{last + i:02d}", copy_from_cp=ref.cp_no, state="TX"))
        if missing:
            r.fail(
                f"Texas employees present and situs is {f.situs}: {len(missing)} TX CP(s) to create."
            )
            r.open_item()
        else:
            r.note("A TX CP already exists for every CP.")
        return r

    def r11(self) -> _Rule:
        r = _Rule(self.store, "VIS-R11")
        f = self.f
        if f.include_access is None:
            r.warn("Include Vision Access is missing.")
            return r
        if not f.include_access:
            r.not_applicable("Include Vision Access = No.")
            return r
        access = [c for c in f.cps if c.is_vision_access]
        if not access:
            r.warn("Include Vision Access = Yes but no Vision Access CP exists in the pre-fill.")
            return r
        for cp in access:
            self.schedule_after_r11[cp.cp_no] = "H"
            if cp.oon_schedule != "H":
                r.change(
                    cp,
                    PHOENIX,
                    VSPP01,
                    "Out_of_Net_Max_Schedule",
                    cp.oon_schedule,
                    "H",
                    "Vision Access CP schedule must be H",
                )
        vendor, network = f.access_vendor, f.vision_network
        if blank(vendor) or blank(network):
            r.warn("The Vision Access vendor or the Vision network is missing.")
        elif vendor.lower() == network.lower():  # type: ignore[union-attr]
            r.note(f"Vision Access vendor {vendor} matches the Vision network.")
        else:
            reply = (f.onboarder_response or "").strip()
            msg = f"Vision coverage has {network} network and Vision Access has {vendor} network."
            if not reply:
                r.route(Signal.COLLABORATE_ONBOARDER, f"{msg} Ask the Onboarder; no reply yet.")
            elif not _MATCH_REPLY_RE.match(reply):
                r.route(
                    Signal.KICK_OUT,
                    f"{msg} Onboarder replied '{reply}', not 'Match with Vision': kick out.",
                )
            else:
                model = self.store.model_cp_for_vendor(network)  # type: ignore[arg-type]
                sit = self.store.sit.get(f.situs or "")
                why = "Onboarder replied 'Match with Vision'"
                for cp in access:
                    if model and cp.model_cp_no != model:
                        r.change(cp, PHOENIX, CPSPKG, "Model_CP_No", cp.model_cp_no, model, why)
                    if f.situs and cp.state != f.situs:
                        r.change(cp, PHOENIX, CPSPKG, "State", cp.state, f.situs, why)
                    if sit and cp.rgo != sit.rgo:
                        r.change(cp, PHOENIX, CPSPKG, "RGO", cp.rgo, sit.rgo, why)
                r.note(f"{msg} {why}.")
        if r.changes:
            r.fail(f"{len(r.changes)} Vision Access CP value(s) to correct.")
        return r

    def r12(self) -> _Rule:
        r = _Rule(self.store, "VIS-R12")
        f = self.f
        if f.zeus_source is None:
            r.warn("No Zeus pre-fill row found for this case.")
            return r
        cov = (f.zeus_coverages or "").lower()
        # This is a Vision build, so Vision is on the plan even when the Zeus list is blank.
        if cov.strip() and "dental" not in cov and "vision" not in cov:
            r.not_applicable("neither Dental nor Vision is on the plan.")
            return r
        r.open_item()
        cur = (f.zeus_gr_pos16 or "").strip().upper()
        if cur == "H":
            r.change(
                None,
                ZEUS,
                ZEUS_GR,
                "GR_OPTS_Pos16",
                "H",
                "I",
                "Dental or Vision on plan: release ID cards",
                f.zeus_source,
            )
            r.fail("GR OPTS position 16 is H; it must be I.")
        elif cur == "I":
            r.note("GR OPTS position 16 is already I.")
        else:
            r.warn(f"GR OPTS position 16 is '{cur or 'blank'}': expected H (change to I) or I.")
        return r

    def r13(self) -> _Rule:
        r = _Rule(self.store, "VIS-R13")
        f = self.f
        if f.zeus_source is None:
            r.warn("No Zeus pre-fill row found for this case.")
            return r
        expected = None
        if f.fom_waiting is True and f.coverage_end == "LAST_DAY_WORKED":
            expected = "D"
        elif f.fom_waiting is False and f.coverage_end == "END_OF_MONTH":
            expected = "M"
        if expected is None:
            if f.fom_waiting is None or f.coverage_end is None:
                r.warn("First-of-month waiting period or Vision coverage end is missing.")
            else:
                r.not_applicable("no change is called for by this waiting period / coverage end.")
            return r
        r.open_item()
        cur = (f.zeus_cs_pos2 or "").strip().upper()
        if cur != expected:
            why = ("First-of-month waiting period and last day worked" if expected == "D"
                   else "No first-of-month waiting period and end of month")  # fmt: skip
            r.change(
                None,
                ZEUS,
                ZEUS_CS,
                "CS_DATA_OPTIONS_Pos2",
                cur or None,
                expected,
                why,
                f.zeus_source,
            )
            r.fail(f"CS DATA OPTIONS position 2 must be {expected}; it is '{cur or 'blank'}'.")
        else:
            r.note(f"CS DATA OPTIONS position 2 is already {expected}.")
        return r


def decide_outcome(
    rules: list[RuleResult], precedence: tuple[Outcome, ...] = DEFAULT_PRECEDENCE
) -> tuple[Outcome, list[OutcomeReason]]:
    raised = {SIGNAL_OUTCOME[s]: r for r in rules for s in r.signals}
    for outcome in precedence:
        if outcome in raised:
            r = raised[outcome]
            return outcome, [OutcomeReason(rule_id=r.rule_id, message=r.message)]
    reasons = [
        OutcomeReason(rule_id=r.rule_id, message=f"Needs a person: {r.message}")
        for r in rules
        if r.result is RuleStatus.WARNING
    ]
    return Outcome.BUILD_COMPLETE_READY_FOR_QA, reasons or [
        OutcomeReason(
            rule_id="VIS-R14", message="All values validated or corrected; no open questions."
        )
    ]


def run_rules(
    facts: Facts, store: RulesStore, precedence: tuple[Outcome, ...] = DEFAULT_PRECEDENCE
) -> ValidationReport:
    eng = Engine(facts, store)
    done = {code: getattr(eng, "r" + code[-2:])().result() for code in EVALUATION_ORDER}
    rules = [done[f"VIS-R{n:02d}"] for n in range(1, 14)]
    outcome, reasons = decide_outcome(rules, precedence)
    label = OUTCOME_LABELS[outcome]
    rules.append(
        RuleResult(
            rule_id="VIS-R14",
            topic=store.rule("VIS-R14").topic,
            result=RuleStatus.PASS
            if outcome is Outcome.BUILD_COMPLETE_READY_FOR_QA
            else RuleStatus.WARNING,
            message=f"Outcome: {label}. " + " ".join(r.message for r in reasons),
            open_questions=list(store.rule("VIS-R14").open_questions),
        )
    )
    passed = sum(r.result is RuleStatus.PASS for r in rules)
    failed = sum(r.result is RuleStatus.FAIL for r in rules)
    onboarder = next((r for r in rules if Signal.COLLABORATE_ONBOARDER in r.signals), None)
    return ValidationReport(
        case_id=facts.case_id,
        plan_number=facts.plan_number,
        planholder=facts.planholder,
        rules_version=store.version,
        reference_origin=store.origin,
        rules=rules,
        total_rules=len(rules),
        passed=passed,
        failed=failed,
        warnings=len(rules) - passed - failed,
        outcome=outcome,
        outcome_label=label,
        outcome_reasons=reasons,
        routing_note=UW_NOTE if outcome is Outcome.ROUTE_TO_INITIAL_UW else None,
        onboarder_question=(
            onboarder.message.split(" Ask the Onboarder")[0]
            if onboarder and outcome is Outcome.COLLABORATE_WITH_ONBOARDER
            else None
        ),
        decisions=Decisions(
            non_contributory=facts.non_contributory,
            tied=facts.tied,
            situs_state=facts.situs,
            texas_employees=facts.texas_employees,
        ),
        field_changes=[c for r in rules for c in r.changes],
        cps_to_create=[c for r in rules for c in r.cps_to_create],
        open_items=[i for r in rules for i in r.open_items],
    )
