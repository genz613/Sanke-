"""Read-only recipient list checker for the desktop and prototype. Pure Python, no engine imports, never writes.

Every row gets exactly one category, checked in this order, so the totals add up:
  malformed   - not a usable address (the reason says what is wrong)
  too_long    - longer than e-mail allows (254 total, 64 before @, 63 per domain label)
  duplicate   - a usable address already seen in an earlier row (case-insensitive); the first row keeps its category
  suppressed  - first occurrence of an address on the local suppression list
  typo        - the domain is one edit away from a common or frequent domain (flagged, never corrected)
  role        - a shared/role mailbox such as info@ or noreply@ (flagged for review)
  excluded    - already handled (sent, held or removed)
  eligible    - everything else: the only rows in the eligible export
Domain counts are over unique usable addresses (first occurrences that are not malformed or too long).
"""

import re
import time
from collections import Counter

CATEGORIES = ("malformed", "too_long", "duplicate", "suppressed", "typo", "role", "excluded", "eligible")
LABELS = {"malformed": "Malformed", "too_long": "Too long", "duplicate": "Duplicate", "suppressed": "Suppressed",
          "typo": "Possible typo", "role": "Role address", "excluded": "Already handled", "eligible": "Eligible"}
GROUPS = {"invalid": ("malformed", "too_long"), "review": ("typo", "role")}
FILTERS = {"all": None, **{c: (c,) for c in CATEGORIES}, **GROUPS,
           "unique": ("suppressed", "typo", "role", "excluded", "eligible")}

ROLE_NAMES = frozenset("""abuse admin administrator billing careers contact enquiries enquiry feedback hello help
hostmaster hr info jobs mail mailer-daemon marketing newsletter no-reply noc noreply office postmaster privacy root
sales security support team webmaster""".split())
# Reference names only, for spotting typos; the prototype's own test data stays on example.test.
COMMON_DOMAINS = ("gmail.com", "yahoo.com", "hotmail.com", "outlook.com", "live.com", "icloud.com", "aol.com",
                  "protonmail.com", "rediffmail.com", "yahoo.co.in")
TLD_TYPOS = {"con": "com", "cmo": "com", "comm": "com", "coom": "com", "ocm": "com", "vom": "com", "xom": "com"}

_LOCAL = re.compile(r"^[A-Za-z0-9!#$%&'*+/=?^_`{|}~.-]+$")
_LABEL = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?$")
_ALNUM = "abcdefghijklmnopqrstuvwxyz0123456789-."


def malformed_reason(e):
    """Why e is not a usable address, or "" when its shape is fine."""
    if not e:
        return "empty cell"
    if any(c.isspace() for c in e):
        return "contains a space"
    if e.count("@") != 1:
        return "no @ sign" if "@" not in e else "more than one @ sign"
    local, domain = e.split("@")
    if not local:
        return "nothing before the @"
    if not domain:
        return "nothing after the @"
    if not _LOCAL.match(local):
        return "character not allowed before the @"
    if local.startswith(".") or local.endswith(".") or ".." in local:
        return "dot in the wrong place before the @"
    if "." not in domain:
        return "domain has no dot (e.g. missing .com)"
    labels = domain.split(".")
    if any(not lab for lab in labels):
        return "dot in the wrong place in the domain"
    if not all(_LABEL.match(lab) for lab in labels):
        return "character not allowed in the domain"
    if not re.fullmatch(r"[A-Za-z]{2,}", labels[-1]):
        return "domain ending is not letters (e.g. .com)"
    return ""


def too_long_reason(e):
    local, domain = e.split("@")
    if len(e) > 254:
        return f"{len(e)} characters (limit 254)"
    if len(local) > 64:
        return f"{len(local)} characters before the @ (limit 64)"
    longest = max(domain.split("."), key=len)
    return f"domain part '{longest[:20]}…' is {len(longest)} characters (limit 63)" if len(longest) > 63 else ""


def _edits(word):
    """Every string one deletion, transposition, substitution or insertion away from word."""
    splits = [(word[:i], word[i:]) for i in range(len(word) + 1)]
    out = {a + b[1:] for a, b in splits if b}
    out |= {a + b[1] + b[0] + b[2:] for a, b in splits if len(b) > 1}
    out |= {a + c + b[1:] for a, b in splits if b for c in _ALNUM}
    out |= {a + c + b for a, b in splits for c in _ALNUM}
    out.discard(word)
    return out


