"""
CLASSIFY - assign provenance (own/reused) and openness (open/restricted) to each
VERIFIED dataset.

own vs reused, in priority order:
  1a. ORCID overlap - a dataset creator's ORCID is one of the paper authors' ORCIDs -> own.
      (No overlap proves nothing -- not every author has an ORCID -- so it falls through to 1b.)
  1b. creator name overlap - a dataset's DataCite creator surname found as a whole word on the
      paper's first page, AND a second signal: 2+ different creators match, the id is in the data
      statement, an own-verb, or the LLM says the authors created it. One surname alone can be a
      namesake (D-039). Named creators, none of them on the first page -> reused.
  2. own-verb in the evidence/DAS sentence ("we submitted/deposited ...")
  3. the LLM's created_by_authors judgment (carried from the detect stage)
  4. in-text location (references-only -> reused)
  5. unknown  (flag, don't guess)

openness:
  - LLM said is_open == False               -> restricted
  - DataCite access right says closed / restricted / embargoed -> restricted
  - registry-verified dataset               -> open (controlled-access repos -> restricted)
  - a live github/osf/url deposit           -> open
  - else                                     -> unknown
"""
import json, os, time, re
from patterns import OWN_VERBS, REUSE_CUE   # own-provenance verbs / outside-source cues, single source
from registry_lookup import orcid
from fields import dataset_subjects
from net import S, transient, failed   # shared HTTP session; "no answer" bookkeeping

class NoAnswer(Exception):
    """A registry gave no usable answer (429 / 5xx / network): ask again next run, never cache."""

def _surnames(meta):
    out = []
    for a in (meta.get("author") or []):
        fam = a.get("family") or a.get("literal") or ""
        if fam: out.append(fam.strip().lower().split()[-1])   # last token handles "Van Den Brink"
    return out

def _csl(doi):
    """CSL record from doi.org; None if the DOI has none (404 etc.). NoAnswer on 429 / 5xx / network."""
    try:
        r = S.get("https://doi.org/" + doi, headers={"Accept": "application/vnd.citationstyles.csl+json"},
                  timeout=15, allow_redirects=True)
    except Exception as e:
        raise NoAnswer(f"doi.org {doi}: {type(e).__name__}")
    if transient(r.status_code): raise NoAnswer(f"doi.org {doi}: HTTP {r.status_code}")
    return r.json() if r.status_code == 200 else None

def _datacite(doi):
    """Full DataCite record (rights, ORCIDs) + the name of the repository that registered it
    (the DataCite client, e.g. 'Swedish National Data Service', 'SciLifeLab Data Repository').
    `publisher` is the responsible institution and often hides the repository, so both are kept.
    None for non-DataCite DOIs (e.g. Crossref). NoAnswer on 429 / 5xx / network: falling back to doi.org
    then would cache a record without access or repository for good."""
    try:
        r = S.get(f"https://api.datacite.org/dois/{doi}", params={"include": "client"}, timeout=15)
    except Exception as e:
        raise NoAnswer(f"DataCite {doi}: {type(e).__name__}")
    if transient(r.status_code): raise NoAnswer(f"DataCite {doi}: HTTP {r.status_code}")
    if r.status_code != 200: return None
    j = r.json()
    a = dict(j["data"]["attributes"])
    cl = [x for x in j.get("included") or [] if x.get("type") in ("clients", "repositories")]
    a["_repository"] = (cl[0].get("attributes") or {}).get("name", "") if cl else ""
    return a

def _rights(rights_list):
    """DataCite rightsList -> (licence, access). access = open / restricted / '' from the
    info:eu-repo/semantics/*Access vocabulary; licence = the first non-access entry."""
    lic, access = "", ""
    for r in rights_list or []:
        uri = (r.get("rightsUri") or "").lower()
        m = re.search(r"semantics/(open|closed|restricted|embargoed|metadataonly)access", uri)
        if m:
            access = access or ("open" if m.group(1) == "open" else "restricted")
        elif not lic:
            lic = r.get("rightsIdentifier") or r.get("rightsUri") or r.get("rights") or ""
    return lic, access

