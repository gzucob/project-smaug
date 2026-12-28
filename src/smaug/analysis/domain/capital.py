"""Outstanding shares: what the company issued, less what it holds in treasury.

A share the company bought back is issued but **not outstanding** — it draws no
dividend and carries no claim on earnings. The market cap should not price it, and
closing-count measures such as VPA should not divide by it, so both read the counts
through here (ADR 0017). CPC 41 LPA uses a weighted denominator from the issuer's
own disclosure instead. The stake is small (0.4%–3% for most of the portfolio) but real,
systematically in one direction, and for VALE3 it reaches 6%.

Treasury shares are filed only in the statements' ``composicao_capital`` member,
never in the FRE the issued counts come from — and that member is filed **at the
filer's own scale, with no column saying which**: TAEE11, VALE3 and CXSE3 file
thousands, PETR4, BBAS3 and WEGE3 file units, and BBDC4 changed from one to the
other between 2024 and 2025. So the scale is a fact to be *derived*, not assumed:
the composition files its own issued total, which is the same quantity the FRE
reports, and the ratio between the two is the multiple.

Everything here is pure. The existing FRE method keeps issued counts when treasury
is unreadable and records that limitation in provenance. New statement recovery
requires its own scale and treasury proof without narrowing the existing method.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_HALF_EVEN, Decimal

from smaug.analysis.domain.financials import (
    CapitalComposition,
    SessionClose,
    ShareCounts,
)

_UNITS = Decimal(1)
_THOUSANDS = Decimal(1000)

# The two scales are three orders of magnitude apart, so anything nearer to 1 than
# to 1000 *in ratio* is units. The boundary is their geometric midpoint (√1000).
_BOUNDARY = Decimal("31.62")

# How far the reconciliation may still miss after the scale is applied. The FRE and
# the statements are filed months apart and the composition may predate a split, so
# an exact match is not on offer — but a 10x gap means the two are not the same
# company's shares and the scale has not been established at all.
_TOLERANCE = Decimal(10)


def filed_scale(
    issued_total: Decimal, composition_total: Decimal | None
) -> Decimal | None:
    """The multiple ``composition_total`` is filed in: 1, 1000, or ``None`` if unclear.

    Reconciled against the FRE's ``issued_total`` for the same year — the one
    cross-check available, since the member itself says nothing about its scale.
    """
    if composition_total is None or composition_total <= 0 or issued_total <= 0:
        return None
    ratio = issued_total / composition_total
    scale = _UNITS if ratio < _BOUNDARY else _THOUSANDS
    reconciled = ratio / scale
    if not (1 / _TOLERANCE <= reconciled <= _TOLERANCE):
        return None
    return scale


# How far apart two filings of the same share base may sit. Buybacks cancelled
# between the two dates move a count by a few percent (MBRF3: 1.2% to 3.3%), while
# the smallest common bonus, 10%, moves it by 9% — past this bound the filings may
# straddle a corporate action and neither can vouch for the other.
_SAME_BASE_TOLERANCE = Decimal("0.05")


def statement_matches(filed_total: Decimal, statement_total: Decimal | None) -> bool:
    """Whether a statement files ``filed_total``, up to its own rounding.

    A total adds two class lines, so it may miss by one filed unit for each.
    """
    scale = filed_scale(filed_total, statement_total)
    return (
        scale is not None
        and statement_total is not None
        and abs(filed_total - statement_total * scale) <= 2 * scale
    )


def same_base_scale(
    filed_total: Decimal, statement_total: Decimal | None
) -> Decimal | None:
    """The statement's scale, when both filings count the same share base."""
    scale = filed_scale(filed_total, statement_total)
    if scale is None or statement_total is None:
        return None
    gap = abs(filed_total - statement_total * scale)
    return scale if gap <= filed_total * _SAME_BASE_TOLERANCE else None


def outstanding_counts(
    issued: ShareCounts, composition: CapitalComposition | None
) -> ShareCounts | None:
    """``issued`` net of treasury, or ``None`` when the filing cannot be read.

    ``None`` is not "no treasury shares" — it is "we do not know how many", and the
    caller answers it by keeping the issued count (an over-count of a few percent),
    never by subtracting a figure whose scale it had to guess.
    """
    if composition is None or issued.total is None:
        return None
    scale = filed_scale(issued.total, composition.issued_total)
    if scale is None:
        return None

    # BBDC4 files *negative* treasury counts (2022, Q1-2024). Decided from the
    # filings themselves (#88): the magnitude is the balance and the sign is
    # noise. The DMPL's treasury cost trail settles it — BBDC4 sold its entire
    # 2021 lot (R$666,702k) during 2022 and bought a new one costing R$224,377k,
    # which it sold whole during 2023 (composition 2023 = 0/0). That cost over
    # the filed |16,318k| shares is R$13.75/share, the 2022 market price; and a
    # movement reading is arithmetically impossible for Q1-2024, whose opening
    # balance was zero. So the count is read as its absolute value.
    preferred_a, preferred_b, preferred_other = _net_preferred_subclasses(
        issued, composition.treasury_preferred, scale
    )
    net = ShareCounts(
        common=_net(issued.common, composition.treasury_common, scale),
        preferred=_net(issued.preferred, composition.treasury_preferred, scale),
        total=_net(issued.total, composition.treasury_total, scale),
        preferred_a=preferred_a,
        preferred_b=preferred_b,
        preferred_other=preferred_other,
    )
    # A company cannot hold every share it issued. A class that nets to nothing means
    # the two filings are not describing the same shares — the composition may predate
    # a split the FRE already reflects — and the whole reading is void, not repaired
    # class by class.
    if any(
        count is not None and count <= 0
        for count in (
            net.common,
            net.preferred,
            net.total,
            net.preferred_a,
            net.preferred_b,
            net.preferred_other,
        )
    ):
        return None
    return net


