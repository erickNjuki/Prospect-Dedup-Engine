"""
dedup.py — CLI tool to deduplicate B2B lead lists.

Usage:
    python dedup.py --input leads.csv --output clean_leads.csv --report report.csv
    python dedup.py --input leads.xlsx --output clean.xlsx --report report.csv \\
        --review review.csv --default-country KE --threshold 0.88

Deduplication passes (in order):
  1. EMAIL   normalised email match (case, +tags, Gmail dots)
  2. DOMAIN  same company domain + fuzzy company name (free-mail domains skipped)
  3. PHONE   normalised phone match

For DOMAIN and PHONE matches, if BOTH records carry a contact name the names
must also match — so two colleagues at acme.com, or everyone sharing a
switchboard number, are not collapsed into one lead.

For each duplicate group the most complete record (most filled fields,
ties -> earliest row) is kept as MASTER. Blank master fields are filled in
from its duplicates unless --no-merge is given.
"""

from __future__ import annotations

import argparse
import logging
import re
import sys
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path

import pandas as pd

from utils import (
    BLANK_TOKENS,
    FREE_EMAIL_DOMAINS,
    HAVE_PHONENUMBERS,
    HAVE_RAPIDFUZZ,
    clean_company,
    clean_person,
    iter_similar_pairs,
    normalize_email,
    normalize_phone,
    person_names_compatible,
)

log = logging.getLogger("dedup")

REASON_PRIORITY = {"EMAIL": 0, "DOMAIN": 1, "PHONE": 2}

# Tried in order when --name-col is not given.
NAME_COLUMN_CANDIDATES = [
    ("first_name", "last_name"),
    ("firstname", "lastname"),
    ("first", "last"),
    ("full_name",),
    ("contact_name",),
    ("name",),
    ("contact",),
]

REPORT_COLUMNS = [
    "group_id", "master_id", "master_email", "master_company",
    "duplicate_id", "duplicate_email", "duplicate_company",
    "reason", "score", "matched_with_id", "fields_merged_into_master",
]
REVIEW_COLUMNS = [
    "id_a", "email_a", "company_a", "id_b", "email_b", "company_b", "score",
]


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

@dataclass
class Config:
    threshold: float = 0.85          # DOMAIN pass auto-merge score
    review_threshold: float = 0.75   # DOMAIN pass "ask a human" score
    name_threshold: float = 0.85     # person-name agreement score
    default_country: str | None = None
    merge_fields: bool = True
    email_col: str = "email"
    company_col: str = "company"
    phone_col: str = "phone"
    id_col: str = "id"
    name_cols: list[str] | None = None
    extra_free_domains: set[str] = field(default_factory=set)


@dataclass
class Result:
    output: pd.DataFrame          # all rows, with _status / _group_id / _dup_reason
    report: pd.DataFrame
    review: pd.DataFrame
    reason_counts: Counter

    @property
    def clean(self) -> pd.DataFrame:
        masters = self.output[self.output["_status"] == "MASTER"]
        return masters.drop(columns=["_status", "_group_id", "_dup_reason"])


# ---------------------------------------------------------------------------
# Union-find
# ---------------------------------------------------------------------------

class UnionFind:
    def __init__(self, n: int):
        self.parent = list(range(n))
        self.rank = [0] * n

    def find(self, x: int) -> int:
        root = x
        while self.parent[root] != root:
            root = self.parent[root]
        while self.parent[x] != root:  # path compression
            self.parent[x], x = root, self.parent[x]
        return root

    def union(self, a: int, b: int) -> bool:
        ra, rb = self.find(a), self.find(b)
        if ra == rb:
            return False
        if self.rank[ra] < self.rank[rb]:
            ra, rb = rb, ra
        self.parent[rb] = ra
        if self.rank[ra] == self.rank[rb]:
            self.rank[ra] += 1
        return True


# ---------------------------------------------------------------------------
# Column handling
# ---------------------------------------------------------------------------

