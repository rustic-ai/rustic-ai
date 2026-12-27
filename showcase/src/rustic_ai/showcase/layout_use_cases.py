"""Five use cases played as layout messages, for checking how a chat shows them.

The agent is scripted: it holds no state and calls no model. A chat message that names a use case
starts it, and an answer to one of its parts sends what that answer leads to in the script, whatever
values were submitted. The content is demonstration data.

    linamar     one screen with a form that reruns the result, a draft and a review question
    bombardier  four tabs with nested columns and sections, and two approvals
    security    a staged review: a first choice, then the comparison, then a rerun
    cooling     a rehearsal shown as it runs, then a result that keeps the finished chart
    pump        two live charts, then an alarm with a table and a question
"""

from typing import Any, Callable, Dict, List, Optional, Tuple, Union

from rustic_ai.core.guild import Agent, agent
from rustic_ai.core.guild.agent import ProcessContext
from rustic_ai.core.messaging import MessageConstants
from rustic_ai.core.messaging.core import JsonDict
from rustic_ai.core.ui_protocol.types import (
    LAYOUT_WIRE_FORMAT,
    DataFormat,
    FormFormat,
    FormSchema,
    KeptPart,
    LayoutFormat,
    LayoutPart,
    LayoutPartUpdate,
    MarkdownFormat,
    MermaidFormat,
    QuestionFormat,
    TableFormat,
    TextFormat,
    UpdateType,
    VegaLiteFormat,
)

Part = Union[LayoutPart, KeptPart]
Wire = Dict[str, object]

PUMP_READINGS = 40
PUMP_WINDOW = 20
COOLING_BATCHES = 12
COOLING_TABLE_ROWS = 10


def P(part_id: str, content: DataFormat, label: Optional[str] = None, open: Optional[bool] = None) -> LayoutPart:
    return LayoutPart.of(part_id, content, label=label, open=open)


def keep(*ids: str) -> List[Part]:
    return [KeptPart(id=i) for i in ids]


def md(text: str, title: Optional[str] = None) -> MarkdownFormat:
    return MarkdownFormat(text=text, title=title)


def figure(part_id: str, label: str, value: str) -> LayoutPart:
    # The text component shows its title larger than its text, so the number goes in the title.
    return P(part_id, TextFormat(title=value, text=label))


def table(title: str, heads: List[str], rows: List[list]) -> TableFormat:
    keys = [h.lower().replace(" ", "_") for h in heads]
    return TableFormat.model_validate(
        {
            "title": title,
            "headers": [{"dataKey": k, "label": h} for k, h in zip(keys, heads)],
            "data": [dict(zip(keys, r)) for r in rows],
        }
    )


def form(title: str, props: dict, required: Tuple[str, ...] = ()) -> FormFormat:
    return FormFormat(title=title, schema=FormSchema(properties=props, required=list(required)))


def layout(layout_id: str, title: str, arrangement: str, parts: List[Part], replace: bool = False, **kw) -> Wire:
    return LayoutFormat(
        update_id=layout_id,
        update_type=UpdateType.REPLACE if replace else None,
        title=title,
        arrangement=arrangement,
        parts=parts,
        **kw,
    ).to_wire()


def update(layout_id: str, part_id: str, content: DataFormat, how: UpdateType = UpdateType.REPLACE) -> Wire:
    return LayoutPartUpdate.of(layout_id, part_id, content, how).to_wire()


# ---------------------------------------------------------------------------------------------
# Linamar: one screen with controls that stay live
# ---------------------------------------------------------------------------------------------
LINAMAR = "linamar-drill-s1"
LINAMAR_TITLE = "Linamar · gear transfer"
CASES = ["Base releases", "Restart only", "Pull-in only", "Overlap", "No transfer"]
PLAYS = ["Wait", "Grind only", "Heat only", "Both options"]


def linamar_controls(play: str, grinder: bool) -> FormFormat:
    return form(
        "Change the case",
        {
            "case": {"type": "string", "title": "Revealed case", "enum": CASES, "default": "Overlap"},
            "play": {"type": "string", "title": "Reservation", "enum": PLAYS, "default": play},
            "outlook": {
                "type": "string",
                "title": "Outlook",
                "enum": ["Initial weights", "Supplier stabilizes"],
                "default": "Initial weights",
            },
            "grinder_approved": {"type": "boolean", "title": "Alternate grinder approved", "default": grinder},
            "request": {"type": "integer", "title": "Gears requested each week", "default": 10000},
            "minimum": {"type": "integer", "title": "Buyer's minimum each week", "default": 6000},
            "price": {"type": "number", "title": "Contribution per part, C$", "default": 14},
        },
        required=("case", "play"),
    )