def proven_outstanding_counts(
    issued: ShareCounts, composition: CapitalComposition | None
) -> ShareCounts | None:
    """Net only a complete, finite and reconciled treasury composition."""
    if composition is None:
        return None
    treasury = (
        composition.treasury_common,
        composition.treasury_preferred,
        composition.treasury_total,
    )
    if any(value is None or not value.is_finite() for value in treasury):
        return None
    common, preferred, total = treasury
    assert common is not None
    assert preferred is not None
    assert total is not None
    if abs(common) + abs(preferred) != abs(total):
        return None
    if any(
        value is not None and not value.is_finite()
        for value in (
            issued.common,
            issued.preferred,
            issued.total,
            issued.preferred_a,
            issued.preferred_b,
            issued.preferred_other,
            composition.issued_total,
        )
    ):
        return None
    if (issued.common is None and common != 0) or (
        issued.preferred is None and preferred != 0
    ):
        return None
    return outstanding_counts(issued, composition)


def statement_share_scale(
    total: Decimal, filed_anchors: Sequence[Decimal]
) -> Decimal | None:
    """Resolve units/thousands only when independent CVM counts agree on scale."""
    if not total.is_finite() or total <= 0:
        return None
    scales = {
        scale
        for anchor in filed_anchors
        if anchor.is_finite()
        and anchor > 0
        and (scale := filed_scale(anchor, total)) is not None
    }
    return next(iter(scales)) if len(scales) == 1 else None


def _net(
    issued: Decimal | None, treasury: Decimal | None, scale: Decimal
) -> Decimal | None:
    """One class's outstanding count. A class the filer does not have stays ``None``.

    ``abs()`` because a treasury *balance* cannot be negative — the sign on
    BBDC4's filings is noise, not meaning (see ``outstanding_counts``).
    """
    if issued is None:
        return None
    return issued if treasury is None else issued - abs(treasury) * scale


def _net_preferred_subclasses(
    issued: ShareCounts, treasury: Decimal | None, scale: Decimal
) -> tuple[Decimal | None, Decimal | None, Decimal | None]:
    """Net PNA/PNB only when aggregate treasury can be assigned without guessing.

    The DFP composition files one treasury balance for every preferred class.
    A zero balance leaves every FRE subclass count intact. A non-zero balance can
    be assigned only when the company has exactly one preferred economic class;
    otherwise every subclass becomes unavailable so market cap stays a named null.
    """
    subclasses = (
        issued.preferred_a,
        issued.preferred_b,
        issued.preferred_other,
    )
    if treasury is None or treasury == 0:
        return subclasses
    present = [
        (index, count) for index, count in enumerate(subclasses) if count is not None
    ]
    if (
        len(present) != 1
        or issued.preferred is None
        or issued.preferred != present[0][1]
    ):
        return None, None, None
    index, count = present[0]
    net = _net(count, treasury, scale)
    resolved: list[Decimal | None] = [None, None, None]
    resolved[index] = net
    return resolved[0], resolved[1], resolved[2]


# A corporate action on the whole share base (split, grupamento, bonificação)
# multiplies the count by a *clean* small rational, exact to the share — BBAS3's
# 2023 bonus is ×2 to the digit, SANEPAR's 2020 is ×3, HAPVIDA's 2025 grupamento
# is ÷15 within the fraction the company rounded away. A real issuance is dirty:
# HAPVIDA's 2022 merger multiplied the count by 1.8354. The denominator bound and
# the relative tolerance draw that line; the ADR (0027) records the residual risk
# of an issuance landing on a clean ratio to the share, which nothing filed can
# distinguish from a bonus.
_MAX_RATIO_DENOMINATOR = 20
_RATIO_TOLERANCE = Decimal("1e-6")


def _clean_ratio(earlier: Decimal, later: Decimal) -> Decimal | None:
    """``later / earlier`` as a clean small rational, or ``None`` if it is dirty.

    Tested on whichever side of 1 the ratio falls, so a 1:100 grupamento (whose
    *numerator* is small) is found through its inverse.
    """
    if earlier <= 0 or later <= 0 or earlier == later:
        return None
    big, small = (later, earlier) if later > earlier else (earlier, later)
    for denominator in range(1, _MAX_RATIO_DENOMINATOR + 1):
        q = Decimal(denominator)
        p = (big * q / small).to_integral_value(rounding=ROUND_HALF_EVEN)
        if p <= q:
            continue
        if abs(big * q - small * p) / (big * q) <= _RATIO_TOLERANCE:
            ratio = p / q
            return ratio if later > earlier else 1 / ratio
    return None


# How closely a composition split's post-action total must match the FRE year's
# count for the two to be the same event. They are near-simultaneous post-split
# readings, so the match is tight; a loose bound would let an unrelated level pass.
_COMPOSITION_MATCH_TOLERANCE = Decimal("0.005")


def _composition_split(
    units_series: Sequence[Decimal], later: Decimal
) -> Decimal | None:
    """A clean *share-increasing* action in the composition that explains ``later``.

    ADR 0028: a split approved between a fiscal year-end and the FRE's approval
    date lands in the wrong FRE year and combines with a same-year cancellation, so
    the FRE-year ratio comes out dirty (VIVT3 2024: 1.9734). The composition member
    is dated by the real quarter, so the split shows there as a clean ratio — but
    only where the member is filed **in units**: a thousands-scale row is rounded
    and its ratios cannot be exact to the share (LREN3's buyback would look like a
    clean 19/20). ``units_series`` is therefore the units-scale rows only, in date
    order.

    Returns the clean ratio of the one consecutive pair that both is a
    share-increasing corporate action (``> 1``, exact to the share) and lands on
    ``later`` — the FRE's post-jump count, the reliable anchor. A cancellation
    (ratio ``< 1``) never restates (ADR 0027). ``None`` unless exactly one pair
    qualifies, so an ambiguous series changes nothing.
    """
    matches = [
        ratio
        for earlier, post in zip(units_series, units_series[1:], strict=False)
        if (ratio := _clean_ratio(earlier, post)) is not None
        and ratio > 1
        and abs(post - later) / later <= _COMPOSITION_MATCH_TOLERANCE
    ]
    return matches[0] if len(matches) == 1 else None


