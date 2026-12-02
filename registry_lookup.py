"""
STAGE 2c - REGISTRY LINKS (the reverse direction).

verify.py / classify.py ask DataCite about identifiers found IN the text ("what is this id?").
This module asks the opposite: "which datasets does DataCite tie to THIS paper?" -- i.e. dataset
records whose own metadata (relatedIdentifiers) point at the paper's DOI. Deterministic, cached.

Per paper it:
  1. checks the paper's DOI (title of the DOI record must match the paper's first page; if not,
     tries the DOIs printed on the first page). A wrong paper DOI would link the wrong datasets.
  2. fetches the DataCite records that point at that DOI (datasets/software/collections only),
     collapsing version + concept DOIs of the same dataset into one group.
  3. merges them into the paper's candidates:
       - group already found in the text        -> tagged registry="linked" (+datacite source)
       - a declared id that did NOT resolve and is a near-miss of a linked DOI (OCR/typo/
         line-break artefact)                     -> repaired to the registered DOI
       - the dataset's landing page is cited instead of its DOI (e.g. an SND catalogue URL)
                                                  -> NEW candidate, registry="linked (landing page in text)"
       - otherwise                                -> NEW candidate, registry="not in text"
  No per-repository patterns: what to look for in the text comes from each DataCite record itself
  (its DOI, its versions, its landing-page URL), so new repositories need no maintenance.

Public API:
  RegistryCache(path)                    -- disk cache (titles + reverse lookups)
  check_paper_doi(doi, head, cache, hint="") -> (doi, status)  status: confirmed / corrected / found / unconfirmed
  cache.prefetch_orcids(dois)            -- Crossref ORCIDs, 50 papers per request
  cache.openalex_doi(work_id)            -> the DOI OpenAlex has for a work id
  reverse_links(doi, cache)              -> [link dicts]
  attach(cands, links)                   -> mutates cands in place, returns the new candidates
"""
import json, os, re, time
from urllib.parse import urlparse
from patterns import DOI_RX, clean_doi
from net import S, transient, failed, pmap, save_json   # shared HTTP session; "no answer" bookkeeping
DATA_TYPES   = {"dataset", "software", "collection"}            # same set as verify.py
VERSION_RELS = {"hasversion", "isversionof", "isnewversionof", "ispreviousversionof"}
VERDICT      = "data-verified (DataCite link)"

def _bare(doi):
    """'https://doi.org/10.X/Y' / 'doi:10.X/Y' -> '10.x/y'."""
    return re.sub(r"^(https?://(dx\.)?doi\.org/|doi:)", "", (doi or "").strip(), flags=re.I).lower()

def orcid(s):
    """'https://orcid.org/0000-0001-2345-678X' -> '0000-0001-2345-678X' ('' if not an ORCID)."""
    m = re.search(r"\d{4}-\d{4}-\d{4}-\d{3}[\dX]", s or "", re.I)
    return m.group(0).upper() if m else ""

def landing_tail(url):
    """The stable, identifier-like end of a landing-page URL: its last two path segments, the last
    one containing >=3 digits, minus a trailing version ('/1'). The host is ignored on purpose --
    repositories move domains (snd.gu.se -> researchdata.se) but keep the catalogue id.
      https://researchdata.se/catalogue/dataset/2023-205/1 -> 'dataset/2023-205'
    '' when the URL has no such segment (then only the DOI is looked for)."""
    segs = [s for s in urlparse(url or "").path.lower().split("/") if s]
    while segs and re.fullmatch(r"v?\d{1,2}", segs[-1]): segs.pop()
    if len(segs) < 2 or not re.search(r"\d{3}", segs[-1]): return ""
    return "/".join(segs[-2:])

def same_record(url, doi, landing=""):
    """Does this web link point to the same record as this DOI? Compared on the link's id-like last
    segment: it must end the DOI (zenodo.org/records/8368205 ~ 10.5281/zenodo.8368205) or end the
    DOI's own landing page from DataCite. No per-repository rules; only used within one paper."""
    t = landing_tail(url).split("/")[-1]
    if not t: return False
    d = (doi or "").lower()
    if re.search(r"[./_-]" + re.escape(t) + r"$", d): return True
    return bool(landing) and landing_tail(landing).split("/")[-1] == t