def linamar_compare(initial: List[float], revised: Optional[List[float]] = None) -> VegaLiteFormat:
    plays = ["Wait", "Grinding", "Heat treatment", "Both"]
    values = [{"play": p, "weights": "Initial", "net": v} for p, v in zip(plays, initial)]
    if revised:
        values += [{"play": p, "weights": "After the signal", "net": v} for p, v in zip(plays, revised)]
    return VegaLiteFormat(
        title="Mean net contribution, C$ thousands",
        alt="Bars comparing the four reservations",
        spec={
            "width": "container",
            "data": {"values": values},
            "mark": "bar",
            "encoding": {
                "y": {"field": "play", "type": "nominal", "title": None},
                "x": {"field": "net", "type": "quantitative", "title": None},
                "yOffset": {"field": "weights"},
                "color": {"field": "weights", "type": "nominal", "title": None},
            },
        },
    )


def linamar_horizon() -> VegaLiteFormat:
    return VegaLiteFormat(
        title="Decision horizon",
        alt="Weeks 0 to 6 in four lanes: commitments, possible events, consequences and options",
        spec={
            "width": "container",
            "data": {
                "values": [
                    {"lane": "Options", "item": "Pay for capacity", "from": 0, "to": 1},
                    {"lane": "Commitments", "item": "Firm schedule and transfer revealed", "from": 1, "to": 2},
                    {"lane": "Commitments", "item": "One constant weekly lot", "from": 2, "to": 6},
                    {"lane": "Possible events", "item": "Restart adds 4,000 ICE (45%)", "from": 3, "to": 6},
                    {"lane": "Possible events", "item": "Pull-in adds 4,000 eAxle (45%)", "from": 4, "to": 6},
                    {"lane": "Consequences", "item": "Overlap: 280 of 320 grinder hours used", "from": 4, "to": 6},
                ]
            },
            "mark": "bar",
            "encoding": {
                "y": {"field": "lane", "type": "nominal", "title": None},
                "x": {"field": "from", "type": "quantitative", "title": "Week"},
                "x2": {"field": "to"},
                "color": {"field": "lane", "type": "nominal", "legend": None},
                "tooltip": {"field": "item"},
            },
        },
    )


def linamar_results(rev: int, outcome: str, quote: str, net: str, shipped: str, ledger: List[list]) -> List[Part]:
    """The parts that must change together when the case is rerun."""
    return [
        P("outcome", md(outcome, title=f"Result, revision {rev}")),
        LayoutPart.layout(
            "figures",
            "columns",
            [
                figure("quote", "Quote each week", quote),
                figure("net", "Net contribution", net),
                figure("shipped", "Existing parts shipped", shipped),
            ],
        ),
        P(
            "capacity",
            table(
                "Capacity by week",
                ["Week", "Grinder hours used", "Heat lots used", "Transfer gears that fit"],
                ledger,
            ),
        ),
    ]


def linamar_start() -> List[Wire]:
    goal = md(
        "**Goal:** earn incremental contribution while shipping every existing customer release.\n\n"
        "An automaker wants 10,000 gears a week. Our existing customers might need the same machines. "
        "As of week 0 · demonstration assumptions.",
        title="Can we win the transfer without missing a release?",
    )
    wait = linamar_results(
        1,
        "A conventional program restarts in week 3. The eAxle launch doubles in week 4. "
        "Only 4,000 extra gears fit in each peak week. The buyer requires at least 6,000. **Decline the order.**",
        "0",
        "C$0",
        "84,000",
        [
            ["W2", "200 of 320", "16 of 28", "10,000"],
            ["W3", "240 of 320", "20 of 28", "8,000"],
            ["W4", "280 of 320", "24 of 28", "4,000"],
            ["W5", "280 of 320", "24 of 28", "4,000"],
        ],
    )
    compare_table = table(
        "By revealed case",
        ["Revealed in week 1", "Prior", "Wait, net C$", "Both, net C$"],
        [
            ["Base releases", "25%", "560,000", "510,000"],
            ["Restart only", "20%", "448,000", "498,000"],
            ["Pull-in only", "20%", "448,000", "490,000"],
            ["Overlap", "25%", "0", "446,000"],
            ["No transfer", "10%", "0", "-50,000"],
            ["Average", "100%", "319,200", "431,600"],
        ],
    )
    compare = LayoutPart.layout(
        "compare",
        "columns",
        [P("compare-chart", linamar_compare([319.2, 287.2, 321.2, 431.6])), P("compare-table", compare_table)],
        widths=[1, 1],
        title="Compare plays",
    )
    return [
        layout(
            LINAMAR,
            LINAMAR_TITLE,
            "stack",
            [
                P("goal", goal),
                P("controls-1", linamar_controls("Wait", True)),
                *wait,
                P("horizon", linamar_horizon()),
                compare,
                P("draft", md("No draft. Waiting sends nothing for review.", title="Handoff")),
            ],
        )
    ]


