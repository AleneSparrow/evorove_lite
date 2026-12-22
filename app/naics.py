"""NAICS 2022 catalog (US Census Bureau, public domain): the "Select your
industry" picker's data. businesses.niche stores the 6-digit national
industry code; a sector or subsector alone is not a valid final choice.

Ported from the parser's own copy (evorove_parser/naics.py, same data file)
so the cabinet can render the picker without depending on the parser being
reachable -- this is static reference data, not something the parser
discovers.
"""
import json
from functools import lru_cache
from pathlib import Path

ROOT = Path(__file__).resolve().parent
LEAF_LEVEL = 6

SECTOR_ORDER = [
    "11", "21", "22", "23", "31-33", "42", "44-45", "48-49", "51", "52",
    "53", "54", "55", "56", "61", "62", "71", "72", "81", "92",
]


@lru_cache(maxsize=1)
def catalog():
    return json.loads((ROOT / "naics_2022.json").read_text(encoding="utf-8"))


@lru_cache(maxsize=1)
def by_code():
    return {row["code"]: row for row in catalog()["codes"]}


def path_for(code):
    row = by_code().get(code)
    chain = []
    while row:
        chain.append(row)
        row = by_code().get(row["parent"]) if row.get("parent") else None
    chain.reverse()
    return chain


def path_label(code):
    return " → ".join(item["title"] for item in path_for(code))


def parent_label(code):
    """The immediate parent's title alone (e.g. "Services to Buildings and
    Dwellings" for a Janitorial Services leaf) -- the chosen industry's own
    field shows only the leaf; this is the one extra line of context."""
    chain = path_for(code)
    return chain[-2]["title"] if len(chain) >= 2 else ""


def search(query, limit=40):
    needle = " ".join((query or "").casefold().split())
    if not needle:
        return []
    hits = []
    for row in catalog()["codes"]:
        hay = f"{row['code']} {row['title']}".casefold()
        if needle in hay:
            hits.append({**row, "path": path_label(row["code"])})
    hits.sort(key=lambda row: (
        0 if row["title"].casefold() == needle else 1,
        -row["level"],
        row["code"],
    ))
    return hits[:limit]


def children(parent_code=None):
    if parent_code is None:
        index = by_code()
        return [index[code] for code in SECTOR_ORDER if code in index]
    return [row for row in catalog()["codes"] if row.get("parent") == parent_code]


def tree():
    """Sectors → ... → national industries, nested for the picker."""
    index = {row["code"]: {**row, "children": []} for row in catalog()["codes"]}
    roots = []
    for row in catalog()["codes"]:
        node = index[row["code"]]
        parent = row.get("parent")
        if parent and parent in index:
            index[parent]["children"].append(node)
        else:
            roots.append(node)
    order = {code: i for i, code in enumerate(SECTOR_ORDER)}
    roots.sort(key=lambda node: order.get(node["code"], 99))
    return roots


def title(code):
    row = by_code().get(code or "")
    return row["title"] if row else ""


def is_leaf(code):
    row = by_code().get(code or "")
    return bool(row and row["level"] == LEAF_LEVEL)