# How closely a declared event's "before" count must match a filed year's count
# for the two to describe the same share base. They are the same quantity read
# from two members of one archive, so the match is exact in practice; the margin
# only absorbs a filer restating a rounded figure.
_DECLARED_MATCH_TOLERANCE = Decimal("1e-9")


@dataclass(frozen=True, slots=True)
class CorporateAction:
    """One split, grupamento or bonificação, as the company **declared** it.

    CVM files these outright (``fre_..._capital_social_desdobramento``) with the
    count on both sides of the approval, so the ratio is stated rather than
    inferred from how the count moved between two filings. The difference is what
    separates an action from everything else that happened in between: Ampla's
    count fell 1/23,539 across two FREs, of which the grupamento was 1/40,000 and
    the rest a share issue.
    """

    approval_date: str  # ISO ``YYYY-MM-DD``; sorts as filed
    kind: str  # Grupamento | Desdobramento | Bonificação
    total_before: Decimal
    total_after: Decimal
    # CVM also files the class sides. The aggregate ratio remains the restatement
    # input, while these fields keep the filed economic-class witness available.
    common_before: Decimal | None = None
    common_after: Decimal | None = None
    preferred_before: Decimal | None = None
    preferred_after: Decimal | None = None

    @property
    def ratio(self) -> Decimal | None:
        """``after / before``, or ``None`` when either side was filed as zero."""
        if self.total_before <= 0 or self.total_after <= 0:
            return None
        return self.total_after / self.total_before

    @property
    def approved_on(self) -> date | None:
        """``approval_date`` as a date, or ``None`` when it is not one.

        The approval is the only date CVM files for the event. It precedes the
        session the market actually reprices on — the ex date — by days, so a
        price series split on it is right to the week rather than to the session
        (ADR 0033). That is two orders of magnitude closer than splitting on the
        filing year, which is what it replaces.
        """
        try:
            return date.fromisoformat(self.approval_date)
        except ValueError:
            return None


def _declared_step(
    actions: Sequence[CorporateAction],
    earlier: Decimal,
    later: Decimal,
    consumed: set[str],
) -> tuple[CorporateAction, ...] | None:
    """The declared actions that carry the share base from ``earlier`` to ``later``.

    They are returned rather than only their compounded ratio, because each one
    carries the date it was approved on and the price side adjusts session by
    session (ADR 0033). ``None`` where the chain explains nothing.

    An action is matched to a share base by its own ``total_before``, not by its
    approval date. Dates cannot do this job: a split approved between a year-end
    and the FRE's own approval lands in the following year's filing (ADR 0028),
    so Ampla's December-2015 grupamento is absent from the 2015 *and* 2016 FREs.
    The count it started from is unambiguous where the date is not.

    **The chain runs on until it reaches ``later``**, because one filing step can
    hold more than one action. The FRE year lags what it reports: Bradesco's count
    moves ×1.21 between its 2015 and 2016 filings, and the two 10% bonuses that
    make it up were approved in March 2016 and March 2017. Stopping at the first
    takes 1.10 where 1.21 happened, and the shortfall compounds down the series.
    A composite action needs no special case under this rule — VIVT3's ×80 split
    and ×0.025 grupamento simply chain to the ×2 the market saw.

    It also stops when nothing further matches, which is what leaves an issuance
    out: Ampla's chain ends at the grupamento's 98,062,897 while the next filing
    says 166,634,326, and the shares in between were sold, not split.

    Each approval is spent once, so a count returning to a level some action
    started from cannot claim it a second time.

    **Either end of the move can be the anchor.** Read forwards the chain starts
    at ``earlier``; where nothing starts there it is read backwards from
    ``later``, which is a different question with the same answer — and the only
    one TOTS3 answers. Its 3:1 split declares 192,637,727 -> 577,913,181 and no
    FRE ever filed 192,637,727: the count moved again between the filing and the
    split, so the ``before`` matches nothing while the ``after`` matches the next
    filing exactly (#176).
    """
    remaining = [
        action
        for action in actions
        if action.ratio is not None and action.approval_date not in consumed
    ]
    matched = _chained(
        remaining, start=earlier, target=later, backwards=False
    ) or _chained(remaining, start=later, target=earlier, backwards=True)
    if matched is None:
        return None
    consumed.update(action.approval_date for action in matched)
    return matched


def _chained(
    actions: Sequence[CorporateAction],
    *,
    start: Decimal,
    target: Decimal,
    backwards: bool,
) -> tuple[CorporateAction, ...] | None:
    """The run of actions leading from ``start``, in approval order, or ``None``.

    One direction of ``_declared_step``: read forwards, an action is matched on
    the count it started from and hands on the one it ended at; read backwards
    the two swap, so the chain is discovered newest-first and reversed at the
    end. Both stop where nothing further matches and keep what they have, which
    is what leaves an issuance riding alongside an action out of the ratio.
    """
    running = Decimal(1)
    base = start
    matched: list[CorporateAction] = []
    remaining = list(actions)
    while True:
        for action in remaining:
            ratio = action.ratio
            anchor = action.total_after if backwards else action.total_before
            if (
                ratio is None
                or abs(anchor - base) > abs(base) * _DECLARED_MATCH_TOLERANCE
            ):
                continue
            running *= ratio
            base = action.total_before if backwards else action.total_after
            matched.append(action)
            remaining.remove(action)
            break
        else:
            if running == 1:
                return None
            return tuple(reversed(matched)) if backwards else tuple(matched)
        if abs(base - target) <= abs(target) * _DECLARED_MATCH_TOLERANCE:
            return tuple(reversed(matched)) if backwards else tuple(matched)