def _col_key(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", str(name).lower())


def resolve_column(df: pd.DataFrame, wanted: str | None) -> str | None:
    """Find a column ignoring case/spaces/punctuation ("E-mail" == "email")."""
    if not wanted:
        return None
    if wanted in df.columns:
        return wanted
    key = _col_key(wanted)
    for col in df.columns:
        if _col_key(col) == key:
            return col
    return None


def resolve_name_columns(df: pd.DataFrame, cfg: Config) -> list[str]:
    if cfg.name_cols:
        cols = [resolve_column(df, c) for c in cfg.name_cols]
        missing = [c for c, r in zip(cfg.name_cols, cols) if r is None]
        if missing:
            raise ValueError(f"Name column(s) not found: {', '.join(missing)}")
        return cols
    for candidate in NAME_COLUMN_CANDIDATES:
        cols = [resolve_column(df, c) for c in candidate]
        if all(cols):
            return cols
    return []


def _column_or_blank(df: pd.DataFrame, col: str | None) -> pd.Series:
    return df[col] if col else pd.Series("", index=df.index, dtype=str)


# ---------------------------------------------------------------------------
# Core
# ---------------------------------------------------------------------------

def deduplicate(df: pd.DataFrame, cfg: Config | None = None) -> Result:
    """Run all passes on a DataFrame of strings and return the results."""
    cfg = cfg or Config()
    df = df.reset_index(drop=True).fillna("").astype(str)
    n = len(df)
    user_cols = list(df.columns)

    email_col = resolve_column(df, cfg.email_col)
    company_col = resolve_column(df, cfg.company_col)
    phone_col = resolve_column(df, cfg.phone_col)
    id_col = resolve_column(df, cfg.id_col)
    name_cols = resolve_name_columns(df, cfg)

    if not email_col and not phone_col:
        raise ValueError(
            f"Neither an email column ('{cfg.email_col}') nor a phone column "
            f"('{cfg.phone_col}') was found. Columns: {', '.join(user_cols)}"
        )
    for label, wanted, got in (
        ("email", cfg.email_col, email_col),
        ("company", cfg.company_col, company_col),
        ("phone", cfg.phone_col, phone_col),
    ):
        if not got:
            log.warning("No '%s' column found — %s matching disabled.", wanted, label)
    log.info(
        "Columns: email=%s company=%s phone=%s id=%s name=%s",
        email_col, company_col, phone_col, id_col, "+".join(name_cols) or "-",
    )

    # --- Normalise once -----------------------------------------------------
    t0 = time.perf_counter()
    email_n = _column_or_blank(df, email_col).map(normalize_email).tolist()
    domain = [e.partition("@")[2] for e in email_n]
    company_n = _column_or_blank(df, company_col).map(clean_company).tolist()
    phone_n = (
        _column_or_blank(df, phone_col)
        .map(lambda p: normalize_phone(p, cfg.default_country))
        .tolist()
    )
    if name_cols:
        person_raw = df[name_cols].apply(lambda r: " ".join(r), axis=1)
    else:
        person_raw = pd.Series("", index=df.index)
    person_n = person_raw.map(clean_person).tolist()

    filled = ~df.apply(lambda c: c.str.strip().str.lower()).isin(BLANK_TOKENS)
    scores = filled.sum(axis=1).tolist()
    filled_np = filled.to_numpy()
    log.debug("Normalised %d rows in %.2fs", n, time.perf_counter() - t0)

    uf = UnionFind(n)
    edges: list[tuple[int, int, str, float]] = []

    def link(a: int, b: int, reason: str, score: float) -> None:
        if uf.union(a, b):
            edges.append((a, b, reason, score))

    def names_ok(a: int, b: int) -> bool:
        return person_names_compatible(person_n[a], person_n[b], cfg.name_threshold)

    # --- Pass 1: exact (normalised) email ----------------------------------
    by_email: dict[str, list[int]] = defaultdict(list)
    for i, e in enumerate(email_n):
        if e:
            by_email[e].append(i)
    for members in by_email.values():
        for m in members[1:]:
            link(members[0], m, "EMAIL", 1.0)

    # --- Pass 2: company domain + fuzzy company name -----------------------
    free = FREE_EMAIL_DOMAINS | {d.lower() for d in cfg.extra_free_domains}
    by_domain: dict[str, list[int]] = defaultdict(list)
    for i, d in enumerate(domain):
        if d and d not in free and company_n[i]:
            by_domain[d].append(i)

    review_pairs: list[tuple[int, int, float]] = []
    min_score = min(cfg.review_threshold, cfg.threshold)
    for members in by_domain.values():
        if len(members) < 2:
            continue
        names = [company_n[i] for i in members]
        for a, b, s in iter_similar_pairs(names, min_score):
            ia, ib = members[a], members[b]
            if uf.find(ia) == uf.find(ib) or not names_ok(ia, ib):
                continue
            if s >= cfg.threshold:
                link(ia, ib, "DOMAIN", s)
            else:
                review_pairs.append((ia, ib, s))

    # --- Pass 3: normalised phone -------------------------------------------
    by_phone: dict[str, list[int]] = defaultdict(list)
    for i, p in enumerate(phone_n):
        if p:
            by_phone[p].append(i)
    for members in by_phone.values():
        for x in range(len(members)):
            for y in range(x + 1, len(members)):
                a, b = members[x], members[y]
                if uf.find(a) != uf.find(b) and names_ok(a, b):
                    link(a, b, "PHONE", 1.0)

    # --- Build groups ---------------------------------------------------------
    best_edge: dict[int, tuple[str, float, int]] = {}
    for a, b, reason, s in edges:
        for me, other in ((a, b), (b, a)):
            cur = best_edge.get(me)
            cand = (reason, s, other)
            if cur is None or (REASON_PRIORITY[reason], -s) < (REASON_PRIORITY[cur[0]], -cur[1]):
                best_edge[me] = cand

    groups: dict[int, list[int]] = defaultdict(list)
    for i in range(n):
        groups[uf.find(i)].append(i)

    def rec_id(i: int) -> str:
        if id_col and df.at[i, id_col].strip():
            return df.at[i, id_col]
        return f"row{i + 2}"  # line number in the CSV (header = line 1)

    out = df.copy()
    status = ["MASTER"] * n
    group_ids = [""] * n
    dup_reason = [""] * n
    report_rows = []
    reason_counts: Counter = Counter()
    gid = 0

    for members in groups.values():
        if len(members) == 1:
            continue
        gid += 1
        master = max(members, key=lambda i: (scores[i], -i))
        dupes = sorted((i for i in members if i != master), key=lambda i: (-scores[i], i))
        contributed: dict[int, list[str]] = defaultdict(list)

        if cfg.merge_fields:
            for c_idx, col in enumerate(user_cols):
                if filled_np[master, c_idx]:
                    continue
                for d in dupes:
                    if filled_np[d, c_idx]:
                        out.at[master, col] = df.at[d, col]
                        contributed[d].append(col)
                        break

        group_ids[master] = str(gid)
        for d in dupes:
            reason, s, other = best_edge[d]
            status[d] = "DUPLICATE"
            group_ids[d] = str(gid)
            dup_reason[d] = reason
            reason_counts[reason] += 1
            report_rows.append(
                {
                    "group_id": gid,
                    "master_id": rec_id(master),
                    "master_email": df.at[master, email_col] if email_col else "",
                    "master_company": df.at[master, company_col] if company_col else "",
                    "duplicate_id": rec_id(d),
                    "duplicate_email": df.at[d, email_col] if email_col else "",
                    "duplicate_company": df.at[d, company_col] if company_col else "",
                    "reason": reason,
                    "score": round(s, 3),
                    "matched_with_id": rec_id(other),
                    "fields_merged_into_master": ", ".join(contributed.get(d, [])),
                }
            )

    out["_status"] = status
    out["_group_id"] = group_ids
    out["_dup_reason"] = dup_reason

    # Borderline pairs that did NOT end up in the same group.
    review_rows, seen = [], set()
    for a, b, s in sorted(review_pairs, key=lambda t: -t[2]):
        key = (min(a, b), max(a, b))
        if key in seen or uf.find(a) == uf.find(b):
            continue
        seen.add(key)
        review_rows.append(
            {
                "id_a": rec_id(a),
                "email_a": df.at[a, email_col] if email_col else "",
                "company_a": df.at[a, company_col] if company_col else "",
                "id_b": rec_id(b),
                "email_b": df.at[b, email_col] if email_col else "",
                "company_b": df.at[b, company_col] if company_col else "",
                "score": round(s, 3),
            }
        )

    return Result(
        output=out,
        report=pd.DataFrame(report_rows, columns=REPORT_COLUMNS),
        review=pd.DataFrame(review_rows, columns=REVIEW_COLUMNS),
        reason_counts=reason_counts,
    )


# ---------------------------------------------------------------------------
# I/O
# ---------------------------------------------------------------------------

def load_table(path: Path) -> pd.DataFrame:
    if path.suffix.lower() in (".xlsx", ".xlsm", ".xls"):
        return pd.read_excel(path, dtype=str, keep_default_na=False)
    for enc in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            df = pd.read_csv(path, dtype=str, keep_default_na=False, encoding=enc)
            if enc != "utf-8-sig":
                log.warning("File is not UTF-8; read it as %s.", enc)
            return df
        except UnicodeDecodeError:
            continue
    raise ValueError(f"Could not decode {path}")  # pragma: no cover


def save_table(df: pd.DataFrame, path: str | Path) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.suffix.lower() in (".xlsx", ".xlsm"):
        df.to_excel(path, index=False)
    else:
        df.to_csv(path, index=False)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def parse_args(argv=None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Deduplicate a B2B lead list by email, domain, and phone."
    )
    p.add_argument("--input", required=True, help="Input CSV or Excel file")
    p.add_argument("--output", required=True, help="Clean output file (.csv or .xlsx)")
    p.add_argument("--report", required=True, help="Duplicate report file")
    p.add_argument("--review", help="Write borderline DOMAIN matches here for manual review")

    m = p.add_argument_group("matching")
    m.add_argument("--threshold", type=float, default=0.85,
                   help="Company-name score to auto-merge in the DOMAIN pass (default 0.85)")
    m.add_argument("--review-threshold", type=float, default=0.75,
                   help="Lower bound of the manual-review band (default 0.75)")
    m.add_argument("--name-threshold", type=float, default=0.85,
                   help="Contact-name score needed for DOMAIN/PHONE merges (default 0.85)")
    m.add_argument("--default-country", metavar="CC",
                   help="ISO country for local phone numbers, e.g. KE, US (needs phonenumbers)")
    m.add_argument("--free-domain", action="append", default=[], metavar="DOMAIN",
                   help="Extra free-mail domain to skip in the DOMAIN pass (repeatable)")

    c = p.add_argument_group("columns")
    c.add_argument("--email-col", default="email")
    c.add_argument("--company-col", default="company")
    c.add_argument("--phone-col", default="phone")
    c.add_argument("--id-col", default="id")
    c.add_argument("--name-col", nargs="+", metavar="COL",
                   help="Contact name column(s), e.g. --name-col first_name last_name "
                        "(auto-detected if omitted)")

    o = p.add_argument_group("output")
    o.add_argument("--keep-all", action="store_true",
                   help="Write every row with _status/_group_id/_dup_reason instead of masters only")
    o.add_argument("--no-merge", action="store_true",
                   help="Don't fill blank master fields from duplicates")
    o.add_argument("--dry-run", action="store_true", help="Print the summary, write nothing")
    o.add_argument("-v", "--verbose", action="store_true")
    return p.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="[%(levelname)s] %(message)s",
    )

    if not 0 < args.threshold <= 1 or not 0 < args.review_threshold <= 1:
        log.error("Thresholds must be between 0 and 1.")
        return 2
    if args.review_threshold > args.threshold:
        log.warning("--review-threshold is above --threshold; review band disabled.")
    if args.default_country and not HAVE_PHONENUMBERS:
        log.warning("--default-country needs `pip install phonenumbers`; using digit matching.")
    if not HAVE_RAPIDFUZZ:
        log.info("Tip: `pip install rapidfuzz` makes fuzzy matching much faster.")

    input_path = Path(args.input)
    if not input_path.exists():
        log.error("Input file not found: %s", input_path)
        return 1

    df = load_table(input_path)
    total_input = len(df)
    log.info("Loaded %d records from %s", total_input, input_path)

    cfg = Config(
        threshold=args.threshold,
        review_threshold=args.review_threshold,
        name_threshold=args.name_threshold,
        default_country=args.default_country,
        merge_fields=not args.no_merge,
        email_col=args.email_col,
        company_col=args.company_col,
        phone_col=args.phone_col,
        id_col=args.id_col,
        name_cols=args.name_col,
        extra_free_domains=set(args.free_domain),
    )

    t0 = time.perf_counter()
    try:
        result = deduplicate(df, cfg)
    except ValueError as exc:
        log.error("%s", exc)
        return 1
    elapsed = time.perf_counter() - t0

    clean = result.clean
    total_dupes = total_input - len(clean)
    reduction = (total_dupes / total_input * 100) if total_input else 0.0

    if not args.dry_run:
        save_table(result.output if args.keep_all else clean, args.output)
        save_table(result.report, args.report)
        if args.review:
            save_table(result.review, args.review)

    bar = "=" * 45
    print(f"\n{bar}\n  Deduplication Summary{'  (DRY RUN)' if args.dry_run else ''}\n{bar}")
    print(f"  Total input records   : {total_input}")
    print(f"  Duplicates removed    : {total_dupes}")
    for reason in REASON_PRIORITY:
        print(f"    by {reason:<17}: {result.reason_counts.get(reason, 0)}")
    print(f"  Output records        : {len(clean)}")
    print(f"  Reduction             : {reduction:.1f}%")
    print(f"  Pairs for review      : {len(result.review)}")
    print(f"  Time                  : {elapsed:.2f}s")
    if not args.dry_run:
        print(bar)
        print(f"  Clean list  -> {args.output}")
        print(f"  Report      -> {args.report}")
        if args.review:
            print(f"  Review      -> {args.review}")
    print(f"{bar}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