# ---------------------------------------------------------------- cache
class RegistryCache:
    def __init__(self, path=".registry_cache.json"):
        self.path, self.d = path, {}
        if os.path.exists(path):
            try: self.d = json.load(open(path, encoding="utf-8"))
            except Exception: self.d = {}
    def save(self):
        save_json(self.path, self.d)

    def _csl(self, doi):
        """One doi.org request (CSL JSON) fills title, year, journal and publisher together -- they used to
        be four requests for the same record. Keys already cached are kept as they are. Only lasting
        answers are cached: 200, and 404/410 (no such DOI: empty title). Rate limit / server error /
        network: nothing cached, asked again next run."""
        d = doi.lower()
        try:
            r = S.get("https://doi.org/" + doi, headers={"Accept": "application/vnd.citationstyles.csl+json"},
                      timeout=15, allow_redirects=True)
        except Exception:
            return
        if r.status_code in (404, 410):
            self.d.setdefault("title|" + d, "")
            return
        if r.status_code != 200:
            return
        try:
            j = r.json()
        except ValueError:
            return
        t = j.get("title", "")
        if isinstance(t, list): t = t[0] if t else ""
        # markup in titles ("VO<mml:math ...>x</mml:math>/TiO2") would break the word match
        self.d.setdefault("title|" + d, re.sub(r"<[^>]+>", "", t or ""))
        # year: CSL `issued` (Crossref and DataCite alike)
        parts = (j.get("issued") or j.get("published-print") or j.get("published-online") or {}).get("date-parts") or [[]]
        self.d.setdefault("year|" + d, str(parts[0][0]) if parts and parts[0] and parts[0][0] else "")
        # journal (or other container); '' for reports, preprints and the like
        c = j.get("container-title") or ""
        self.d.setdefault("journal|" + d, (c[0] if isinstance(c, list) and c else c if isinstance(c, str) else "").strip())
        self.d.setdefault("publisher|" + d, (j.get("publisher") or "").strip())

    def _get(self, field, doi):
        k = field + "|" + doi.lower()
        if k not in self.d:
            self._csl(doi)
        return self.d.get(k, "")

    def title(self, doi):
        return self._get("title", doi)

    def year(self, doi):
        """Publication year from the DOI's own metadata (CSL `issued`; Crossref and DataCite alike)."""
        return self._get("year", doi)

    def journal(self, doi):
        """Journal (or other container) the paper appeared in, from the DOI's own metadata (CSL
        `container-title`); '' for reports, preprints and the like."""
        import html
        return html.unescape(self._get("journal", doi))     # "Antennas &amp; Propagation"

    def publisher(self, doi):
        """Publisher of the paper (CSL `publisher`), legal-form suffixes dropped so the same publisher
        groups together: "Elsevier BV" -> "Elsevier", "MDPI AG" -> "MDPI". As the registry names it -- no
        list of publishers (Taylor & Francis registers as "Informa UK Limited")."""
        k = "publisher|" + doi.lower()
        if k not in self.d:
            self._csl(doi)
        if k not in self.d:
            return ""
        import html
        p = html.unescape(self.d[k])
        p = re.sub(r"\s*\([A-Za-z]{2,6}\)$", "", p)        # "American Chemical Society (ACS)", "(PLoS)"
        return re.sub(r"[,\s]+(?:B\.?V\.?|AG|GmbH|LLC|Ltd\.?|Limited|Inc\.?|S\.?A\.?|SA|AB|Oy|plc|Co\.?)$", "", p).strip()

    def crossref_search(self, head):
        """Top Crossref matches for the first page text -> [(doi, title)]. Only ever used through
        the title check, so a loose search hit can't slip through."""
        q = re.sub(r"\s+", " ", head or "").strip()[:300]
        k = "xref|" + q.lower()
        if not q: return []
        if k not in self.d:
            try:
                r = S.get("https://api.crossref.org/works",
                          params={"query.bibliographic": q, "rows": 3, "select": "DOI,title"}, timeout=30)
                r.raise_for_status()
                self.d[k] = [(it["DOI"].lower(), (it.get("title") or [""])[0])
                             for it in r.json()["message"]["items"]]
            except Exception:
                return []                                   # network error: don't cache, retry next run
            time.sleep(0.1)
        return self.d[k]

    def paper_orcids(self, doi):
        """ORCIDs of the paper's authors from Crossref (or DataCite for DataCite-registered papers).
        Often partial -- not every author has / registered one."""
        k = "orcid|" + doi.lower()
        if k not in self.d:
            try:
                r = S.get(f"https://api.crossref.org/works/{doi}", timeout=30)
                if r.status_code == 200:
                    ids = [a.get("ORCID") for a in r.json()["message"].get("author", [])]
                else:
                    # Crossref busy is not "not a Crossref DOI": an empty list cached here would weaken the
                    # own/reused judgement for good
                    if transient(r.status_code):
                        failed(f"Crossref ORCIDs {doi}: HTTP {r.status_code}"); return []
                    r = S.get(f"https://api.datacite.org/dois/{doi}", timeout=30)
                    if transient(r.status_code):
                        failed(f"DataCite ORCIDs {doi}: HTTP {r.status_code}"); return []
                    ids = [n.get("nameIdentifier") for c in (r.json()["data"]["attributes"].get("creators") or [])
                           for n in c.get("nameIdentifiers") or []] if r.status_code == 200 else []
            except Exception as e:
                failed(f"ORCIDs {doi}: {type(e).__name__}")
                return []                                   # network error: don't cache, retry next run
            self.d[k] = sorted({orcid(i) for i in ids if orcid(i)})
            time.sleep(0.05)
        return self.d[k]

    def prefetch_orcids(self, dois):
        """Author ORCIDs for many papers at once: one Crossref request per 50 DOIs (filter=doi:a,doi:b,...)
        instead of one per paper. Same record and field as paper_orcids(); DOIs Crossref does not return
        (DataCite-registered, unknown) are left for paper_orcids() to ask one by one."""
        todo = sorted({d.lower() for d in dois if d and "," not in d and "orcid|" + d.lower() not in self.d})
        chunks = [todo[i:i + 50] for i in range(0, len(todo), 50)]
        def one(chunk):
            try:
                r = S.get("https://api.crossref.org/works", timeout=60,
                          params={"filter": ",".join("doi:" + d for d in chunk), "rows": 100, "select": "DOI,author"})
                if r.status_code != 200:
                    return                                  # each DOI is then asked alone (and counted if it fails)
                for it in r.json()["message"]["items"]:
                    ids = [a.get("ORCID") for a in it.get("author", [])]
                    self.d["orcid|" + it["DOI"].lower()] = sorted({orcid(i) for i in ids if orcid(i)})
            except Exception:
                return
        pmap(one, chunks, label="Crossref ORCIDs (50 per request)", every=10)

    def openalex_doi(self, work_id):
        """The DOI OpenAlex has for a work id ('W2399460123' or its URL) -> '10.x/y', '' if it has none.
        For papers the LLM output lists with an OpenAlex id but no DOI. One free request per work
        (OpenAlex charges only for searches and lists, not for fetching a single work)."""
        w = (work_id or "").strip().rstrip("/").rsplit("/", 1)[-1]
        if not re.fullmatch(r"W\d+", w, re.I): return ""
        k = "oadoi|" + w.upper()
        if k not in self.d:
            try:
                r = S.get("https://api.openalex.org/works/" + w.upper(), params={"select": "id,doi"}, timeout=30)
            except Exception as e:
                failed(f"OpenAlex DOI {w}: {type(e).__name__}"); return ""
            if transient(r.status_code):
                failed(f"OpenAlex DOI {w}: HTTP {r.status_code}"); return ""
            self.d[k] = _bare(r.json().get("doi") or "") if r.status_code == 200 else ""
        return self.d[k]

    def links(self, doi):
        k = "links2|" + doi.lower()
        if k not in self.d:
            q = f'relatedIdentifiers.relatedIdentifier:("{doi}" OR "https://doi.org/{doi}")'
            try:
                r = S.get("https://api.datacite.org/dois", params={"query": q, "page[size]": 100}, timeout=30)
                r.raise_for_status()
                self.d[k] = [_link(x, doi) for x in r.json().get("data", [])]
            except Exception:
                return []                                   # network error: don't cache, retry next run
            time.sleep(0.1)
        return self.d[k]