@dataclass(frozen=True, slots=True)
class _FiledStep:
    """One move between two consecutive filed counts, and where its ratio came from.

    ``year`` is the *later* of the two filing years, which is how the factors below
    key it: the step is included in every year older than ``year`` and in none from
    ``year`` on. ``declared`` is empty when the ratio was inferred from the counts
    rather than read off a declaration — an inferred step has no date to its name.
    """

    year: int
    ratio: Decimal
    declared: tuple[CorporateAction, ...] = ()


def _filed_steps(
    issued_by_year: Mapping[int, Decimal],
    composition_units: Sequence[Decimal],
    actions: Sequence[CorporateAction],
    changes: Sequence[BaseChange] = (),
    exchange: Sequence[ExchangeAction] = (),
) -> list[_FiledStep]:
    """Every share-base move between consecutive filed years, newest first."""
    steps: list[_FiledStep] = []
    stranded: list[tuple[int, CorporateAction]] = []
    consumed: set[str] = set()
    ordered = sorted(issued_by_year, reverse=True)
    for year, previous_year in zip(ordered, ordered[1:], strict=False):
        earlier, later = issued_by_year[previous_year], issued_by_year[year]
        declared: tuple[CorporateAction, ...] | None = None
        # A company that files the same count two years running had no action
        # between them, whatever it once declared — and a declared event whose
        # ``before`` still matches would otherwise be applied again at every
        # standstill year. EALT3 files 22.5 M unchanged from 2015, and its single
        # x10 split compounded nine times into 2.25e16 shares before this guard.
        if earlier != later:
            declared = _declared_step(actions, earlier, later, consumed)
        if declared:
            steps.append(_FiledStep(year, _compounded(declared), declared))
            continue
        ratio = _clean_ratio(earlier, later)
        if ratio is None and later > earlier:
            ratio = _composition_split(composition_units, later)
        if ratio is None:
            ratio = _reconciled_ratio(earlier, later, previous_year, year, exchange)
        if ratio is None:
            ratio = _witnessed_ratio(
                earlier, later, previous_year, year, changes, exchange
            )
        if ratio is not None:
            steps.append(_FiledStep(year, ratio))
            continue
        witnessed = _declared_and_witnessed(
            actions, previous_year, year, consumed, changes
        )
        if witnessed is not None:
            stranded.append((year, witnessed))
    for year, action in stranded:
        ratio = action.ratio
        # Never a second time. The FRE reports late, so an event can move the
        # counts in one filing year while its approval and its session fall in a
        # neighbouring gap's window — and the two windows overlap by a year by
        # construction (``_gap_window``). A step of that size already standing is
        # this same event, seen from the side the counts could anchor.
        if ratio is None or any(_is_same_ratio(step.ratio, ratio) for step in steps):
            continue
        steps.append(_FiledStep(year, ratio, (action,)))
    return steps


def _is_same_ratio(standing: Decimal, declared: Decimal) -> bool:
    """Whether a step already carries a declared action's move.

    Loose enough to see through the issuance riding alongside a count-derived
    ratio (``_WITNESS_BAND``, as the counts' own witness uses), which is what
    makes Alpargatas' 1.2500000016 and its declared 1.25 one event rather than
    two.
    """
    if standing <= 0 or declared <= 0:
        return False
    return abs(standing - declared) / declared <= _WITNESS_BAND


def _declared_and_witnessed(
    actions: Sequence[CorporateAction],
    previous_year: int,
    year: int,
    consumed: set[str],
    changes: Sequence[BaseChange],
) -> CorporateAction | None:
    """A declaration the counts strand, kept because the tape saw it happen.

    Last resort, for a gap every rule above left unexplained. The anchor
    ``_declared_step`` relies on — the action's own ``total_before`` or
    ``total_after`` matching a filing — is missing whenever shares were **issued
    on both sides of the action**, and the declaration is then stranded: Veste
    files 68.9 M shares for 2021 and 113.4 M for 2022, while its 8:1 grupamento
    declares 848.6 M -> 106.1 M. Neither end matches anything, so the filed move
    reads as a dirty x1.6475 and the ratio CVM stated outright is dropped with it.

    Two witnesses, as everywhere else here (ADR 0037), and for a sharper reason
    than usual: an approval date alone would re-apply an action the counts
    *already* carried in some other gap — the FRE reports late, so an event moves
    the counts in one filing year and is approved in another's window. Measured
    over the exchange, dating on the approval alone moved 60 of 368 registrants,
    duplicating Alpargatas' 1.25 and Bradesco's 1.1 on top of themselves.

    So the tape has to have seen it: exactly one base change inside the gap, of
    that size (``_SESSION_MATCH_BAND``), and exactly one declaration matching it.
    What is then used is the **declared** ratio — 1/8, not the 0.1338 the market
    printed — because the tape reads a size only to ±25% (ADR 0035). The
    residual, here a x13.2 issuance, keeps its factor of 1 like any other.

    The witness is a **seam** and only a seam. Every other base change the tape
    publishes is already reachable through the counts — that is what
    ``_witnessed_ratio`` above does, anchored on them — so leaning on one here
    re-applies what the counts already carried: allowing any base change moved 37
    of 368 registrants, and put Bradesco's 1.1 on top of Bradesco's 1.1. A seam
    is the session a security changed trading code, which the counts cannot see
    at all.
    """
    window = _gap_window(previous_year, year)
    inside = [c for c in changes if c.seam and window[0] <= c.session <= window[1]]
    if len(inside) != 1:
        return None
    observed = inside[0].ratio
    matched = [
        action
        for action in actions
        if (ratio := action.ratio) is not None
        and action.approval_date not in consumed
        and (approved := action.approved_on) is not None
        and window[0] <= approved <= window[1]
        and _is_same_size(ratio, observed)
    ]
    if len(matched) != 1:
        return None
    consumed.add(matched[0].approval_date)
    return matched[0]