def linamar_rerun() -> List[Wire]:
    both = linamar_results(
        2,
        "The C$50,000 reservation unlocks a 10,000 per week quote. All 84,000 existing parts still ship. "
        "40,000 × C$14 less C$50,000 in fees and C$64,000 in extra processing leaves **C$446,000** in this case.",
        "10,000",
        "C$446,000",
        "84,000",
        [
            ["W2", "300 of 380", "26 of 34", "10,000"],
            ["W3", "340 of 380", "30 of 34", "10,000"],
            ["W4", "380 of 380", "34 of 34", "10,000"],
            ["W5", "380 of 380", "34 of 34", "10,000"],
        ],
    )
    review = QuestionFormat(
        title="Send this draft for review?",
        description="A review click creates a draft receipt. It sends nothing to the customer.",
        options=["Send for review", "Hold"],
    )
    return [
        update(LINAMAR, "outcome", md("Rerunning 1 case…", title="Result, revision 1")),
        layout(
            LINAMAR,
            LINAMAR_TITLE,
            "stack",
            [
                *keep("goal"),
                P("controls-2", linamar_controls("Both options", True)),
                *both,
                *keep("horizon", "compare"),
                P(
                    "draft",
                    md(
                        "Quote 10,000 a week at C$14. Needs: alternate grinder approved.",
                        title="Handoff · draft for revision 2",
                    ),
                ),
                P("review-r2", review),
            ],
            replace=True,
        ),
    ]


def linamar_void() -> List[Wire]:
    void = linamar_results(
        3,
        "Without the alternate grinder the extra hours are not qualified. **The draft is void.** "
        "The original capacity has priority. Find a qualified route or decline.",
        "0",
        "C$0",
        "84,000",
        [["W4", "280 of 320", "24 of 28", "4,000"]],
    )
    return [
        layout(
            LINAMAR,
            LINAMAR_TITLE,
            "stack",
            [
                *keep("goal"),
                P("controls-3", linamar_controls("Both options", False)),
                *void,
                *keep("horizon", "compare"),
                P(
                    "draft",
                    md(
                        "**Void.** Alternate grinder approved was cleared after this draft was sent for review "
                        "at revision 2.",
                        title="Handoff · draft for revision 2",
                    ),
                ),
            ],
            replace=True,
        )
    ]


def linamar_outlook() -> List[Wire]:
    revised = table(
        "By revealed case",
        ["Revealed in week 1", "Prior", "Revised", "Wait, net C$", "Both, net C$"],
        [["No transfer", "10%", "83.33%", "0", "-50,000"], ["Average", "100%", "100%", "59,111", "39,185"]],
    )
    return [
        update(LINAMAR, "compare-chart", linamar_compare([319.2, 287.2, 321.2, 431.6], [59.1, 27.1, 44.8, 39.2])),
        update(LINAMAR, "compare-table", revised),
    ]


# ---------------------------------------------------------------------------------------------
# Bombardier: the surfaces as tabs, with an approval inbox
# ---------------------------------------------------------------------------------------------
BOMBARDIER = "bombardier-drill-s1"
BOMBARDIER_TITLE = "Bombardier · Global 7500 visit"


def bombardier_approval(key: str, title: str, scope: str, fallback: str) -> LayoutPart:
    return LayoutPart.layout(
        f"approval-{key}",
        "stack",
        [
            P(
                f"approval-{key}-terms",
                md(f"**Scope:** {scope}\n\n**Expires:** day 3 · Jan 15\n\n**If refused:** {fallback}"),
            ),
            P(f"approval-{key}-r1", QuestionFormat(title="Review", options=["Approve the draft", "Refuse"])),
        ],
        label=title,
        open=(key == "swap"),
    )


