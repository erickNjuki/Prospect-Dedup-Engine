# Prospect Dedup Engine

A command-line tool that cleans B2B lead lists (HubSpot exports, purchased lists, event sign-ups, scraped data) by finding duplicate contacts, keeping the best record of each person, and explaining every decision it made.

---

## The business problem

Lead lists get messy fast. The same person ends up in your CRM several times because they:

- downloaded two whitepapers with slightly different emails (`Jane@Acme.com`, `jane+webinar@acme.com`)
- were imported from both a purchased list and an event badge scan
- changed email format after a rebrand (`john@acme.com` → `jsmith@acme.com`)
- were typed in by hand with a different phone format (`0712 345 678` vs `+254 712 345678`)

Duplicates cost real money and credibility:

| Problem | Impact |
|---|---|
| **Wasted spend** | CRM, enrichment and email tools charge per contact. Paying for the same person 2–3 times adds up. |
| **Damaged reputation** | The same prospect gets the same cold email twice from two reps. It looks careless and pushes people to unsubscribe or mark you as spam. |
| **Sales friction** | Two reps chase the same account without knowing it, leading to ownership disputes and confused prospects. |
| **Bad reporting** | Inflated lead counts and broken attribution make pipeline and conversion numbers unreliable. |
| **Lost data** | One record has the phone number, another has the job title. Nobody sees the full picture. |

Simple tools make it worse in the other direction. Matching on company or domain alone treats **everyone at Acme as one lead**, quietly deleting real contacts. Matching on a shared office switchboard does the same. Blank fields often "match" each other, collapsing hundreds of unrelated records into one.

The goal is to remove true duplicates **without deleting real people**, and to make every merge auditable.

---

## How it solves it

### 1. Normalise before comparing
Every key field is cleaned so trivial differences don't hide a match:

- **Email:** lower-cased, `+tags` removed, Gmail dots ignored (`J.Doe+news@Gmail.com` → `jdoe@gmail.com`)
- **Phone:** parsed to international E.164 format with a default country (`0712 345 678` and `+254 712 345678` become the same), extensions dropped
- **Company:** punctuation and trailing legal suffixes removed (`Acme, Inc.` = `ACME Ltd` = `The Acme Company`)
- **Blanks:** empty cells and placeholders like `N/A`, `null`, `nan` are treated as missing, never as a matching value

### 2. Three matching passes, strongest signal first

| Pass | Matches when | Safeguard |
|---|---|---|
| **EMAIL** | Normalised emails are identical | Strongest signal: an email belongs to one person |
| **DOMAIN** | Same company email domain **and** similar company name (fuzzy score ≥ 0.85) | Skips free-mail domains (Gmail, Outlook, Yahoo…). If both records have a contact name, the names must match too |
| **PHONE** | Normalised phone numbers are identical | If both records have a contact name, the names must match, so a shared switchboard doesn't merge colleagues |

Name matching tolerates initials, so `J Smith` and `John Smith` count as the same person while `John Smith` and `Mary Wanjiru` don't.

Matches are grouped transitively with a union-find structure: if A matches B by email and B matches C by phone, A, B and C are one group.

### 3. Keep the best record, lose nothing
- The **master** in each group is the record with the most filled-in fields (ties go to the earliest row).
- Blank fields on the master are **filled from its duplicates**, so a job title on one record and a phone number on another end up together.

### 4. Explain every decision
- **Report:** one row per removed duplicate showing which master it was merged into, the reason (`EMAIL` / `DOMAIN` / `PHONE`), the match score, the record it directly matched, and which fields it contributed.
- **Review queue:** near-misses (company-name score between 0.75 and 0.85) are not merged automatically. They are written to a separate file for a person to check.
- **Summary:** totals, duplicates removed per reason, reduction percentage and run time.

---

## Installation

Requires Python 3.9+.

```bash
pip install -r requirements.txt
```

`rapidfuzz` (fast fuzzy matching), `phonenumbers` (international phone parsing) and `openpyxl` (Excel files) are optional. The tool still runs without them, just slower and with simpler phone matching.