# What a corporate action's ratio looks like: both sides small (a 2:1 split, a
# 10% bonus is 11/10, a 1:15 grupamento), or one side a power of ten against a
# small other (PDGR3's 1:100, BBAS3's 2003 1:1000). The grid is enumerated rather
# than derived because density is the whole point — with denominators to 20 and a
# 2% margin, *every* ratio is "clean": 0.10051 sits 0.01% from 20/199, which is
# not an event any company declared.
def _plausible_ratios() -> tuple[Decimal, ...]:
    smalls = range(1, 26)
    seen = {Decimal(p) / q for p in smalls for q in smalls}
    for power in range(1, 5):
        ten = Decimal(10) ** power
        seen.update(ten / n for n in smalls)
        seen.update(Decimal(n) / ten for n in smalls)
    return tuple(sorted(ratio for ratio in seen if ratio != 1))


_PLAUSIBLE_RATIOS = _plausible_ratios()

# How far the filed ratio may sit from the action it is read as. The gap holds
# the action *and* whatever else moved shares in the same filing year, so an
# exact match is not on offer — CASH3's 1:10 grupamento reads 0.10051 because a
# little over half a percent of the base was issued alongside it.
_WITNESS_BAND = Decimal("0.02")

# How far the product of B3's declared factors may sit from the move the counts
# made and still be that move. Same order as ``_WITNESS_BAND`` and for the same
# reason: whatever else changed hands in the filing year rides along with it.
_RECONCILE_BAND = Decimal("0.02")


def _gap_window(previous_year: int, year: int) -> tuple[date, date]:
    """When an action the gap's two filings disagree about can have taken effect.

    It opens the year *after* the earlier filing, because an action inside that
    year is already in that filing's own count — a window reaching back into it
    offered LREN3's September 2015 split to a gap whose counts had absorbed it.
    It closes the year after the later filing, because the FRE reports the
    capital as it stands when the form is filed and can lag the event by a year
    (ADR 0035).

    Both ends matter, and the span is not always one year: RCSL3 files nothing
    for 2023 or 2024, so its 2022->2025 gap runs four years and holds four base
    changes. A window that saw only the last of them matched it to a move the
    other three made.
    """
    return date(previous_year + 1, 1, 1), date(year + 1, 12, 31)


def _reconciled_ratio(
    earlier: Decimal,
    later: Decimal,
    previous_year: int,
    year: int,
    exchange: Sequence[ExchangeAction],
) -> Decimal | None:
    """B3's own factors for the gap, accepted because the counts confirm them.

    ADR 0034 refuses an exchange factor as a *ratio*, and for a good reason: a
    factor applied where the counts saw nothing move is how one split compounded
    into nine (#174). That refusal is about evidence, not about the source — and
    here the counts are the evidence. Where the product of every action B3 lists
    inside the gap equals the move the counts actually made, the two independent
    records are saying the same thing, and the objection is answered.

    It is the strongest reading available, so it outranks the tape's (ADR 0037):
    the factors are exact rather than rounded to a plausible fraction, and they
    carry their own dates. It is also the only one that reads a gap holding
    *several* actions — Sabesp's counts move x5.15652 across one filing, which is
    a 2.96% bonus, a 0.16% bonus and a 1:5 split compounding to x5.15652.
    """
    if earlier <= 0 or later <= 0 or earlier == later:
        return None
    start, end = _gap_window(previous_year, year)
    product = Decimal(1)
    found = False
    for action in exchange:
        if start <= action.effective <= end and action.ratio > 0:
            product *= action.ratio
            found = True
    if not found or product <= 0:
        return None
    filed = later / earlier
    if abs(product - filed) / filed > _RECONCILE_BAND:
        return None
    return product