class MetaCache:
    """Cached registry lookups per DOI: creators (+ORCIDs), publisher, repository, licence, access.
    DataCite's own API first (it carries rights + ORCIDs); doi.org CSL as the fallback (Crossref)."""
    def __init__(self, path=".meta_cache.json"):
        self.path, self.d = path, {}
        if os.path.exists(path):
            try: self.d = json.load(open(path, encoding="utf-8"))
            except Exception: self.d = {}
    def record(self, doi):
        empty = {"creators": [], "orcids": [], "publisher": "", "repository": "", "license": "", "access": "",
                 "subjects": [], "url": "", "type": ""}
        if not doi: return empty
        k = "rec6|" + doi.lower()                            # rec6: + resource type (Dataset / Software ...)
        if k not in self.d:
            try:
                a = _datacite(doi)
                m = None if a else (_csl(doi) or {})
            except NoAnswer as e:
                failed(str(e))
                return empty                                  # this run only; not cached, asked again next run
            if a:
                cr = a.get("creators") or []
                lic, access = _rights(a.get("rightsList"))
                self.d[k] = {
                    "creators":  [(c.get("familyName") or c.get("name") or "").split(",")[0].strip().lower().split()[-1]
                                  for c in cr if (c.get("familyName") or c.get("name") or "").strip()],
                    "orcids":    sorted({orcid(n.get("nameIdentifier")) for c in cr
                                         for n in c.get("nameIdentifiers") or [] if orcid(n.get("nameIdentifier"))}),
                    "publisher": a.get("publisher") or "", "repository": a.get("_repository") or "",
                    "license": lic, "access": access, "url": a.get("url") or "",   # landing page
                    "subjects":  dataset_subjects(a),                # SSIF / FOS, for the field cross-check
                    "type":      (a.get("types") or {}).get("resourceTypeGeneral") or ""}
            else:
                lic, L = "", m.get("license")
                if isinstance(L, list) and L:
                    lic = L[0].get("URL", "") if isinstance(L[0], dict) else str(L[0])
                self.d[k] = {**empty, "creators": _surnames(m), "publisher": m.get("publisher", "") or "",
                             "license": lic, "type": "Software" if m.get("type") == "software" else ""}
            time.sleep(0.05)
        return self.d[k]
    def zenodo_communities(self, doi):
        """Zenodo communities a Zenodo record belongs to, as [(slug, title)], from Zenodo's own API (more
        complete than DataCite's relatedIdentifiers). Cached. [] for non-Zenodo DOIs or on no answer."""
        m = re.match(r"(?i)^10\.5281/zenodo\.(\d+)$", doi or "")
        if not m: return []
        k = "zcomm|" + m.group(1)
        if k not in self.d:
            try:
                r = S.get(f"https://zenodo.org/api/records/{m.group(1)}", timeout=20)
                if r.status_code != 200: return []
                j = r.json()
                ids = [c.get("id") for c in (j.get("metadata", {}).get("communities") or []) if c.get("id")]
                ids = ids or list((j.get("parent", {}).get("communities") or {}).get("ids") or [])
                out = []
                for cid in ids:
                    c = S.get(f"https://zenodo.org/api/communities/{cid}", timeout=20)
                    cj = c.json() if c.status_code == 200 else {}
                    out.append([cj.get("slug") or cid, (cj.get("metadata") or {}).get("title") or ""])
                    time.sleep(0.1)
                self.d[k] = out
            except Exception:
                return []                                      # network error: don't cache
        return [tuple(x) for x in self.d[k]]

    def run_study(self, acc):
        """The INSDC study (and project) a run / experiment / sample belongs to, from ENA:
        ERR1995253 -> {'ERP022986', 'PRJEB20178'}. Empty set if unknown. Cached."""
        k = "study|" + acc.upper()
        if k not in self.d:
            try:
                r = S.get("https://www.ebi.ac.uk/ena/portal/api/filereport",
                          params={"accession": acc, "result": "read_run", "format": "json",
                                  "fields": "study_accession,secondary_study_accession"}, timeout=20)
                if transient(r.status_code):                   # busy / server error: not "no study"
                    failed(f"ENA {acc}: HTTP {r.status_code}"); return set()
                rows = r.json() if r.status_code == 200 else []
                self.d[k] = sorted({v for row in rows for v in (row.get("study_accession"),
                                                               row.get("secondary_study_accession")) if v})
            except Exception as e:
                failed(f"ENA {acc}: {type(e).__name__}")
                return set()                                   # network error: don't cache
            time.sleep(0.1)
        return set(self.d[k])

    def save(self):
        json.dump(self.d, open(self.path, "w", encoding="utf-8"), ensure_ascii=False)

# NOTE: an optional LLM referee once sat here (last-resort own/reused via a local/HPC model).
# It was tested on a 31B model over the full corpus and changed no correct call, so it was removed;
# provenance is now fully deterministic. The experiment is kept in a private archive, not this repo.

