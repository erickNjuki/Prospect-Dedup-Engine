"""Run with:  pytest -q"""

import sys
from pathlib import Path

import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from dedup import Config, deduplicate, main  # noqa: E402
from utils import (  # noqa: E402
    HAVE_PHONENUMBERS,
    clean_company,
    fuzzy_name_match,
    normalize_email,
    normalize_phone,
)


def frame(rows):
    cols = ["id", "first_name", "last_name", "email", "company", "phone", "title"]
    return pd.DataFrame([dict(zip(cols, r)) for r in rows], columns=cols).fillna("")


def status_of(result, rec_id):
    out = result.output
    return out.loc[out["id"] == rec_id, "_status"].item()


# --- utils -----------------------------------------------------------------

def test_normalize_email():
    assert normalize_email(" Jane+news@Acme.COM ") == "jane@acme.com"
    assert normalize_email("j.a.ne@googlemail.com") == "jane@gmail.com"
    assert normalize_email("nan") == ""
    assert normalize_email("not-an-email") == ""


def test_clean_company_only_strips_trailing_suffixes():
    assert clean_company("Acme, Inc.") == "acme"
    assert clean_company("The Acme Company Ltd") == "acme"
    assert clean_company("Co-op Bank") == "co op bank"
    assert fuzzy_name_match("Acme Inc", "ACME LLC")


@pytest.mark.skipif(not HAVE_PHONENUMBERS, reason="phonenumbers not installed")
def test_phone_with_country():
    assert normalize_phone("0712 345 678", "KE") == normalize_phone("+254 712-345678", "KE")


def test_phone_fallback():
    assert normalize_phone("(555) 123-4567 ext 22") == "5551234567"
    assert normalize_phone("123") == ""


# --- dedup -----------------------------------------------------------------

def test_blank_emails_are_not_grouped():
    r = deduplicate(frame([
        ["1", "Ann", "Lee", "", "Alpha", "", ""],
        ["2", "Bob", "Kim", "", "Beta", "", ""],
        ["3", "Cy", "Ng", "nan", "Gamma", "", ""],
    ]))
    assert len(r.clean) == 3


def test_email_variants_merge():
    r = deduplicate(frame([
        ["1", "Jane", "Doe", "jane@acme.com", "Acme", "", ""],
        ["2", "Jane", "Doe", "JANE+promo@Acme.com", "Acme", "", "CTO"],
    ]))
    assert len(r.clean) == 1
    assert r.report["reason"].tolist() == ["EMAIL"]


def test_free_mail_domain_does_not_merge_companies():
    r = deduplicate(frame([
        ["1", "", "", "a@gmail.com", "Acme", "", ""],
        ["2", "", "", "b@gmail.com", "Acme", "", ""],
    ]))
    assert len(r.clean) == 2


def test_colleagues_at_same_company_kept():
    r = deduplicate(frame([
        ["1", "John", "Smith", "john@acme.com", "Acme Inc", "", ""],
        ["2", "Mary", "Wanjiru", "mary@acme.com", "Acme Ltd", "", ""],
    ]))
    assert len(r.clean) == 2


def test_same_person_new_address_merges_by_domain():
    r = deduplicate(frame([
        ["1", "John", "Smith", "john@acme.com", "Acme Inc", "", ""],
        ["2", "J", "Smith", "jsmith@acme.com", "ACME, LLC", "", ""],
    ]))
    assert len(r.clean) == 1
    assert r.report["reason"].item() == "DOMAIN"


def test_shared_switchboard_not_merged():
    r = deduplicate(frame([
        ["1", "John", "Smith", "", "Acme", "+1 555 000 1111", ""],
        ["2", "Mary", "Jones", "", "Acme", "555-000-1111", ""],
        ["3", "John", "Smith", "", "Acme", "(555) 000-1111", "VP"],
    ]))
    assert len(r.clean) == 2
    assert status_of(r, "2") == "MASTER"


def test_master_is_most_complete_and_blanks_filled():
    r = deduplicate(frame([
        ["1", "Jane", "Doe", "jane@acme.com", "", "", ""],
        ["2", "Jane", "Doe", "jane@acme.com", "Acme", "555 123 4567", ""],
        ["3", "Jane", "Doe", "jane@acme.com", "", "", "CTO"],
    ]))
    assert len(r.clean) == 1
    master = r.clean.iloc[0]
    assert master["id"] == "2"
    assert master["title"] == "CTO"  # filled from row 3
    assert "title" in r.report["fields_merged_into_master"].str.cat(sep=",")


def test_no_merge_keeps_master_untouched():
    r = deduplicate(
        frame([
            ["1", "Jane", "Doe", "jane@acme.com", "Acme", "5551234567", ""],
            ["2", "Jane", "Doe", "jane@acme.com", "", "", "CTO"],
        ]),
        Config(merge_fields=False),
    )
    assert r.clean.iloc[0]["title"] == ""


def test_borderline_goes_to_review():
    r = deduplicate(
        frame([
            ["1", "", "", "a@northwind.com", "Northwind Traders", "", ""],
            ["2", "", "", "b@northwind.com", "Northwind Trading Group", "", ""],
        ]),
        Config(threshold=0.95, review_threshold=0.6),
    )
    assert len(r.clean) == 2
    assert len(r.review) == 1


def test_transitive_groups():
    # 1-2 share email, 2-3 share phone (same person) -> one group
    r = deduplicate(frame([
        ["1", "Ann", "Lee", "ann@x.com", "X", "", ""],
        ["2", "Ann", "Lee", "ann@x.com", "X", "555 222 3333", ""],
        ["3", "Ann", "Lee", "ann.lee@other.com", "Other", "555-222-3333", ""],
    ]))
    assert len(r.clean) == 1
    assert sorted(r.report["reason"]) == ["EMAIL", "PHONE"]


def test_column_aliases_and_missing_columns():
    df = pd.DataFrame({"E-Mail": ["a@x.com", "A@X.com"], "Company Name": ["X", "X"]})
    r = deduplicate(df, Config(company_col="company name"))
    assert len(r.clean) == 1


def test_error_when_no_key_columns():
    with pytest.raises(ValueError):
        deduplicate(pd.DataFrame({"company": ["A"]}))


def test_cli_end_to_end(tmp_path):
    src = tmp_path / "leads.csv"
    frame([
        ["1", "Jane", "Doe", "jane@acme.com", "Acme", "", ""],
        ["2", "Jane", "Doe", "jane@acme.com", "Acme", "", "CTO"],
        ["3", "Bob", "Otieno", "", "Beta", "", ""],
    ]).to_csv(src, index=False)
    out, rep = tmp_path / "out.csv", tmp_path / "rep.csv"
    assert main(["--input", str(src), "--output", str(out), "--report", str(rep)]) == 0
    assert len(pd.read_csv(out)) == 2
    assert len(pd.read_csv(rep)) == 1