def _witnessed_ratio(
    earlier: Decimal,
    later: Decimal,
    previous_year: int,
    year: int,
    changes: Sequence[BaseChange],
    exchange: Sequence[ExchangeAction] = (),
) -> Decimal | None:
    """A ratio the counts leave dirty and B3's tape says happened anyway.

    A filing gap that holds an action *and* an issuance reads as a dirty ratio,
    and a dirty ratio is restated by nothing on purpose (ADR 0027) — that is what
    keeps a dilution from being rewritten as a corporate action. The cost is that
    a real action hidden behind an issuance is lost with it, and #176 only reached
    the ones CVM declared.

    Two independent witnesses are required, and neither is enough alone
    (ADR 0037, re-measured against a live witness in ADR 0045):

    * the **counts**, whose ratio must sit within ``_WITNESS_BAND`` of a ratio an
      action could plausibly have. Alone this fires on coincidence — measured
      over the exchange, 69 gaps have a plausible ratio nearby and a tape event
      of an entirely different size.
    * the **tape**, which must mark exactly one base change inside the gap, of
      that size (``_SESSION_MATCH_BAND``, as ADR 0035 already uses) and in that
      direction. Alone it gives no ratio at all — only the market's reading of
      one, which is 10% out at its worst.

    More than one base change in the window (``_gap_window``) means the counts
    cannot say which is which, and the gap keeps its factor of 1.

    A **third** source, once the two agree, gets the last word on the *size*:
    where B3's own event feed also marks something in the window, and its own
    factor explains the tape's observed ratio *better than the grid's guess
    does*, the feed's factor is used instead of the candidate (#202). The feed
    is exact and dated where the grid is inference rounded to the nearest
    plausible fraction — ``_reconciled_ratio`` (ADR 0038) already prefers it
    outright when it reconciles with the filed move, and this is the same
    preference applied where it does not, because the filed move is exactly
    what a rounding issuance is expected to have dirtied.

    This is not the coincidence ADR 0037 already described (a plausible ratio
    near a tape event of a different size) — it is a gap still waiting on its
    *next* FRE reaching, through ``_gap_window``'s filing-lag margin, into a
    real, later, independently-confirmed action that belongs to that future
    gap. SOJA3 is the clean case: the feed and the tape agree with *each other*
    (1.049, 1.044 — 0.4% apart) on an event the grid's pick (1.154) is 10% from
    either. TRIS3 is the reason this prefers rather than vetoes: its candidate
    (1.923) is a real match ADR 0037 measured at 3% residual error, and the
    feed's own factor (2.0) is closer still to what the tape saw (6.1% vs
    9.7%) — a plain veto would have thrown away a working restatement instead
    of sharpening it. The preference only fires when the feed genuinely
    explains the tape *better*: DEXP3's December 2025 feed entry (1.125) is
    farther from that session's own reading (1.188) than the grid's guess is,
    so it is left exactly as before rather than swapped in on the strength of
    being a feed at all.
    """
    if earlier <= 0 or later <= 0 or earlier == later:
        return None
    if 1 / _SESSION_MATCH_BAND < later / earlier < _SESSION_MATCH_BAND:
        # Too small for either witness to tell from an issuance. The tape reads
        # the size only to ±25% (ADR 0035), so it cannot corroborate an action
        # smaller than its own error; and a 5% bonus is arithmetically the same
        # move as a 5% follow-on. Re-measured against a live witness (ADR 0045,
        # after ADR 0037's own CYRE3 evidence turned out to be a stale one): of
        # the 13 gaps this line alone blocks, some are real actions lost with the
        # floor, some would be corrected by the feed preference below were the
        # floor not standing in front of it (ADR 0047), and the rest stay the
        # coincidence ADR 0037 already described — with no cheap way to fully
        # sort them, the floor stays the safer default regardless.
        return None
    window = _gap_window(previous_year, year)
    inside = [c for c in changes if window[0] <= c.session <= window[1]]
    if len(inside) != 1:
        return None
    filed = later / earlier
    candidate = min(_PLAUSIBLE_RATIOS, key=lambda r: abs(r - filed))
    if abs(candidate - filed) / filed > _WITNESS_BAND:
        return None
    observed = inside[0].ratio
    if (observed > 1) != (candidate > 1) or not _is_same_size(candidate, observed):
        return None
    feed_product = Decimal(1)
    feed_found = False
    for action in exchange:
        if window[0] <= action.effective <= window[1] and action.ratio > 0:
            feed_product *= action.ratio
            feed_found = True
    if (
        feed_found
        and (feed_product > 1) == (observed > 1)
        and abs(feed_product - observed) < abs(candidate - observed)
    ):
        return feed_product
    return candidate


def _compounded(actions: Sequence[CorporateAction]) -> Decimal:
    ratio = Decimal(1)
    for action in actions:
        if action.ratio is not None:
            ratio *= action.ratio
    return ratio


def restatement_factors(
    issued_by_year: Mapping[int, Decimal],
    composition_units: Sequence[Decimal] = (),
    actions: Sequence[CorporateAction] = (),
    changes: Sequence[BaseChange] = (),
    exchange: Sequence[ExchangeAction] = (),
) -> dict[int, Decimal]:
    """The factor that restates each year's counts onto the latest year's base.

    ``actions`` are the corporate actions the company **declared** to CVM, and
    they are consulted first: a declared ratio is a fact, while the ratio between
    two filed counts is a guess that also moves on issuances and cancellations.
    Where a year's count starts a declared action, that action's ratio is the
    step; the inference below is the fallback for the years and companies CVM's
    file does not reach (it stops after the 2023 FRE).


    The closed-year closing-share history is split-adjusted (ADR 0027): a year
    that predates a split/bonus/grupamento has its counts multiplied forward so
    the VPA and capitalization series stay on the same base as B3 prices.
    CPC 41 LPA carries its own retrospective adjustment in the filed disclosure
    and does not consume these counts (ADR 0054).

    Consecutive filed years whose ratio is *not* clean (a real issuance, a
    buyback cancellation) contribute factor 1: those shares moved between owners,
    and restating them would rewrite a dilution as a corporate action. The latest
    year is the base and always maps to 1.

    ``composition_units`` — the units-scale composition totals in date order —
    recovers the split the FRE hides when it combines a split with a same-year
    cancellation (ADR 0028): a dirty but *share-increasing* FRE ratio is retried
    against the composition, where the split reads clean. It is only ever consulted
    for such ratios, so a clean FRE ratio (BBAS3, LREN3's bonus, SANEPAR) and a
    share-*decreasing* one (a cancellation) behave exactly as before.
    """
    ratios = {
        step.year: step.ratio
        for step in _filed_steps(
            issued_by_year, composition_units, actions, changes, exchange
        )
    }
    factors: dict[int, Decimal] = {}
    running = Decimal(1)
    for year in sorted(issued_by_year, reverse=True):
        factors[year] = running
        # The step keyed on ``year`` is the one that moved the base *into* it, so
        # it belongs to every older year and to none from here on.
        running *= ratios.get(year, Decimal(1))
    return factors


@dataclass(frozen=True, slots=True)
class RestatementStep:
    """One share-base move, dated: everything quoted before it is restated by it."""

    effective: date
    ratio: Decimal


# How closely an exchange-published factor must match a step's ratio to be the
# same event. Both sides are exact small rationals — a 10% bonus is 1.1 on either
# — so the margin only absorbs the count-derived side's trailing digits.
_EXCHANGE_MATCH_TOLERANCE = Decimal("1e-9")