def _link(rec, paper_doi):
    a = rec.get("attributes", {})
    rels = a.get("relatedIdentifiers") or []
    return {
        "identifier": rec.get("id", "").lower(),
        "url":        a.get("url") or "",
        "type":       ((a.get("types") or {}).get("resourceTypeGeneral") or "").lower(),
        "publisher":  a.get("publisher") or "",
        "relation":   ",".join(sorted({r.get("relationType", "") for r in rels
                                       if _bare(r.get("relatedIdentifier")) == paper_doi.lower()})),
        "versions":   sorted({_bare(r.get("relatedIdentifier")) for r in rels
                              if (r.get("relationType") or "").lower() in VERSION_RELS
                              and (r.get("relatedIdentifierType") or "").upper() == "DOI"}),
        "is_concept": any((r.get("relationType") or "").lower() == "hasversion" for r in rels),
    }

# ---------------------------------------------------------------- 1. paper DOI check
def _words(s):
    # letters only: formulas with subscripts are written "CsGeCl\n 3" in the registry and "CsGeCl3" in
    # the PDF; without the digits both give "csgecl"
    return {w for w in re.findall(r"[a-z]+", (s or "").lower()) if len(w) >= 4}

def _title_matches(title, head):
    tw = _words(title)
    return len(tw) >= 3 and len(tw & _words(head)) / len(tw) >= 0.7