def bombardier_start() -> List[Wire]:
    horizon = table(
        "Decision horizon",
        ["When", "Lane", "What", "Last safe action"],
        [
            ["Day 3 · Jan 15", "Options", "Holds expire", "Decide what to hold"],
            [
                "Day 5 · Jan 17",
                "Possible events",
                "Customs filing at 01:00, inside the 00:15–03:15 maintenance window",
                "File before the 02:00 broker cutoff",
            ],
            ["Day 8 · Jan 20", "Commitments", "First ten-day paint window, bay 1", "Start the Challenger with consent"],
            ["Day 18 · Jan 30", "Commitments", "Second paint window", "Start the Global after the kit arrives"],
            ["Day 30 · Feb 11", "Commitments", "Both aircraft due", ""],
        ],
    )
    bays = VegaLiteFormat(
        title="Bay 1, with both options",
        alt="The Challenger paints from day 8 to 18, the Global from day 18 to 28",
        spec={
            "width": "container",
            "data": {
                "values": [
                    {"aircraft": "Challenger 3500", "from": 8, "to": 18},
                    {"aircraft": "Global 7500", "from": 18, "to": 28},
                ]
            },
            "mark": "bar",
            "encoding": {
                "y": {"field": "aircraft", "type": "nominal", "title": None},
                "x": {"field": "from", "type": "quantitative", "title": "Day"},
                "x2": {"field": "to"},
            },
        },
    )
    hold = QuestionFormat(
        title="What do we hold by day 3?",
        description="The supplier confirms the readiness date on day 5, after these options close.",
        options=["Wait", "Backup kit · US$18,000", "Slot swap · US$12,000", "Both options · US$30,000"],
    )
    decision = LayoutPart.layout(
        "decision",
        "stack",
        [
            P(
                "goal",
                md(
                    "**Goal:** meet both handback dates, complete the original scope in one visit and protect "
                    "the other bay.\n\nAs of day 3 · demonstration assumptions."
                ),
            ),
            P("hold-1", hold),
            LayoutPart.layout("horizon-row", "columns", [P("horizon", horizon), P("bays", bays)], widths=[3, 2]),
        ],
        label="Decision",
    )
    chart = VegaLiteFormat(
        title="Mean incremental cost, US$ thousands",
        alt="Bars comparing the four holds",
        spec={
            "width": "container",
            "data": {
                "values": [
                    {"play": "Wait", "cost": 62.5},
                    {"play": "Slot swap", "cost": 38.8},
                    {"play": "Backup kit", "cost": 54.2},
                    {"play": "Both", "cost": 45.4},
                ]
            },
            "mark": "bar",
            "encoding": {"y": {"field": "play", "type": "nominal"}, "x": {"field": "cost", "type": "quantitative"}},
        },
    )
    by_case = table(
        "By readiness",
        ["Ready without help", "Prior", "Slot swap only", "Both options"],
        [
            ["D8", "50%", "US$12,000", "US$30,000"],
            ["D14", "30%", "US$18,000", "US$36,000"],
            ["D22", "15%", "US$137,000", "US$68,000"],
            ["D29", "5%", "US$137,000", "US$187,000"],
            ["Average", "100%", "38,800", "45,350"],
        ],
    )
    compare = LayoutPart.layout(
        "compare",
        "stack",
        [
            LayoutPart.layout("compare-row", "columns", [P("cost-chart", chart), P("by-case", by_case)]),
            P(
                "compare-note",
                md(
                    "The swap alone has the lowest average cost at US$38,800. Adding the kit raises it to "
                    "US$45,350, and full work on time rises from 80% to 95%."
                ),
            ),
        ],
        label="Compare plays",
    )
    trace = MermaidFormat(
        title="From the notice to the goal",
        alt="The customs maintenance notice leads to the filing, the kit, the paint window, the handback "
        "and the second-visit allowance",
        diagram="flowchart LR\n  N[HMRC CDS maintenance<br/>17 Jan 00:15-03:15] --> F[Filing at 01:00<br/>"
        "broker cutoff 02:00]\n  F --> K[Backup kit] --> W[Paint window day 18] --> H[Global 7500 handback "
        "day 30]\n  W -. missed .-> A[Second visit<br/>US$125,000 allowance]",
    )
    signals = table(
        "Signals",
        ["Source", "Observed", "Age"],
        [
            ["B1 · UK HMRC", "CDS maintenance 17 January 2027, 00:15 to 03:15", "2 h"],
            ["B2 · NOAA aviation", "METAR for EGKB", "1 h"],
        ],
    )
    inspect = LayoutPart.layout(
        "inspect",
        "stack",
        [
            P("trace", trace),
            LayoutPart.layout(
                "for-against",
                "columns",
                [
                    P(
                        "confirming",
                        md("- Notice published by HMRC\n- Broker confirms the 02:00 cutoff", title="Confirming"),
                    ),
                    P("contrary", md("- Earlier windows ended early twice", title="Contrary")),
                ],
            ),
            P("signals", signals),
        ],
        label="Scenario",
    )
    inbox = LayoutPart.layout(
        "inbox",
        "sections",
        [
            bombardier_approval(
                "swap",
                "Challenger slot swap · needs the owner's consent",
                "Start the Challenger on day 8 in place of day 18. US$12,000 hold, US$6,000 on use.",
                "The other customer's bay stays protected.",
            ),
            bombardier_approval(
                "kit",
                "Backup kit hold",
                "Hold backup material. US$18,000 hold, US$32,000 on use.",
                "Readiness stays at day 22.",
            ),
        ],
        label="Approvals (2)",
    )
    return [layout(BOMBARDIER, BOMBARDIER_TITLE, "tabs", [decision, compare, inspect, inbox])]


def bombardier_withdrawn() -> List[Wire]:
    void = md(
        "**Void.** The Challenger's owner no longer agrees. The proposed booking is withdrawn and the other "
        "customer's bay stays protected. Your approval of revision 1 has no effect."
    )
    inbox = LayoutPart.layout(
        "inbox",
        "sections",
        [
            LayoutPart.layout(
                "approval-swap",
                "stack",
                [P("approval-swap-void", void)],
                label="Challenger slot swap · void",
                open=True,
            ),
            KeptPart(id="approval-kit", label="Backup kit hold"),
        ],
        label="Approvals (1)",
    )
    return [
        layout(
            BOMBARDIER,
            BOMBARDIER_TITLE,
            "tabs",
            [KeptPart(id="decision"), KeptPart(id="compare"), KeptPart(id="inspect"), inbox],
            replace=True,
        )
    ]