---

## Usage

Basic run:

```bash
python dedup.py --input leads.csv --output clean_leads.csv --report report.csv
```

Typical HubSpot export:

```bash
python dedup.py --input hubspot_export.csv --output clean_leads.csv --report report.csv --review review.csv --company-col "Company Name" --phone-col "Phone Number" --id-col "Record ID" --default-country KE
```

Preview without writing any files:

```bash
python dedup.py --input leads.csv --output clean.csv --report report.csv --dry-run
```

### Options

| Flag | Purpose | Default |
|---|---|---|
| `--input` | Input file (`.csv` or `.xlsx`) | required |
| `--output` | Clean list (`.csv` or `.xlsx`) | required |
| `--report` | Duplicate report | required |
| `--review` | Borderline matches for manual review | off |
| `--threshold` | Company-name score to auto-merge | `0.85` |
| `--review-threshold` | Lower bound of the review band | `0.75` |
| `--name-threshold` | Contact-name score required for DOMAIN/PHONE merges | `0.85` |
| `--default-country` | Country for local phone numbers, e.g. `KE`, `US`, `GB` | none |
| `--free-domain` | Extra free-mail domain to ignore (repeatable) | built-in list |
| `--email-col`, `--company-col`, `--phone-col`, `--id-col` | Column names in your file | `email`, `company`, `phone`, `id` |
| `--name-col` | Contact name column(s), e.g. `--name-col "First Name" "Last Name"` | auto-detected |
| `--keep-all` | Output every row with `_status`, `_group_id`, `_dup_reason` columns | off |
| `--no-merge` | Don't fill master blanks from duplicates | off |
| `--dry-run` | Print the summary only | off |
| `-v` | Verbose logging | off |

Column names are matched loosely, so `E-Mail`, `email` and `Email` all work. The first log line shows which column was used for each field.

---

## Output files

**Clean list** – one row per unique contact, with merged data.

**Report** (`report.csv`)

| Column | Meaning |
|---|---|
| `group_id` | Duplicate group number |
| `master_id`, `master_email`, `master_company` | The record that was kept |
| `duplicate_id`, `duplicate_email`, `duplicate_company` | The record that was removed |
| `reason` | `EMAIL`, `DOMAIN` or `PHONE` |
| `score` | Match strength (1.0 for exact matches) |
| `matched_with_id` | The record this one matched directly (shows how chains formed) |
| `fields_merged_into_master` | Fields copied from this duplicate into the master |

If there is no ID column, records are identified as `rowN`, where N is the line number in the input file.

**Review** (`review.csv`) – pairs of records that look similar but weren't merged, with their score. Check these by hand.

---

## Example summary

```
=============================================
  Deduplication Summary
=============================================
  Total input records   : 21500
  Duplicates removed    : 2960
    by EMAIL            : 1437
    by DOMAIN           : 1364
    by PHONE            : 159
  Output records        : 18540
  Reduction             : 13.8%
  Pairs for review      : 0
  Time                  : 2.10s
=============================================
```

---

## Project structure

```
prospect-dedup-engine/
├── dedup.py            # CLI and matching engine
├── utils.py            # normalisation and fuzzy-matching helpers
├── requirements.txt
└── tests/
    └── test_dedup.py   # pytest suite
```

## Running tests

```bash
pytest -q
```

The tests cover the edge cases that matter in real lists: blank emails, email variants, free-mail domains, colleagues at the same company, shared switchboards, master selection and field merging, the review queue, and chained matches.

---

## Known limitations

- **Chained matches:** grouping is transitive, so one weak link can join two groups. Check the report's `matched_with_id` column if a group looks wrong.
- **Same domain, no company name:** the DOMAIN pass needs a company name on both records.
- **Role inboxes:** records sharing `info@` or `sales@` addresses are merged by the EMAIL pass.
- **Very large domains:** fuzzy matching within one domain is pairwise, so a single domain with tens of thousands of contacts will be slower.
