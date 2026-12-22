"""Pull a contact (email, name, role, company) and a short description out
of crawled HTML. Nothing is invented: every email/name/role has to appear
in the document (except a first.last guess, flagged inferred=True); no LLM.

Copied and trimmed from the parser's own copy
(parser/evorove_parser/extract.py + normalize.py, stage 3's extraction
code) rather than imported across repos -- feat/crm-messages branches
from feat/industry-picker (off main), and the parser lives on a
separate branch (feat/parser-core) not yet merged. Dropped here:
`technologies()`/`freshness()` (parser-only, need parser's catalog
files) and the keyword-harvesting helpers (`phrases_in`, `we_serve_phrases`,
NAICS/company normalization) -- this module only answers "who do we
email here", not "what phrases does this site use".
"""
import json
import re
import unicodedata
from html import unescape
from urllib.parse import urljoin, urlsplit

EMAIL_RE = re.compile(r"^[a-z0-9._%+\-]+@[a-z0-9.\-]+\.[a-z]{2,}$", re.I)
EMAIL_IN_TEXT = re.compile(r"\b[A-Z0-9._%+\-]+@[A-Z0-9.\-]+\.[A-Z]{2,}\b", re.I)
OBFUSCATED = re.compile(
    r"([A-Z0-9._%+\-]{1,64})\s*(?:\[at\]|\(at\)|\s+at\s+|\{at\}|\(a\))\s*"
    r"([A-Z0-9.\-]{1,253})\s*(?:\[dot\]|\(dot\)|\s+dot\s+|\{dot\}|\(d\))\s*"
    r"([A-Z]{2,})\b", re.I,
)
OBFUSCATED_SHORT = re.compile(
    r"([A-Z0-9._%+\-]{1,64})\s*(?:\[at\]|\(at\)|\s+at\s+|\{at\})\s*"
    r"([A-Z0-9.\-]+\.[A-Z]{2,})\b", re.I,
)
CF_HEX = re.compile(r"data-cfemail=[\"']([0-9a-f]+)[\"']", re.I)
MAILTO = re.compile(r"mailto:([^\"'\s?]+)", re.I)
JSON_LD = re.compile(r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', re.I | re.S)
META = re.compile(r'<meta\s+[^>]*?(?:name|property)=["\']([^"\']+)["\'][^>]*?content=["\']([^"\']*)["\']', re.I | re.S)
META_REV = re.compile(r'<meta\s+[^>]*?content=["\']([^"\']*)["\'][^>]*?(?:name|property)=["\']([^"\']+)["\']', re.I | re.S)
TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)
TAG_RE = re.compile(r"<[^>]+>")
WS_RE = re.compile(r"\s+")
ROLE_RE = re.compile(
    r"\b(owner|co-owner|founder|co-founder|ceo|president|principal|director|"
    r"managing partner|vice president|vp of sales|head of sales|office manager)\b", re.I,
)
PERSON_NAME = re.compile(r"\b([A-Z][a-z]+(?:\s[A-Z][a-z]+){1,2})\b")
NAME_BLOCK = {
    "owner", "founder", "director", "president", "principal", "manager", "email",
    "contact", "about", "clinic", "office", "medical", "dental", "company",
    "services", "team", "practice", "sales",
}
HREF_RE = re.compile(r'<a\s[^>]*href=["\']([^"\']+)["\'][^>]*>(.*?)</a>', re.I | re.S)
CONTACT_HINTS = ("contact", "about", "team", "people", "staff", "leadership", "our-team", "meet")


def fold(text):
    raw = unicodedata.normalize("NFKD", str(text or ""))
    raw = "".join(ch for ch in raw if not unicodedata.combining(ch))
    return re.sub(r"\s+", " ", raw).strip()