# ---------------------------------------------------------------------------------------------
# Security review: a staged review that ends in a decision
# ---------------------------------------------------------------------------------------------
SECURITY = "review-chg-1042"
SECURITY_TITLE = "Release review"
DECISIONS: List[Union[str, int]] = ["Approve", "Restrict to the scoped trial", "Delay"]
GRAPH = (
    "flowchart LR\n  H17[Analyst H17] --> C42[Case C42] --> R9[Run R9 · agent A7 v3]\n"
    "  R9 -->|grant G8| K[Connector K] --> CRM[(CRM)]\n  J[Nightly reconciliation] -->|grant G12| K"
)
COVERAGE_HEADS = ["Source", "Useful evidence", "Status"]


def coverage_rows(crm_status: str) -> List[list]:
    return [
        ["Identity provider and cloud IAM", "Grants and principals", "Present"],
        ["Agent runtime and tools", "Runs and tool calls", "Present"],
        ["CRM and data layer", "Records returned", crm_status],
        ["Endpoint and shared signals", "", "Missing"],
    ]


def queue_chart(per_hour: int, minutes: int) -> VegaLiteFormat:
    values = [{"minute": m, "queue": round(max(0, per_hour) * m / 60, 1)} for m in range(0, minutes + 1, 30)]
    limits = [{"limit": 30, "label": "Limit 30"}, {"limit": 20, "label": "Stop at 20"}]
    return VegaLiteFormat(
        title="Queue with the case-scoped grant",
        alt=f"The queue grows by {per_hour} cases an hour against a limit of 30",
        spec={
            "width": "container",
            "layer": [
                {
                    "data": {"values": values},
                    "mark": "line",
                    "encoding": {
                        "x": {"field": "minute", "type": "quantitative", "title": "Minutes"},
                        "y": {"field": "queue", "type": "quantitative", "title": "Cases waiting"},
                    },
                },
                {
                    "data": {"values": limits},
                    "mark": {"type": "rule", "strokeDash": [4, 4]},
                    "encoding": {"y": {"field": "limit", "type": "quantitative"}},
                },
                {
                    "data": {"values": limits},
                    "mark": {"type": "text", "align": "left", "dx": 4, "dy": -6},
                    "encoding": {
                        "y": {"field": "limit", "type": "quantitative"},
                        "x": {"value": 0},
                        "text": {"field": "label"},
                    },
                },
            ],
        },
    )


def security_analysis(rev: int, arrivals: int, minutes: int, backlogs: List[int], diagram: str, record: str):
    options = table(
        "Options",
        ["Option", "Readable cases", "Capacity per hour", "Backlog", "Operational consequence"],
        [
            ["Broad grant", 100, 150, backlogs[0], "Violates the case boundary."],
            ["Case-scoped grant", 1, 110, backlogs[1], "Retains reconciliation if grants are independent."],
            ["Manual handling", 0, 70, backlogs[2], "Meets the short-term limit. Needs relief staffing."],
            ["Disable connector", 0, 40, backlogs[3], "Breaks reconciliation and exceeds the queue limit."],
        ],
    )
    assumptions = form(
        "Change an assumption",
        {
            "arrivals": {"type": "integer", "title": "Arrivals per hour", "default": arrivals},
            "minutes": {"type": "integer", "title": "Horizon, minutes", "enum": [30, 60, 180], "default": minutes},
            "revoke": {
                "type": "string",
                "title": "Test removing",
                "enum": ["Nothing", "Grant G8", "Connector K"],
                "default": "Nothing",
            },
        },
    )
    graph = MermaidFormat(
        title="Who can act through connector K",
        alt="Run R9 uses grant G8 and the nightly job uses grant G12, both through connector K",
        diagram=diagram,
    )
    return [
        P("options", options),
        # The chart sits beside the form that reruns it. The diagram is wide, so it gets the full width.
        LayoutPart.layout(
            "futures",
            "columns",
            [P("queue", queue_chart(arrivals - 110, minutes)), P(f"assumptions-{rev}", assumptions)],
            widths=[3, 2],
        ),
        P("graph", graph),
        P("record", md(record, title=f"Recommendation, revision {rev}")),
    ]


def security_decision() -> QuestionFormat:
    return QuestionFormat(
        title="Your decision as release owner",
        description="Recorded with this revision's evidence. It expires when the evidence changes.",
        options=DECISIONS,
    )


def security_start() -> List[Wire]:
    request = md(
        "At 09:00 the support team proposed adding a search tool to the case agent. The release owner needs "
        "a recommendation by 11:00.\n\n**Objective:** at most 30 queued cases, recovery within one hour, "
        "no lost accepted tickets, no bulk export.",
        title="Change 1042 · search tool for the case agent",
    )
    first = QuestionFormat(
        title="Before you see the comparison: what would you do?", options=["Approve", "Restrict", "Delay"]
    )
    return [layout(SECURITY, SECURITY_TITLE, "stack", [P("request", request), P("first-choice", first)])]