# How far an exchange action may sit from where the chain placed the step and
# still be it. An undated step is parked on a filing year that can lag the event
# by a full year (BBAS3's April-2024 split is reported by the 2023 FRE), and a
# declared one carries an approval that precedes the ex date by weeks. Eighteen
# months covers both; beyond it, a matching ratio is more likely a *different*
# action of the same size — a company that pays a 10% bonus every year has one
# every year.
_EXCHANGE_MATCH_MONTHS = 18
_EXCHANGE_MATCH_DAYS = _EXCHANGE_MATCH_MONTHS * 31


@dataclass(frozen=True, slots=True)
class ExchangeAction:
    """One corporate action as **B3** publishes it: a factor and the day it bit.

    No share counts, which is what separates it from a ``CorporateAction`` — it
    cannot anchor itself on a filed count, so it never introduces a ratio of its
    own. What it has and CVM does not is ``effective``: the first session quoted
    on the new base, one day after the last session quoted on the old one
    (B3's ``lastDatePrior``). CVM files the *approval*, which precedes the
    market's repricing by weeks — BBAS3's 2024 split was approved on 2 February
    and traded split from 16 April.
    """

    effective: date
    approval_date: str  # ISO ``YYYY-MM-DD``; groups the legs of one composite
    ratio: Decimal


@dataclass(frozen=True, slots=True)
class BaseChange:
    """A session on which the exchange's own tape says the share base moved.

    Read off the price series itself: B3 numbers each paper's "estado de direito
    vigente" and increments it on the first session quoted on the new base, so a
    corporate action is dated by the very file the price is divided out of.

    ``ratio`` is what the *market* did across that session, not what was
    declared — the close before over the close after. It carries the day's own
    move with it, so it identifies an action's size without ever stating it: the
    ratio a step is restated by stays the one the counts anchored.

    ``seam`` marks the one kind the tape does not mark itself: the session a
    security changed trading code, where B3 restarts the rights state from
    scratch and an action executed that day leaves no ``ESPECI`` behind (ADR
    0043). It is kept apart because it is the only witness a stranded
    declaration may lean on — every other base change is already reachable
    through the counts, and leaning on those double-counts what they carry.
    """

    session: date
    ratio: Decimal
    seam: bool = False


# How far an observed price ratio may sit from a declared one and still be the
# same event. Measured over 107 pairs where both sources name the action: the
# deviation is 1.5% at the median, 3.5% at the ninth decile and 10.3% at its
# worst (GFSA3's 2025 grupamento, on a day the share moved 10% by itself). The
# band is twice that worst case, and still an order of magnitude short of the
# confusions it exists to reject — a 10% bonus against a 1:10 grupamento.
_SESSION_MATCH_BAND = Decimal("1.25")

# How long after its approval an action may still take effect. CVM files the
# board's approval and the market reprices weeks later — BBAS3's 2 February 2024
# split traded split on 16 April. Six months covers every pair measured.
_APPROVAL_TO_EX_DAYS = 180


def _is_same_event(step: RestatementStep, action: ExchangeAction) -> bool:
    """Whether an exchange action is the step the chain already found.

    Matched on the **ratio**, never on the date: the ratio is the fact both
    sources agree about, and the date is the thing being fixed.
    """
    return (
        abs(action.ratio - step.ratio) <= abs(step.ratio) * _EXCHANGE_MATCH_TOLERANCE
        and abs((action.effective - step.effective).days) <= _EXCHANGE_MATCH_DAYS
    )


def _redated(
    timeline: Sequence[RestatementStep], exchange: Sequence[ExchangeAction]
) -> list[RestatementStep]:
    """``timeline`` with each step moved onto the exchange's date where one fits.

    A date is taken only where the pairing is unambiguous **in both directions**:
    one action for that step, and one step for that action. A company that pays a
    10% bonus every year offers several candidates of the same size for any step
    of 1.1, and an action falling between two filing years could belong to either
    — in both cases choosing would be guessing at exactly the fact in question,
    so the step keeps the date the counts gave it.
    """
    grouped = _grouped(exchange)
    pairs = [
        (index, action)
        for index, step in enumerate(timeline)
        for action in grouped
        if _is_same_event(step, action)
    ]
    per_step = Counter(index for index, _action in pairs)
    per_action = Counter(action for _index, action in pairs)
    redated = list(timeline)
    for index, action in pairs:
        if per_step[index] == 1 and per_action[action] == 1:
            redated[index] = RestatementStep(action.effective, timeline[index].ratio)
    return redated


def _session_dated(
    timeline: Sequence[RestatementStep],
    windows: Sequence[tuple[date, date]],
    changes: Sequence[BaseChange],
) -> list[RestatementStep]:
    """``timeline`` with each step moved onto the session its base actually moved.

    Where ``_redated`` matches an exchange action on its *ratio* — both sides
    state one exactly — this matches on **when and roughly how much**, because
    the tape publishes the day and only the market's own reading of the size.

    A candidate is taken when it falls inside the step's window, its observed
    ratio is within ``_SESSION_MATCH_BAND`` of the declared one, and the pairing
    is unambiguous in both directions. The window is what a step can honestly
    claim to know: an approval is followed by its ex date within months, while an
    inferred step knows only that the base had moved by the next filing — and the
    FRE reports an action a year late, which is how BBAS3's April 2024 split came
    to be parked on 2023-01-01.
    """
    pairs = [
        (index, change)
        for index, step in enumerate(timeline)
        for change in changes
        if windows[index][0] <= change.session <= windows[index][1]
        and _is_same_size(step.ratio, change.ratio)
    ]
    per_step = Counter(index for index, _change in pairs)
    per_change = Counter(change for _index, change in pairs)
    dated = list(timeline)
    for index, change in pairs:
        if per_step[index] == 1 and per_change[change] == 1:
            dated[index] = RestatementStep(change.session, timeline[index].ratio)
    return dated


def _is_same_size(declared: Decimal, observed: Decimal) -> bool:
    """Whether a session's price ratio is the declared ratio plus a day's trading."""
    if declared <= 0 or observed <= 0:
        return False
    return 1 / _SESSION_MATCH_BAND <= observed / declared <= _SESSION_MATCH_BAND


