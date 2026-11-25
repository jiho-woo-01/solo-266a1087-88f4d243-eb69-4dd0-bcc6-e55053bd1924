"""Domain rules for sealing weighings and reviewing a randomisation.

The rules implemented here are deliberately independent of Flask/SQLite so
they can be tested in isolation:

* A weighing block has two equal-area plots, identified by plot number and
  carrying a whole-gram weight in ``0..10000``.  An empty weight means the
  plot was not weighed.
* A block with one or both weights missing is excluded; a block is eligible
  only when both weights are present.
* Sealing is only possible while at least one block is eligible.
* The randomisation file must pair, inside every eligible block, exactly one
  candidate and one control plot.  Plots of excluded blocks are not checked.
* The reported effect is the average of ``candidate - control`` over eligible
  blocks.  The two-sided randomisation test re-signs every block
  independently; a permutation is a hit when the absolute mean difference is
  at least the observed absolute mean difference.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
from array import array
from dataclasses import dataclass
from decimal import Decimal, localcontext
from math import gcd
import sys
from typing import Iterable, Mapping, Sequence

MAX_BLOCKS = 60
MIN_WEIGHT = 0
MAX_WEIGHT = 10000
PLOTS_PER_BLOCK = 2

CONTROL_TOKENS = {"control", "ck", "check", "对照", "對照"}


class ReviewError(Exception):
    """A user-facing validation/processing error."""


# ---------------------------------------------------------------------------
# CSV parsing helpers
# ---------------------------------------------------------------------------


def _sniff_header_delimiter(text: str) -> str:
    """Pick the delimiter from the first non-blank line, preferring commas.

    ``csv.Sniffer`` guesses from the whole sample and can be fooled by commas
    inside quoted variety names; the header line is unambiguous in practice.
    """
    candidates = [",", ";", "\t"]
    for line in text.splitlines():
        if line.strip():
            break
    else:
        return ","
    best, best_fields = ",", -1
    for delimiter in candidates:
        try:
            fields = next(csv.reader([line], delimiter=delimiter), [])
        except csv.Error:
            continue
        if len(fields) > best_fields:
            best, best_fields = delimiter, len(fields)
    return best


def _read_rows(raw: bytes) -> list[tuple[int, dict[str, str]]]:
    """Decode an uploaded CSV into ``(line_number, lower-cased header row)``.

    Accepts UTF-8 with optional BOM.  Column order is irrelevant; headers are
    stripped and lower-cased.  Completely empty lines are ignored.
    """
    if not raw:
        raise ReviewError("文件为空。")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        # Excel on a Chinese system often saves CSV as GBK/GB18030.
        try:
            text = raw.decode("gb18030")
        except UnicodeDecodeError:
            raise ReviewError("文件必须是 UTF-8 或 GB18030 编码的 CSV。") from None
    delimiter = _sniff_header_delimiter(text)
    reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter)
    rows: list[tuple[int, dict[str, str]]] = []
    header: list[str] | None = None
    for raw_row in reader:
        line_no = reader.line_num
        cells = [c.strip() for c in raw_row]
        if not any(cells):
            continue
        if header is None:
            header = [c.lower().lstrip("﻿") for c in cells]
            if len(set(header)) != len(header):
                raise ReviewError(f"第 {line_no} 行表头存在重复列。")
            continue
        if len(cells) > len(header):
            extra = [c for c in cells[len(header):] if c]
            if extra:
                raise ReviewError(f"第 {line_no} 行字段多于表头。")
            cells = cells[: len(header)]
        cells += [""] * (len(header) - len(cells))
        rows.append((line_no, dict(zip(header, cells))))
    if header is None:
        raise ReviewError("CSV 缺少表头。")
    if not rows:
        raise ReviewError("CSV 没有数据行。")
    return rows


def _pick_column(header: Iterable[str], aliases: Sequence[str], what: str) -> str:
    present = set(header)
    matches = [a for a in aliases if a in present]
    if not matches:
        raise ReviewError(f"{what}缺少列：{aliases[0]}。")
    if len(matches) > 1:
        raise ReviewError(f"{what}的列 {', '.join(matches)} 含义重复。")
    return matches[0]


def _nonempty(value: str, line_no: int, label: str) -> str:
    key = value.strip()
    if not key:
        raise ReviewError(f"第 {line_no} 行{label}为空。")
    return key


def _parse_weight(value: str, line_no: int) -> int | None:
    # Thousands separators are common in spreadsheet exports; strip them.
    text_value = value.replace(",", "").replace("，", "").strip()
    if not text_value:
        return None
    normalized = text_value[1:] if text_value[0] in "+-" else text_value
    if not normalized.isdigit():
        raise ReviewError(f"第 {line_no} 行重量必须是整克数：{value!r}。")
    weight = int(text_value)
    if not MIN_WEIGHT <= weight <= MAX_WEIGHT:
        raise ReviewError(
            f"第 {line_no} 行重量 {weight} 超出 {MIN_WEIGHT}～{MAX_WEIGHT} 克。"
        )
    return weight


WEIGHING_ALIASES = {
    "block": ("block", "区组", "区组编号"),
    "plot": ("plot", "plot_no", "plotno", "小区", "小区号"),
    "weight": ("weight", "重量", "weight_g", "克重"),
}


def parse_weight_blocks(raw: bytes) -> list[dict]:
    """Parse the weighing CSV.

    Expected columns (case-insensitive, any order):
    ``block, plot, weight`` -- one row per plot, two rows per block.
    An empty weight cell means the plot was not weighed.

    Returns blocks in upload order; each block is
    ``{"block", "complete", "plots": [{"plot", "weight"}]}`` where weight is
    ``int | None``.
    """
    rows = _read_rows(raw)
    header = rows[0][1].keys()
    cols = {
        field: _pick_column(header, aliases, "称重文件")
        for field, aliases in WEIGHING_ALIASES.items()
    }

    by_block: dict[str, dict] = {}
    order: list[str] = []
    seen_plots: set[str] = set()
    for line_no, row in rows:
        block = _nonempty(row[cols["block"]], line_no, "区组编号")
        plot = _nonempty(row[cols["plot"]], line_no, "小区号")
        if plot in seen_plots:
            raise ReviewError(f"小区号 {plot} 重复出现（第 {line_no} 行）。")
        seen_plots.add(plot)
        weight = _parse_weight(row[cols["weight"]], line_no)
        if block not in by_block:
            by_block[block] = {"block": block, "plots": []}
            order.append(block)
        bucket = by_block[block]
        if len(bucket["plots"]) >= PLOTS_PER_BLOCK:
            raise ReviewError(f"区组 {block} 超过两块小区（第 {line_no} 行）。")
        bucket["plots"].append({"plot": plot, "weight": weight})

    if len(order) > MAX_BLOCKS:
        raise ReviewError(f"最多 {MAX_BLOCKS} 个区组，收到 {len(order)} 个。")

    blocks = []
    for name in order:
        bucket = by_block[name]
        if len(bucket["plots"]) != PLOTS_PER_BLOCK:
            raise ReviewError(f"区组 {name} 必须有正好两块小区。")
        blocks.append(
            {
                "block": name,
                "complete": all(p["weight"] is not None for p in bucket["plots"]),
                "plots": bucket["plots"],
            }
        )
    return blocks


ALLOCATION_ALIASES = {
    "block": ("block", "区组", "区组编号"),
    "plot": ("plot", "plot_no", "plotno", "小区", "小区号"),
    "variety": ("variety", "品种", "品种名称"),
}


def parse_allocation(raw: bytes) -> dict[str, dict]:
    """Parse the randomisation CSV into ``plot -> {block, variety}``.

    Required columns are ``plot`` and ``variety``; ``block`` is optional and,
    when present, is cross-checked against the weighing file.  The variety
    cell ``control``/``ck``/``对照`` marks the control; any other non-empty
    value is the candidate.
    """
    rows = _read_rows(raw)
    header = rows[0][1].keys()
    cols = {}
    for field, aliases in ALLOCATION_ALIASES.items():
        present = [a for a in aliases if a in set(header)]
        if not present:
            if field == "block":
                continue
            raise ReviewError(f"分配文件缺少列：{aliases[0]}。")
        if len(present) > 1:
            raise ReviewError(f"分配文件的列 {', '.join(present)} 含义重复。")
        cols[field] = present[0]

    allocation: dict[str, dict] = {}
    for line_no, row in rows:
        plot = _nonempty(row[cols["plot"]], line_no, "小区号")
        variety = _nonempty(row[cols["variety"]], line_no, "品种")
        block = row[cols["block"]].strip() if "block" in cols else None
        if plot in allocation:
            raise ReviewError(f"分配文件中小号 {plot} 重复出现（第 {line_no} 行）。")
        allocation[plot] = {"block": block or None, "variety": variety}
    return allocation


def is_control(variety: str) -> bool:
    return variety.strip().lower() in CONTROL_TOKENS


# ---------------------------------------------------------------------------
# Review computation
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class BlockOutcome:
    block: str
    included: bool
    reason: str
    candidate_plot: str | None = None
    candidate_weight: int | None = None
    control_plot: str | None = None
    control_weight: int | None = None

    @property
    def difference(self) -> int | None:
        if not self.included:
            return None
        assert self.candidate_weight is not None and self.control_weight is not None
        return self.candidate_weight - self.control_weight


@dataclass(frozen=True)
class ReviewResult:
    blocks: list[BlockOutcome]
    hits: int
    total: int
    mean_difference: Decimal
    observed_abs_sum: int

    @property
    def included(self) -> list[BlockOutcome]:
        return [b for b in self.blocks if b.included]

    @property
    def excluded(self) -> list[BlockOutcome]:
        return [b for b in self.blocks if not b.included]


def included_blocks(weighing: Sequence[Mapping]) -> list[dict]:
    """The locked inclusion list: blocks whose two weights were both taken."""
    return [block for block in weighing if block["complete"]]


def digest_blocks(weighing: Sequence[Mapping]) -> str:
    canonical = json.dumps(weighing, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def review_blocks(
    weighing: Sequence[Mapping],
    allocation: Mapping[str, Mapping],
) -> ReviewResult:
    """Check the allocation against the sealed sample and count hits.

    Raises :class:`ReviewError` when the allocation does not give every
    eligible block exactly one candidate and one control plot, when a plot is
    missing, or when a plot's declared block disagrees with the weighing.
    """
    outcomes: list[BlockOutcome] = []
    for entry in weighing:
        block = entry["block"]
        plots = entry["plots"]
        if not entry["complete"]:
            missing = [p["plot"] for p in plots if p["weight"] is None]
            outcomes.append(
                BlockOutcome(
                    block=block,
                    included=False,
                    reason="漏称：" + "、".join(missing),
                )
            )
            continue

        assigned = []
        for plot in plots:
            info = allocation.get(plot["plot"])
            if info is None:
                raise ReviewError(f"分配文件缺少小区 {plot['plot']}（区组 {block}）。")
            declared_block = info.get("block")
            if declared_block and declared_block != block:
                raise ReviewError(
                    f"小区 {plot['plot']} 在分配文件中属于区组 {declared_block}，"
                    f"与称重文件的区组 {block} 不一致。"
                )
            assigned.append((plot, info["variety"]))

        controls = [(p, v) for p, v in assigned if is_control(v)]
        candidates = [(p, v) for p, v in assigned if not is_control(v)]
        if len(controls) != 1 or len(candidates) != 1:
            names = "、".join(v for _, v in assigned)
            raise ReviewError(
                f"区组 {block} 必须恰有一个对照和一个新品种，实为：{names}。"
            )
        (cplot, _), (tplot, _) = controls[0], candidates[0]
        outcomes.append(
            BlockOutcome(
                block=block,
                included=True,
                reason="",
                candidate_plot=tplot["plot"],
                candidate_weight=tplot["weight"],
                control_plot=cplot["plot"],
                control_weight=cplot["weight"],
            )
        )

    included = [o for o in outcomes if o.included]
    if not included:
        raise ReviewError("没有完整区组，无法计算。")

    diffs = [int(o.difference) for o in included if o.difference is not None]
    hits, total = count_hits(diffs)
    diff_sum = sum(diffs)
    mean = format_decimal_fraction(diff_sum, len(diffs))
    return ReviewResult(
        blocks=outcomes,
        hits=hits,
        total=total,
        mean_difference=mean,
        observed_abs_sum=abs(diff_sum),
    )


# ---------------------------------------------------------------------------
# Exact two-sided randomisation count
# ---------------------------------------------------------------------------


def count_hits(differences: Sequence[int]) -> tuple[int, int]:
    """Return ``(hits, total)`` for the sign-flip randomisation test.

    Each included block may swap candidate/control independently, so the
    reference set is the ``2**n`` sign patterns of the observed per-block
    differences ``d_i``.  A pattern is a hit when
    ``|sum(s_i * d_i)| >= |sum(d_i)|``; ties count as hits.

    The count is exact and never enumerates the ``2**n`` patterns.  Because
    flipping ``s_i`` for a single block is a bijection, the distribution of
    ``sum(s_i * d_i)`` depends only on ``|d_i|``; it is the subset-sum
    distribution of the absolute differences.  We therefore build the
    polynomial ``prod(1 + z**|d_i|)``, whose coefficients count subsets by
    their sum ``x``.  With ``A = sum |d_i|`` and observed ``D = sum d_i``,
    ``sum(s_i * d_i) = A - 2x`` for the negated subset; a pattern hits iff
    ``|A - 2x| >= |D|``, i.e. ``x <= (A - |D|)/2`` or
    ``x >= (A + |D|)/2``.  Counting coefficients in those two tails gives the
    exact answer.

    The polynomial is evaluated by packing every coefficient into a
    fixed-width slot of one Python big integer, so the work is a handful of
    large shifts/additions rather than a loop over ``2**n`` allocations.
    A coefficient is at most ``2**n <= 2**60``, so 64-bit slots cannot carry
    into each other; the packed value is at most ~5.8 MB for ``n = 60`` with
    every ``|d_i| = 10000``.
    """
    n = len(differences)
    if n == 0:
        raise ReviewError("没有可检验的区组。")
    total = 1 << n
    diffs = [int(d) for d in differences]
    observed = sum(diffs)
    if observed == 0:
        # Symmetric around the observed difference; every allocation is a hit.
        return total, total

    g = 0
    for d in diffs:
        g = gcd(g, abs(d))
    if g > 1:
        diffs = [d // g for d in diffs]
        observed //= g

    abs_diffs = [abs(d) for d in diffs]
    span = sum(abs_diffs)

    packed = 1
    for width in abs_diffs:
        packed = (packed << (64 * width)) + packed

    slots = span + 1
    raw = packed.to_bytes((packed.bit_length() + 7) // 8 or 1, "little")
    raw = raw.ljust(slots * 8, b"\0")
    coeffs = array("Q")
    coeffs.frombytes(raw[: slots * 8])
    if sys.byteorder != "little":
        coeffs.byteswap()

    # (A - |D|)/2 and (A + |D|)/2 have the same parity as A and D.
    low_limit = (span - abs(observed)) // 2
    high_start = (span + abs(observed)) // 2
    hits = sum(coeffs[: low_limit + 1]) + sum(coeffs[high_start:])
    return int(hits), total


def format_decimal_fraction(numerator: int, denominator: int) -> Decimal:
    """Exact decimal with 6 places; only used for display."""
    with localcontext() as ctx:
        ctx.prec = 30
        return (Decimal(numerator) / Decimal(denominator)).quantize(Decimal("0.000001"))


def format_p_value(hits: int, total: int) -> str:
    """Human-readable ``hits / total`` without losing exactness.

    Small values are shown in scientific notation so a tiny but non-zero tail
    probability never prints as a misleading ``0``.
    """
    with localcontext() as ctx:
        ctx.prec = 8
        value = Decimal(hits) / Decimal(total)
    if value == 0:
        return "0"
    if value >= Decimal("0.0001"):
        return format(value.normalize(), "f")
    return format(value, ".4E")


def report_payload(result: ReviewResult, digest: str) -> dict:
    """Serialisable form of a review, stored once per experiment."""
    return {
        "seal_digest": digest,
        "hits": str(result.hits),
        "total": str(result.total),
        "p_value": format_p_value(result.hits, result.total),
        "observed_abs_sum": result.observed_abs_sum,
        "mean_difference": str(result.mean_difference),
        "blocks": [
            {
                "block": b.block,
                "included": b.included,
                "reason": b.reason,
                "candidate_plot": b.candidate_plot,
                "candidate_weight": b.candidate_weight,
                "control_plot": b.control_plot,
                "control_weight": b.control_weight,
                "difference": b.difference,
            }
            for b in result.blocks
        ],
    }