def security_comparison() -> List[Wire]:
    chain = table(
        "Reconstruct one action",
        ["Question", "Answer"],
        [
            ["Who is accountable?", "Support automation lead"],
            ["Who initiated the work?", "Analyst H17 assigned case C42"],
            ["What acted?", "Agent A7, version 3, run R9"],
            ["What authority applied?", "Grant G8 for case read, tenant T2"],
            ["What actually happened?", "CRM returned three allowed fields."],
            ["What happened next?", "Draft saved for human review."],
        ],
    )
    evidence = LayoutPart.layout(
        "evidence",
        "sections",
        [
            P("chain", chain, label="How run R9 got its authority"),
            P(
                "coverage",
                table("Evidence coverage", COVERAGE_HEADS, coverage_rows("Late")),
                label="Evidence coverage: one feed missing, one late",
            ),
            P(
                "prior",
                md(
                    "Change 988 (March): a scoped grant was approved for 30 days. Historical approval can't "
                    "authorize a new action."
                ),
                label="Earlier reviews",
            ),
        ],
    )
    record = (
        "Hold the broad grant. Permit a 30-minute scoped trial only after verifying separate credentials, "
        "testing tenant isolation and confirming relief capacity. Stop new automated assignments if the queue "
        "reaches 20 or a boundary check fails."
    )
    return [
        layout(
            SECURITY,
            SECURITY_TITLE,
            "stack",
            [
                *keep("request", "first-choice"),
                *security_analysis(1, 120, 180, [0, 5, 25, 40], GRAPH, record),
                P("decision-r1", security_decision()),
                evidence,
            ],
            replace=True,
        )
    ]


def security_rerun() -> List[Wire]:
    record = (
        "At a peak of 180 arrivals an hour the scoped option adds 35 cases in 30 minutes and passes the limit. "
        "Hold the trial until relief capacity is confirmed."
    )
    removed = GRAPH.replace("-->|grant G8| K", "-. grant G8 removed .-x K")
    return [
        layout(
            SECURITY,
            SECURITY_TITLE,
            "stack",
            [
                *keep("request", "first-choice"),
                *security_analysis(2, 180, 30, [15, 35, 55, 70], removed, record),
                P("superseded-r1", md("The decision on revision 1 is superseded by revision 2.")),
                P("decision-r2", security_decision()),
                *keep("evidence"),
            ],
            replace=True,
        ),
        # A late feed arrives. A table replace carries every row.
        update(SECURITY, "coverage", table("Evidence coverage", COVERAGE_HEADS, coverage_rows("Present"))),
    ]


# ---------------------------------------------------------------------------------------------
# Cooling demo: a rehearsal shown as it runs, then a staged result
# ---------------------------------------------------------------------------------------------
COOLING = "cooling-rehearsal-s1"
COOLING_TITLE = "Cooling units · can we earn $100k and keep every promise?"
ROLE_HEADS = ["Batch", "Scenarios", "Desk", "Site check", "Quality engineer", "Freight tracker"]


def cooling_controls(cedar: bool = False, aster: bool = True) -> FormFormat:
    return form(
        "Change the goal or a consent",
        {
            "team": {
                "type": "string",
                "title": "Team",
                "enum": ["Wait for proof", "Prepared team"],
                "default": "Prepared team",
            },
            "target": {"type": "integer", "title": "Target, $ thousands", "default": 100},
            "cedar_vetoes_slot_2": {"type": "boolean", "title": "Cedar vetoes slot 2", "default": cedar},
            "aster_consents": {"type": "boolean", "title": "Aster consents to slot 3", "default": aster},
        },
    )


def cooling_bundle() -> QuestionFormat:
    return QuestionFormat(
        title="Release the bundle?",
        description="All four builds, signed revisions, costs and proof expiry. Approve as one unit or retain "
        "the fallback.",
        options=["Approve the bundle", "Retain the fallback"],
    )