def _window(step: RestatementStep, declared: bool) -> tuple[date, date]:
    """The span in which a step's true effective session can lie.

    A declared step is dated by its approval, and the market reprices after it,
    never before. An inferred one is parked on the first day of the filing year
    that *reported* the move, which the filing may report a year after it
    happened — so the span runs to the end of the following year.
    """
    if declared:
        return step.effective, step.effective + timedelta(days=_APPROVAL_TO_EX_DAYS)
    return step.effective, date(step.effective.year + 1, 12, 31)


def _grouped(exchange: Sequence[ExchangeAction]) -> list[ExchangeAction]:
    """One action per approval date, its legs compounded.

    B3 files a composite action as two rows sharing an approval date — VIVT3's
    2025 action is a x80 split and a x0.025 grupamento, which is the x2 the market
    saw and the x2 the counts moved by. Matched leg by leg it would be neither.
    The group's date is its **latest** ``effective``: the legs of one action take
    effect together, and a straggler date would cut the price series early.
    """
    by_approval: dict[str, list[ExchangeAction]] = {}
    for action in exchange:
        by_approval.setdefault(action.approval_date, []).append(action)
    grouped: list[ExchangeAction] = []
    for approval, legs in by_approval.items():
        ratio = Decimal(1)
        for leg in legs:
            ratio *= leg.ratio
        grouped.append(
            ExchangeAction(
                effective=max(leg.effective for leg in legs),
                approval_date=approval,
                ratio=ratio,
            )
        )
    return grouped


def restatement_timeline(
    issued_by_year: Mapping[int, Decimal],
    composition_units: Sequence[Decimal] = (),
    actions: Sequence[CorporateAction] = (),
    changes: Sequence[BaseChange] = (),
    exchange: Sequence[ExchangeAction] = (),
) -> tuple[RestatementStep, ...]:
    """The same restatement as ``restatement_factors``, resolved to dates.

    The counts are a yearly series, so a yearly factor is all they can use. A
    price is a *daily* one, and a corporate action lands on a day: the sessions
    either side of it are quoted on different share bases, and averaging them
    before restating them mixes the two (ADR 0033). This is what lets the price
    side split a year where the count side cannot.

    Four sources of a date, in order of how well they know it:

    * ``exchange`` — B3's published event feed, which states the session the new
      base started trading on *and* an exact factor to match it on (ADR 0034).
    * ``changes`` — the same session, read off the price series itself: B3
      numbers each paper's rights state and increments it on the first session
      quoted on the new base (ADR 0035). It knows the day exactly and the size
      only as the market read it, so it is matched by window and magnitude —
      which is why it comes second, not first. It is also the *complete* one:
      the feed lists one Bradesco bonus where the tape carries eight.
    * a **declared** action — CVM's approval date, weeks before the market
      repriced.
    * none of them — the first day of the later filing year, which is exactly
      where the per-year factor already put it. Inference therefore behaves as it
      always did, and a date is only ever improved, never invented.

    Neither exchange source contributes a **ratio**: neither has a share count to
    anchor one on, and a factor applied where the counts saw nothing move is how
    a single split becomes nine (#174). They move a date the chain already has.
    """
    timeline: list[RestatementStep] = []
    windows: list[tuple[date, date]] = []
    for step in _filed_steps(
        issued_by_year, composition_units, actions, changes, exchange
    ):
        dated = [
            RestatementStep(approved, ratio)
            for action in step.declared
            if (approved := action.approved_on) is not None
            and (ratio := action.ratio) is not None
        ]
        # All or nothing per step: a half-dated chain would apply one action on
        # its own date and its sibling on the year boundary, which is neither
        # reading of the step and cannot compound back to its ratio.
        if len(dated) == len(step.declared) and dated:
            timeline.extend(dated)
            windows.extend(_window(entry, declared=True) for entry in dated)
        else:
            inferred = RestatementStep(date(step.year, 1, 1), step.ratio)
            timeline.append(inferred)
            windows.append(_window(inferred, declared=False))
    redated = _redated(timeline, exchange)
    # Only the steps the feed did not reach are offered to the tape. A step it
    # already moved is left out of the matching entirely rather than merely
    # ignored afterwards: it sits on the very session it would match, and would
    # make that session look contested to the step that still needs it.
    pending = [index for index, entry in enumerate(redated) if entry == timeline[index]]
    for index, moved in zip(
        pending,
        _session_dated(
            [redated[index] for index in pending],
            [windows[index] for index in pending],
            changes,
        ),
        strict=True,
    ):
        redated[index] = moved
    return tuple(sorted(redated, key=lambda s: s.effective))


def factor_at(timeline: Sequence[RestatementStep], session: date) -> Decimal:
    """What a price quoted on ``session`` is divided by to reach today's base."""
    factor = Decimal(1)
    for step in timeline:
        if step.effective > session:
            factor *= step.ratio
    return factor


def average_factor(
    timeline: Sequence[RestatementStep], sessions: Sequence[SessionClose]
) -> Decimal:
    """The single factor that restates a *year's average* price, session-weighted.

    The year average is one number, so it takes one divisor — but the sessions it
    averages do not all sit on the same base. This returns the divisor that yields
    the mean of the restated closes, which is the quantity a vendor's back-adjusted
    series publishes: ``Σp / Σ(p/g)``, so that ``avg / factor == mean(p/g)``.

    ``1`` when there is nothing to weigh: a caller holding an average but no
    sessions behind it has to fall back to the year-level factor itself.
    """
    traded = sum((s.close for s in sessions), Decimal(0))
    restated = sum(
        (s.close / factor_at(timeline, s.session) for s in sessions), Decimal(0)
    )
    if traded <= 0 or restated <= 0:
        return Decimal(1)
    return traded / restated