def typo_suggestions(domain_counts, min_share=0.005, min_count=20):
    """{domain: likely intended domain} for rare domains one edit away from a common or frequent one."""
    total = sum(domain_counts.values())
    frequent = [d for d, n in domain_counts.items() if n >= max(min_count, total * min_share)]
    targets = {d: None for d in (*COMMON_DOMAINS, *frequent)}
    near = {}
    for target in targets:
        for variant in _edits(target):
            near.setdefault(variant, target)
    out = {}
    for d, n in domain_counts.items():
        if d in targets:
            continue
        hit = near.get(d)
        if hit and n * 10 <= max(domain_counts.get(hit, 0), 10):        # far rarer than the domain it resembles
            out[d] = hit
            continue
        tld = d.rsplit(".", 1)[-1]
        if tld in TLD_TYPOS:
            out[d] = d[: -len(tld)] + TLD_TYPOS[tld]
    return out


class RecipientIndex:
    def __init__(self, emails, excluded=(), suppressed=(), row_numbers=None):
        self._hits_key = None
        excl = {str(e).strip().lower() for e in excluded}
        supp = {str(e).strip().lower() for e in suppressed}
        self.emails = ["" if e is None else str(e).strip() for e in emails]
        n = len(self.emails)
        self.row_numbers = range(1, n + 1) if row_numbers is None else row_numbers
        self.category, self.domain, self.first_row = [None] * n, [""] * n, {}
        intern, seen, usable = {}, {}, []
        for i, e in enumerate(self.emails):
            if i % 5000 == 0:
                time.sleep(0)                                   # keep the window responsive on huge lists
            if malformed_reason(e):
                self.category[i] = "malformed"
            elif too_long_reason(e):
                self.category[i] = "too_long"
            else:
                key = e.lower()
                dom = key.rsplit("@", 1)[1]
                self.domain[i] = intern.setdefault(dom, dom)
                if key in seen:
                    self.category[i] = "duplicate"
                    self.first_row[i] = self.row_numbers[seen[key]]
                else:
                    seen[key] = i
                    usable.append(i)
        self.domains = Counter(self.domain[i] for i in usable)
        self.typos = typo_suggestions(self.domains)
        for i in usable:
            key = self.emails[i].lower()
            if key in supp:
                cat = "suppressed"
            elif self.domain[i] in self.typos:
                cat = "typo"
            elif key.split("@", 1)[0] in ROLE_NAMES:
                cat = "role"
            else:
                cat = "excluded" if key in excl else "eligible"
            self.category[i] = cat
        c = Counter(self.category)
        self.totals = {k: c.get(k, 0) for k in CATEGORIES}
        self.totals["total"] = n
        self.totals["invalid"] = self.totals["malformed"] + self.totals["too_long"]
        self.totals["review"] = self.totals["typo"] + self.totals["role"]
        self.totals["unique"] = len(usable)
        self.totals["suppression_list"] = len(supp)

    def reason(self, i):
        """Plain-language reason a row was put in its category."""
        cat, e = self.category[i], self.emails[i]
        if cat == "malformed":
            return malformed_reason(e)
        if cat == "too_long":
            return too_long_reason(e)
        if cat == "duplicate":
            return f"same address as row {self.first_row[i]}"
        if cat == "suppressed":
            return "on the local suppression list"
        if cat == "typo":
            return f"may be a typo of {self.typos[self.domain[i]]}"
        if cat == "role":
            return f"{e.split('@', 1)[0].lower()}@ is a shared mailbox, not a person"
        return "already handled" if cat == "excluded" else ""

    def domain_counts(self):
        """[{domain, count}] largest first, built from the data (nothing hardcoded)."""
        return [{"domain": d, "count": n} for d, n in sorted(self.domains.items(), key=lambda x: (-x[1], x[0]))]

    def rows_in(self, categories):
        """Row indexes (file order) whose category is one of categories."""
        cats = set(categories)
        return [i for i, c in enumerate(self.category) if c in cats]

    def query(self, filter="all", domain="", search="", page=0, page_size=100):
        """One page of matching rows plus the match count. Row numbers default to 1-based data rows."""
        cats = FILTERS.get(filter)
        cats = None if cats is None else set(cats)
        s = search.strip().lower()
        key = (filter, domain, s)
        if self._hits_key != key:
            self._hits = (range(len(self.emails)) if cats is None and not domain and not s else
                          [i for i, e in enumerate(self.emails)
                           if (cats is None or self.category[i] in cats)
                           and (not domain or self.domain[i] == domain)
                           and (not s or s in e.lower())])
            self._hits_key = key
        hits = self._hits
        pages = max(1, -(-len(hits) // page_size))
        page = min(max(0, page), pages - 1)
        rows = [{"row": self.row_numbers[i], "email": self.emails[i], "domain": self.domain[i] or "—",
                 "category": LABELS[self.category[i]], "status": self.category[i], "reason": self.reason(i)}
                for i in hits[page * page_size:(page + 1) * page_size]]
        return {"rows": rows, "matches": len(hits), "page": page, "pages": pages}