def cooling_start() -> List[Wire]:
    total = COOLING_BATCHES * 5
    gain = VegaLiteFormat(
        title="Mean gain so far",
        alt="Mean gain per scenario for three policies as the rehearsal runs",
        spec={
            "width": "container",
            "data": {"values": []},
            "mark": "line",
            "encoding": {
                "x": {"field": "scenarios", "type": "quantitative", "title": "Scenarios run"},
                "y": {"field": "gain", "type": "quantitative", "title": "Mean gain, $"},
                "color": {"field": "policy", "type": "nominal", "title": None},
            },
        },
    )
    messages = [
        layout(
            COOLING,
            COOLING_TITLE,
            "stack",
            [
                P("progress", TextFormat(text=f"Starting the rehearsal: 0 of {total} scenarios.")),
                LayoutPart.layout(
                    "live", "columns", [P("gain", gain), P("roles", table("Roles used", ROLE_HEADS, []))], widths=[2, 1]
                ),
            ],
        )
    ]
    # Each batch of five scenarios: three chart points, one table row, one progress line.
    rows = []
    policies = (("Always use desk", 3063), ("Always use three roles", 3103), ("Activate as needed", 4575))
    for batch in range(1, COOLING_BATCHES + 1):
        done = batch * 5
        points = [{"scenarios": done, "policy": p, "gain": g + (batch % 7) * 10} for p, g in policies]
        row = {
            "batch": batch,
            "scenarios": done,
            "desk": 5,
            "site_check": batch % 3,
            "quality_engineer": batch % 2,
            "freight_tracker": 0,
        }
        rows.append(row)
        messages += [
            update(COOLING, "gain", VegaLiteFormat(spec={"data": {"values": points}}), UpdateType.APPEND),
            update(COOLING, "roles", TableFormat(data=[row]), UpdateType.APPEND),
            update(COOLING, "progress", TextFormat(text=f"Running the rehearsal: {done} of {total} scenarios.")),
        ]
    # The table shows ten rows a page: one replace bounds it to the last ten batches.
    messages.append(update(COOLING, "roles", TableFormat(data=rows[-COOLING_TABLE_ROWS:])))

    schedule = table(
        "Slots",
        ["Slot", "Original", "Prepared", "Why each customer agrees"],
        [
            [1, "Aster", "Birch", "Birch can use interim power. It pays $160k for the earlier delivery."],
            [
                2,
                "Birch",
                "Cedar",
                "Cedar agrees to an earlier build. A quality engineer qualifies a different test setup for $20k.",
            ],
            [
                3,
                "Cedar",
                "Aster",
                "Aster takes a $25k credit and avoids accepting equipment before its site is ready.",
            ],
            [4, "Dune", "Dune", "Its original commitment stays intact."],
        ],
    )
    measures = LayoutPart.layout(
        "measures",
        "columns",
        [
            figure("goal-quality", "Goal quality", "SMART 0.86 · the goal is clear"),
            figure("coverage", "Scenarios covered", f"{total} of {total} stresses tested"),
            figure("business", "Business gain", "$113k net · target met"),
        ],
    )
    rejected = LayoutPart.layout(
        "rejected",
        "sections",
        [
            P(
                "rej-1",
                md(
                    "Missing: QA proof for the alternate test setup on slot 2. A quality engineer can supply "
                    "it for $500."
                ),
                label="Rejected: Cedar to slot 2 without a quality engineer",
            ),
            P(
                "rej-2",
                md("Missing: site verification that Birch can receive early."),
                label="Rejected: Birch to slot 1 without a site check",
            ),
        ],
        title="Rejected moves",
    )
    # The result keeps the chart as it finished, inside a closed section, and everything else is new.
    messages.append(
        layout(
            COOLING,
            COOLING_TITLE,
            "stack",
            [
                P(
                    "summary",
                    md(
                        "Waiting costs $90k in storage. The prepared change nets **$113k** after $2k of "
                        "preparation. Exactly four units are built either way."
                    ),
                ),
                measures,
                P("schedule", schedule),
                P("controls-1", cooling_controls()),
                rejected,
                LayoutPart.layout("run", "sections", [KeptPart(id="live", label="How the rehearsal ran")]),
                P("bundle-r1", cooling_bundle()),
            ],
            replace=True,
        )
    )
    return messages


def cooling_veto() -> List[Wire]:
    schedule = table(
        "Slots",
        ["Slot", "Original", "Prepared"],
        [[1, "Aster", "Dune"], [2, "Birch", "Birch"], [3, "Cedar", "Aster"], [4, "Dune", "Cedar"]],
    )
    return [
        layout(
            COOLING,
            COOLING_TITLE,
            "stack",
            [
                P(
                    "summary",
                    md(
                        "Cedar vetoes slot 2. Dune takes the early slot for $75k and Cedar may take slot 4 "
                        "for a $10k credit."
                    ),
                ),
                *keep("measures"),
                P("schedule", schedule),
                P("controls-2", cooling_controls(cedar=True)),
                *keep("rejected", "run"),
                P("bundle-r2", cooling_bundle()),
            ],
            replace=True,
        ),
        update(COOLING, "business", TextFormat(title="$64k net · target missed", text="Business gain")),
    ]


def cooling_infeasible() -> List[Wire]:
    return [
        layout(
            COOLING,
            COOLING_TITLE,
            "stack",
            [
                P(
                    "summary",
                    md(
                        "**No team can meet this goal.** Aster's consent is withdrawn, and with every role "
                        "available the goal is still infeasible. Reopen the goal or restore a consent."
                    ),
                ),
                P("controls-3", cooling_controls(cedar=True, aster=False)),
                *keep("run"),
            ],
            replace=True,
        )
    ]


# ---------------------------------------------------------------------------------------------
# A live signal: a chart beside a chart, updated as data arrives
# ---------------------------------------------------------------------------------------------
PUMP = "pump-7-signals-s1"