def status(cand):
    """Confidence bucket for a candidate, using the verify verdict + whether it's in the DAS.
    A candidate the authors *declared* in the DAS but we couldn't confirm is 'likely', not noise."""
    v = cand.get("verdict", ""); in_das = cand.get("in_das")
    if v.startswith("data-verified"):              return "confirmed"
    if v.startswith("not-data"):                                         # registry says not a dataset:
        # ...but the paper's own data statement points to it as its data (e.g. data uploaded to Zenodo with
        # the type "Journal article"): declared, so 'likely' -- shown on Tool check, not dropped
        if in_das and cand.get("created_by_authors") is True:  return "likely-wrong-type"
        return "not-data"                                                # a cited article
    if in_das:                                                           # declared, but unconfirmed
        if v.startswith("dead") or "not-found" in v: return "likely-broken-link"
        if v.startswith("resolves"):                 return "likely-no-doi"
        return "likely-unchecked"
    return "noise"                                                       # not declared + unconfirmed = reference

def _das_window(ident, das_text):
    """The DAS text around this id (sentence-ish context for the own-verb check)."""
    das = das_text or ""
    i = das.lower().find((ident or "").lower())
    return das[max(0, i - 160):i + 60] if i >= 0 else ""

def _name_in(surname, header):
    """Surname as a whole word in the paper's first page: "tan" must not match "constantly". PDF text
    often glues the ORCID icon ("iD") or a footnote number onto a name ("serghiouid1,2"); both allowed."""
    return re.search(r"(?<![^\W\d_])" + re.escape(surname) + r"(?:id)?(?![^\W\d_])", header) is not None

def classify(cand, dataset_creators, paper_header, das_text="", found_in="",
             dataset_orcids=(), paper_orcids=(), access=""):
    """paper_header: the paper's first-page text (author block). das_text: optional DAS text.
    found_in: coarse in-text location (das/body/supplement/references) -- a weak provenance nudge.
    dataset_orcids / paper_orcids: creator / author ORCIDs (either may be partial or empty).
    access: DataCite access right ('open' / 'restricted' / '')."""
    hdr = (paper_header or "").lower()
    dc  = [s for s in (dataset_creators or []) if len(s) >= 3]
    ctx = cand.get("evidence") or _das_window(cand.get("identifier", ""), das_text)
    orcid_hit = bool(set(dataset_orcids or ()) & set(paper_orcids or ()))
    names    = {s for s in dc if _name_in(s, hdr)} if hdr else set()
    name_hit = bool(names)
    own_verb = bool(ctx and OWN_VERBS.search(ctx) and not REUSE_CUE.search(ctx))
    flag     = cand.get("created_by_authors")
    flag_sig = "own" if flag is True else ("reused" if flag is False else None)
    # --- provenance: deterministic signals only, in priority order; never a guess.
    if orcid_hit:                                      # same person, by ORCID -- strongest signal
        prov, by = "own", "orcid-overlap"
    elif name_hit and (len(names) >= 2 or found_in == "das" or own_verb or flag is True):
        # one shared surname can be a namesake, or an organisation name matching a word ("Research")
        # (user, 2026-11-26, D-039). It counts with a second signal: two or more different creators are
        # authors, the id is in the data statement, "we deposited", or the LLM says the authors made it
        prov, by = "own", "creator-overlap"
    elif dc and hdr and not name_hit:                  # named creators, none of them an author: others' data
        prov, by = "reused", "creator-overlap"
    else:                                              # no ORCID / name match without backing -> ladder
        # own-verb on ctx (= DFP's evidence sentence, else the DAS window): "we submitted/deposited".
        if   own_verb:
            prov, by = "own", "own-verb"
        elif flag_sig:                                 prov, by = flag_sig, "dfp-flag"
        elif found_in == "references":                 prov, by = "reused", "location"
        else:                                          # every deterministic signal silent
            prov, by = "unknown", ""                   # flagged honestly, never guessed
    cand["provenance_by"] = by
    # --- openness ---
    v = cand.get("verdict", "")
    if cand.get("is_open") is False:               openness = "restricted"
    elif access == "restricted":                   openness = "restricted"   # DataCite access right
    elif v.startswith("data-verified"):            openness = "restricted" if "EGA" in v else "open"
    elif v.startswith("resolves"):                 openness = "open"
    else:                                          openness = "unknown"
    return prov, openness