def check_paper_doi(doi, head, cache, hint=""):
    """doi: the paper DOI we were given (may be blank/wrong). head: the paper's first-page text.
    hint: a DOI from elsewhere when none was given (OpenAlex, from the work id in the LLM output).
    Returns (doi, status). The record's title must match the first page. Tried in order: the given
    DOI -> the hint -> DOIs printed on the first page -> a Crossref bibliographic search on the first page.
    status: confirmed / corrected / found (none given) / unconfirmed (-> no reverse lookup)."""
    given = _bare(doi)
    tries = [given] if given else []
    if hint and _bare(hint) not in tries: tries.append(_bare(hint))
    for m in DOI_RX.finditer(head or ""):
        d = clean_doi(m.group(0))
        if d not in tries: tries.append(d)
    for d in tries:
        if _title_matches(cache.title(d), head):
            return d, ("confirmed" if d == given else "corrected" if given else "found")
    for d, t in cache.crossref_search(head):
        if _title_matches(t, head):
            return d, ("corrected" if given else "found")
    return given, "unconfirmed"

# ---------------------------------------------------------------- 2. reverse lookup
def reverse_links(doi, cache):
    """DataCite records that point at the paper DOI, data types only."""
    return [l for l in cache.links(doi) if l["type"] in DATA_TYPES and l["relation"]]

def _groups(links):
    """Union version/concept DOIs of the same dataset (HasVersion / IsVersionOf ...)."""
    links = [dict(l) for l in links]                        # copies: never write into the cache
    parent = {}
    def find(x):
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]; x = parent[x]
        return x
    for l in links:
        find(l["identifier"])
        for v in l["versions"]: parent[find(v)] = find(l["identifier"])
    base = {}                                               # figshare-style 'X' and 'X.v1' = same item
    for l in links:
        b = re.sub(r"\.v\d+$", "", l["identifier"])
        if b in base: parent[find(l["identifier"])] = find(base[b])
        else:         base[b] = l["identifier"]
    out = {}
    for l in links: out.setdefault(find(l["identifier"]), []).append(l)
    for root, ls in out.items():                            # carry the unlinked version ids too
        ids = {x for x in list(parent) if find(x) == root}
        for l in ls: l["_group"] = ids
    return list(out.values())