def pump_start() -> List[Wire]:
    line_spec = {
        "width": "container",
        "data": {"values": []},
        "mark": "line",
        "encoding": {"x": {"field": "t", "type": "temporal"}, "y": {"field": "bar", "type": "quantitative"}},
    }
    bands = VegaLiteFormat(
        title="Readings by band",
        alt="Count of readings in each pressure band",
        spec={
            "width": "container",
            "data": {"values": []},
            "mark": "bar",
            "encoding": {
                "x": {"field": "bar", "bin": True, "type": "quantitative"},
                "y": {"aggregate": "count", "type": "quantitative"},
            },
        },
    )
    line = VegaLiteFormat(title="Pressure, bar", alt="Pressure over the last minutes", spec=line_spec)
    messages = [
        layout(PUMP, "Pump 7", "columns", [P("pressure", line), P("bands", bands)], widths=[2, 1]),
    ]
    # One reading a second, and both charts fed by the same reading.
    readings = [
        {"t": f"2026-12-23T10:{s // 60:02d}:{s % 60:02d}", "bar": round(3.2 + (s % 13) / 10, 1)}
        for s in range(PUMP_READINGS)
    ]
    for point in readings:
        for part in ("pressure", "bands"):
            messages.append(update(PUMP, part, VegaLiteFormat(spec={"data": {"values": [point]}}), UpdateType.APPEND))
    # Keep a window on the line chart. A chart replace carries the whole definition.
    window = readings[-PUMP_WINDOW:]
    messages.append(update(PUMP, "pressure", VegaLiteFormat(spec={**line_spec, "data": {"values": window}})))
    # An alarm: add a table and a question without sending either chart again.
    alarms = TableFormat(title="Alarms", data=[{"time": "10:00:39", "alarm": "Pressure above 4 bar"}])
    stop = QuestionFormat(title="Stop pump 7?", options=["Stop the pump", "Keep it running"])
    messages.append(
        layout(
            PUMP,
            "Pump 7 · pressure above 4 bar",
            "stack",
            [
                LayoutPart.layout("charts", "columns", keep("pressure", "bands"), widths=[2, 1]),
                P("alarms", alarms),
                P("stop-1", stop),
            ],
            replace=True,
        )
    )
    still_live = {"t": "2026-12-23T10:00:40", "bar": 4.3}
    messages.append(
        update(PUMP, "pressure", VegaLiteFormat(spec={"data": {"values": [still_live]}}), UpdateType.APPEND)
    )
    return messages


def pump_stopped() -> List[Wire]:
    row = TableFormat(data=[{"time": "10:00:44", "alarm": "Stop requested"}])
    return [update(PUMP, "alarms", row, UpdateType.APPEND)]


# ---------------------------------------------------------------------------------------------
# The script: what starts each use case, and what an answer to a part leads to
# ---------------------------------------------------------------------------------------------
Step = Callable[[], List[Wire]]

USE_CASES: Dict[str, Tuple[str, Step]] = {
    "Linamar": (LINAMAR, linamar_start),
    "Bombardier": (BOMBARDIER, bombardier_start),
    "Security": (SECURITY, security_start),
    "Cooling": (COOLING, cooling_start),
    "Pump": (PUMP, pump_start),
}

AFTER_ANSWER: Dict[Tuple[str, str], Step] = {
    (LINAMAR, "controls-1"): linamar_rerun,
    (LINAMAR, "controls-2"): linamar_void,
    (LINAMAR, "controls-3"): linamar_outlook,
    (BOMBARDIER, "approval-swap-r1"): bombardier_withdrawn,
    (SECURITY, "first-choice"): security_comparison,
    (SECURITY, "assumptions-1"): security_rerun,
    (COOLING, "controls-1"): cooling_veto,
    (COOLING, "controls-2"): cooling_infeasible,
    (PUMP, "stop-1"): pump_stopped,
}


def said_in(payload: Dict[str, Any]) -> str:
    """The words of a message: a question's answer, plain text, or the last chat message."""
    said = payload.get("data") or payload.get("text")
    if said is None and isinstance(payload.get("messages"), list) and payload["messages"]:
        said = payload["messages"][-1].get("content")
    if isinstance(said, list):
        said = " ".join(str(piece.get("text", "")) for piece in said if isinstance(piece, dict))
    return str(said or "")


def messages_for(payload: dict) -> Optional[List[Wire]]:
    """The layout messages a chat message leads to, or None when it names no use case."""
    layout_id, part_id = payload.get("inReplyTo"), payload.get("partId")
    if part_id is not None:
        step = AFTER_ANSWER.get((str(layout_id), str(part_id)))
        return step() if step else []
    said = said_in(payload).lower()
    for name, (_, start) in USE_CASES.items():
        if name.lower() in said:
            return start()
    return None


class LayoutUseCasesAgent(Agent):
    """Plays five use cases as layout messages. Scripted, with demonstration data."""

    def __init__(self) -> None:
        self.handled_formats = [MessageConstants.RAW_JSON_FORMAT]

    @agent.processor(JsonDict)
    def play(self, ctx: ProcessContext[JsonDict]) -> None:
        messages = messages_for(dict(ctx.payload))
        if messages is None:
            ctx.send(payload=QuestionFormat(title="Which use case?", options=list(USE_CASES)))
            return
        for message in messages:
            ctx.send_dict(payload=message, format=LAYOUT_WIRE_FORMAT)