def domain_of(url):
    text = str(url or "").strip()
    if not text:
        return ""
    if "://" not in text:
        text = "https://" + text
    host = (urlsplit(text).hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    if host in {"localhost"} or host.endswith(".local") or host.endswith(".internal"):
        return ""
    return host


def email_norm(value):
    text = fold(value).casefold().strip(".,;:<>")
    return text if EMAIL_RE.fullmatch(text) else ""


def _strip(html):
    text = TAG_RE.sub(" ", unescape(html or ""))
    return WS_RE.sub(" ", text).strip()


def decode_cfemail(hexstr):
    try:
        key = int(hexstr[:2], 16)
        chars = [chr(int(hexstr[i:i + 2], 16) ^ key) for i in range(2, len(hexstr), 2)]
        return "".join(chars)
    except (ValueError, IndexError):
        return ""


def emails_in(html, page_url=""):
    found, seen = [], set()
    host = domain_of(page_url)

    def add(raw, inferred=False, evidence=""):
        email = email_norm(raw)
        if not email or email in seen:
            return
        seen.add(email)
        found.append({"email": email, "inferred": inferred, "source_url": page_url, "evidence": (evidence or email)[:400]})

    for match in MAILTO.finditer(html or ""):
        add(unescape(match.group(1)), evidence=match.group(0)[:200])
    for match in EMAIL_IN_TEXT.finditer(html or ""):
        add(match.group(0), evidence=match.group(0))
    for match in OBFUSCATED.finditer(_strip(html or "")):
        add(f"{match.group(1)}@{match.group(2)}.{match.group(3)}", evidence=match.group(0))
    for match in OBFUSCATED_SHORT.finditer(_strip(html or "")):
        add(f"{match.group(1)}@{match.group(2)}", evidence=match.group(0))
    for match in CF_HEX.finditer(html or ""):
        add(decode_cfemail(match.group(1)), evidence="data-cfemail")
    return found, host


def json_ld_entities(html):
    entities = []
    for match in JSON_LD.finditer(html or ""):
        try:
            data = json.loads(match.group(1).strip())
        except json.JSONDecodeError:
            continue
        stack = data if isinstance(data, list) else [data]
        while stack:
            item = stack.pop()
            if isinstance(item, dict):
                if "@graph" in item and isinstance(item["@graph"], list):
                    stack.extend(item["@graph"])
                    continue
                types = item.get("@type") or item.get("type") or ""
                if isinstance(types, list):
                    types = " ".join(str(t) for t in types)
                entities.append((str(types), item))
    return entities


def structured(html, page_url=""):
    people, org = [], {}
    for types, item in json_ld_entities(html):
        lowered = types.casefold()
        email = email_norm(item.get("email") or "")
        name = fold(item.get("name") or "")
        if "person" in lowered:
            people.append({"name": name, "role": fold(item.get("jobTitle") or item.get("role") or ""),
                           "email": email or None, "source_url": page_url, "inferred": False})
        if any(tag in lowered for tag in ("organization", "localbusiness", "corporation")):
            org = {
                "name": name or org.get("name"), "email": email or org.get("email"),
                "industry": fold(item.get("knowsAbout") or "") or org.get("industry"),
                "description": fold(item.get("description") or "") or org.get("description"),
            }
    return people, org


def meta_description(html):
    pairs = {}
    for match in META.finditer(html or ""):
        pairs[match.group(1).casefold()] = unescape(match.group(2))
    for match in META_REV.finditer(html or ""):
        pairs[match.group(2).casefold()] = unescape(match.group(1))
    for key in ("og:description", "description", "twitter:description"):
        if pairs.get(key):
            return fold(pairs[key])[:500]
    return ""


def page_title(html):
    match = TITLE_RE.search(html or "")
    return _strip(match.group(1)) if match else ""


def visible_text(html):
    cleaned = re.sub(r"(?is)<(script|style|noscript|svg)[^>]*>.*?</\1>", " ", html or "")
    return _strip(cleaned)


def people_near_roles(html, page_url=""):
    text = visible_text(html)
    title = page_title(html).casefold()
    people, seen = [], set()
    for match in ROLE_RE.finditer(text):
        left = max(0, match.start() - 80)
        window = text[left:match.end() + 80]
        role_at = match.start() - left
        ranked = []
        for name in PERSON_NAME.findall(window):
            folded = name.casefold()
            if folded in title or title in folded:
                continue
            words = name.split()
            if words[0].casefold() in {"our", "the", "this", "a", "an", "practice"}:
                continue
            if any(word.casefold() in NAME_BLOCK for word in words):
                continue
            idx = window.find(name)
            ranked.append((0 if len(words) == 2 else 1, abs(idx - role_at), name))
        if not ranked:
            continue
        ranked.sort()
        name = ranked[0][2]
        if name in seen:
            continue
        seen.add(name)
        people.append({"name": name, "role": match.group(0), "email": None, "source_url": page_url, "inferred": False})
    return people[:20]


def mailbox_pattern(emails, people, domain):
    if not domain:
        return []
    observed = [item["email"] for item in emails if item["email"].endswith("@" + domain)]
    if not observed:
        return []
    locals_ = [item.split("@", 1)[0] for item in observed]
    dotted = [part for part in locals_ if re.fullmatch(r"[a-z]+\.[a-z]+", part)]
    if not dotted:
        return []
    extra, seen = [], {item["email"] for item in emails}
    for person in people:
        parts = re.findall(r"[A-Za-z]+", person.get("name") or "")
        if len(parts) < 2:
            continue
        guess = f"{parts[0].casefold()}.{parts[-1].casefold()}@{domain}"
        if guess in seen:
            continue
        extra.append({"email": guess, "inferred": True, "source_url": person.get("source_url") or "",
                      "evidence": f"pattern first.last@{domain} from {dotted[0]}@{domain}",
                      "name": person.get("name"), "role": person.get("role")})
        seen.add(guess)
    return extra


def crawl_targets(html, page_url):
    urls = []
    for href, label in HREF_RE.findall(html or ""):
        text = _strip(label).casefold()
        path = href.casefold()
        if any(hint in text or hint in path for hint in CONTACT_HINTS):
            urls.append(urljoin(page_url, href))
    cleaned, page_host, seen = [], domain_of(page_url), set()
    for raw in urls:
        if domain_of(raw) != page_host or raw in seen:
            continue
        seen.add(raw)
        cleaned.append(raw)
    return cleaned[:5]


def extract_contact(html, page_url=""):
    """One page's worth of contact signal: emails, named people, org hints."""
    html = html or ""
    emails, host = emails_in(html, page_url)
    people, org = structured(html, page_url)
    people.extend(people_near_roles(html, page_url))
    inferred = mailbox_pattern(emails, people, host)
    emails.extend({k: v for k, v in item.items() if k in {"email", "inferred", "source_url", "evidence"}} for item in inferred)
    return {
        "title": page_title(html),
        "description": meta_description(html) or fold(org.get("description") or ""),
        "org_name": fold(org.get("name") or ""),
        "org_email": org.get("email"),
        "org_industry": fold(org.get("industry") or ""),
        "emails": emails,
        "people": people,
        "next_urls": crawl_targets(html, page_url),
    }
