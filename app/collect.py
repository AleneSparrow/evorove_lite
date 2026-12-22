"""Collect from website: one Website/email field -> the cabinet crawls
the site itself (home + up to 2 contact/about/team pages, robots.txt
respected, 15s total budget) and returns one editable lead row. No LLM;
extraction is app/extract_contacts.py (ported from the parser).

SSRF guard mirrors app/search.py's `_blocked`/`_site`: only https, no
literal private/loopback/link-local IP host. Like that module, a
hostname is accepted as long as it isn't itself a private IP literal --
DNS-rebinding to a private IP after the check isn't defended against
here either, matching the existing accepted risk in this codebase.
"""
import ipaddress
import re
import time
from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser

import httpx

from . import extract_contacts as extract

TOTAL_BUDGET = 15.0
USER_AGENT = "EvoroveLite/1.0 (+contact collection)"
FREE_WEBMAIL_DOMAINS = {
    "gmail.com", "googlemail.com", "yahoo.com", "ymail.com", "outlook.com",
    "hotmail.com", "live.com", "msn.com", "icloud.com", "me.com", "aol.com",
    "proton.me", "protonmail.com", "gmx.com", "mail.com", "zoho.com",
}


class NeedsWebsite(Exception):
    """Raised when the input was a free-webmail address with no usable domain."""


def _host(url):
    return (urlsplit(url).hostname or "").lower().removeprefix("www.")


def _blocked(hostname):
    host = (hostname or "").lower().rstrip(".")
    if host in {"localhost", "metadata.google.internal"} or host.endswith((".local", ".internal")):
        return True
    try:
        return not ipaddress.ip_address(host).is_global
    except ValueError:
        return False


def site_from_input(value):
    """A pasted website or email -> a https:// site to crawl. Raises
    NeedsWebsite for a free-webmail address (gmail.com etc.), since its
    domain tells us nothing about the company."""
    text = (value or "").strip()
    if not text:
        return ""
    if "@" in text:
        domain = text.rsplit("@", 1)[-1].strip().lower()
        if not domain or domain in FREE_WEBMAIL_DOMAINS:
            raise NeedsWebsite()
        text = domain
    if "://" not in text:
        text = "https://" + text
    parts = urlsplit(text)
    if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username or _blocked(parts.hostname):
        return ""
    return "https://" + parts.hostname.lower()


def _get(url, deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0.5:
        return None
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.hostname or _blocked(parts.hostname):
        return None
    try:
        response = httpx.get(url, timeout=min(remaining, 8.0), follow_redirects=True,
                              headers={"User-Agent": USER_AGENT})
    except httpx.HTTPError:
        return None
    final = urlsplit(str(response.url))
    if final.scheme != "https" or not final.hostname or _blocked(final.hostname):
        return None
    if response.status_code >= 400:
        return None
    kind = response.headers.get("content-type", "")
    if kind and "html" not in kind:
        return None
    return response.text[:1_000_000]


def _robots_allows(site, deadline):
    parser = RobotFileParser()
    text = _get(site.rstrip("/") + "/robots.txt", deadline)
    if text is None:
        return True  # no robots.txt, or it couldn't be fetched -> not a disallow
    parser.parse(text.splitlines())
    return parser.can_fetch(USER_AGENT, site)


def _best_email(emails):
    non_inferred = [e for e in emails if not e.get("inferred")]
    pool = non_inferred or emails
    role_like = {"info", "sales", "contact", "office", "admin", "support", "hello"}

    def rank(item):
        local = item["email"].split("@", 1)[0]
        return (1 if local in role_like else 0, item["email"])
    pool = sorted(pool, key=rank)
    return pool[0]["email"] if pool else ""


def _best_person(people, email):
    named = [p for p in people if p.get("name")]
    if not named:
        return "", ""
    with_email = [p for p in named if p.get("email") == email and email]
    pick = (with_email or named)[0]
    return pick.get("name") or "", pick.get("role") or ""


def fetch_text(url):
    """Plain text of one page, for a settings "material" link: the model
    reads this once to extract facts, nothing else uses it. Same SSRF guard
    and timeout budget as every other fetch in this module."""
    html = _get(url, time.monotonic() + TOTAL_BUDGET)
    if not html:
        return ''
    return re.sub(r'<[^>]+>', ' ', extract.visible_text(html)).strip()


def collect(site):
    """Returns a lead-row dict: company, industry, website, name, role,
    email, source_url. `email` is '' when none was found (the caller
    shows the row anyway, highlighted, per the "a lead needs an email,
    typed manually if need be" rule)."""
    deadline = time.monotonic() + TOTAL_BUDGET
    if not _robots_allows(site, deadline):
        return {"company": "", "industry": "", "website": site, "name": "", "role": "",
                "email": "", "source_url": site, "blocked": True}
    home_html = _get(site, deadline)
    if home_html is None:
        return {"company": "", "industry": "", "website": site, "name": "", "role": "",
                "email": "", "source_url": site, "blocked": False}
    pages = [(site, extract.extract_contact(home_html, site))]
    for url in pages[0][1]["next_urls"][:2]:
        if time.monotonic() >= deadline:
            break
        html = _get(url, deadline)
        if html is not None:
            pages.append((url, extract.extract_contact(html, url)))
    emails, people, source_url = [], [], site
    company, industry, description = "", "", ""
    for url, page in pages:
        emails.extend(page["emails"])
        people.extend(page["people"])
        company = company or page["org_name"]
        industry = industry or page["org_industry"]
        description = description or page["description"]
        if page["emails"] and source_url == site:
            source_url = url
    email = _best_email(emails)
    name, role = _best_person(people, email)
    if not company:
        company = pages[0][1]["title"].split("|")[0].split("-")[0].strip()
    return {
        "company": company, "industry": industry, "website": site,
        "name": name, "role": role, "email": email,
        "source_url": source_url if email else site, "blocked": False,
    }