# ---------------------------------------------------------------- 3. merge into candidates
def _near(a, b):
    """a (from the text) is a near-miss of b (registered): same DOI prefix and either
    <=2 edits (OCR / typo) or b plus ONE glued-in chunk of <=8 chars (two-column line break)."""
    if a == b or a.split("/")[0] != b.split("/")[0]: return False
    if 0 < len(a) - len(b) <= 8:
        p = len(os.path.commonprefix([a, b])); s = len(os.path.commonprefix([a[::-1], b[::-1]]))
        if p + s >= len(b): return True
    if abs(len(a) - len(b)) > 2: return False
    prev = list(range(len(b) + 1))                          # Levenshtein, tiny strings
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1] <= 2

def _blank(ident, link):
    from detect_union import _blank_attrs
    return {"identifier": ident, "kind": "doi", "source": "datacite", **_blank_attrs(),
            "found_in": "", "found_in_all": "", "in_das": False, "verdict": VERDICT,
            "registry": "not in text", "registry_relation": link["relation"]}

def attach(cands, links, text_lc=""):
    """Merge DataCite links into ONE paper's (already verified) candidates. Mutates in place;
    returns the list of new candidates (also appended to cands). text_lc: the paper's normalised,
    lowercased text, searched for each dataset's landing-page tail. A new candidate cited that way
    carries `_probe` (the matched tail) so the caller can locate it (DAS / body / references)."""
    by_id = {c["identifier"].lower(): c for c in cands if c.get("kind") == "doi"}
    # the paper may cite another version than the one DataCite links ("…k5p45z33kb.2" vs ".3", Mendeley
    # Data; "….v1" vs ".v2", figshare): same dataset when only a short version number differs
    def vbase(x):
        b = re.sub(r"\.v?\d{1,2}$", "", x)
        return b if b != x and len(b.rsplit("/", 1)[-1]) >= 6 else x
    by_base = {}
    for i, c in by_id.items(): by_base.setdefault(vbase(i), c)
    added = []
    for group in _groups(links):
        ids = group[0]["_group"]
        rel = ",".join(sorted({l["relation"] for l in group}))
        in_text = [by_id[i] for i in ids if i in by_id]
        if not in_text:
            in_text = list({id(c): c for c in (by_base.get(vbase(i)) for i in ids) if c}.values())
        if in_text:                                         # already found -- corroborate it
            for c in in_text:
                c["registry"] = "linked"; c["registry_relation"] = rel
                if "datacite" not in c["source"]: c["source"] += "+datacite"
            continue
        # a declared id that didn't resolve but is a near-miss of a linked DOI -> repair it
        unresolved = [c for c in by_id.values() if not str(c.get("verdict", "")).startswith("data-verified")
                      and not c.get("registry")]
        hits = [(c, l) for c in unresolved for l in group if _near(c["identifier"].lower(), l["identifier"])]
        if len({id(c) for c, _ in hits}) == 1:              # exactly one text id -> unambiguous
            c, l = hits[0]
            c["registry"] = f"repaired (text had {c['identifier']})"; c["registry_relation"] = rel
            c["identifier"] = l["identifier"]; c["verdict"] = VERDICT
            if "datacite" not in c["source"]: c["source"] += "+datacite"
            continue
        # no DOI in the text -> one new candidate per dataset (prefer the concept DOI). If the paper
        # cites the dataset's landing page instead, it IS cited (counts); otherwise 'not in text'.
        rep = next((l for l in group if l["is_concept"]), group[0])
        nc = _blank(rep["identifier"], rep); nc["registry_relation"] = rel
        tails = sorted({t for l in group for t in [landing_tail(l.get("url"))] if t})
        hit = next((t for t in tails if text_lc and t in text_lc), "")
        if hit:
            nc["registry"] = "linked (landing page in text)"; nc["source"] = "datacite+text"; nc["_probe"] = hit
        others = len(ids) - 1
        if others: nc["registry"] += f" (+{others} version{'s' if others > 1 else ''})"
        added.append(nc)
    cands.extend(added)
    return added
