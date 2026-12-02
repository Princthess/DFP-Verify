"""
ORCHESTRATOR - detect-union -> verify -> registry links (DataCite reverse) -> classify -> fuse, end to end.

Edit the CONFIG block for your corpus. Inputs:
  TEXT_DIR    folder of paper .txt files   (drives the regex detector)
  DFP_CSV     the LLM detector's output     (required; the run stops if it is missing)
Outputs: OUT_DIR/summary.csv (headline), per_dataset.csv, merged_output.csv ; registry lookups cached.
"""
import os, re, csv, glob, sys
from collections import Counter
import config; config.load_env()   # read a local .env into os.environ before the core modules read it
from patterns import GH_RX
import detect_union, verify, fuse, classify, sections, registry_lookup, selfcheck, fields, statements, net

# ----------------------------------- CONFIG -----------------------------------
TEXT_DIR   = r"path/to/paper_txt"            # folder of per-paper .txt (the regex detector's input)
DFP_CSV    = r"path/to/dfp_output.csv"       # DFP's own output CSV
OUT_DIR    = os.path.join(os.path.dirname(__file__), "output")
CACHE      = os.path.join(os.path.dirname(__file__), ".verify_cache.json")
# ----------------------------------------------------------------------------------

def stem(s): return os.path.splitext(os.path.basename(str(s).replace("\\", "/")))[0].lower()

# "data", "data files", "datasets" -- not "metadata"
SAYS_DATA = re.compile(r"(?i)(?<!meta)\bdata(?:\s*sets?|\s+files?)?\b|\bdatasets?\b")

def _write_run_info(out_dir, text_dir, dfp_csv, n_papers, extra=None):
    """run_info.json next to the outputs: what this run was -- the report prints it, and yearly runs can be
    compared knowing which tool version counted them. Corpus name: DV_CORPUS, else the text folder's
    parent folder name (".../260526/_text" -> "260526")."""
    import json, subprocess, datetime
    here = os.path.dirname(os.path.abspath(__file__))
    def git(*a):
        try: return subprocess.run(["git", *a], cwd=here, capture_output=True, text=True, timeout=10).stdout.strip()
        except Exception: return ""
    version = git("rev-parse", "--short", "HEAD")
    if version and git("status", "--porcelain", "--untracked-files=no"):
        version += " + local changes"
    td = os.path.abspath(text_dir)
    corpus = os.environ.get("DV_CORPUS") or os.path.basename(os.path.dirname(td) if os.path.basename(td).startswith("_") else td)
    info = {"run_date": datetime.date.today().isoformat(), "corpus": corpus, "papers": n_papers,
            "tool_version": version, "llm_csv": os.path.basename(dfp_csv or ""),
            "org_name": os.environ.get("DV_ORG_NAME", ""),   # whose Zenodo communities count as "ours"
            **(extra or {})}
    json.dump(info, open(os.path.join(out_dir, "run_info.json"), "w", encoding="utf-8"), indent=1)

def _homepage(url):
    """A site's front page, not a record: no query, at most one path segment, and no digits in the path
    ("https://snd.gu.se/en", "https://www.ebi.ac.uk/pride/"). Records carry an id ("…/dataset/2023-205")."""
    from urllib.parse import urlsplit
    u = urlsplit(url if "://" in url else "https://" + url)
    segs = [s for s in u.path.split("/") if s]
    return not u.query and len(segs) <= 1 and not re.search(r"\d", u.path)

def main(text_dir=None, dfp_csv=None, out_dir=None, cache=None):
    """Run the whole pipeline. Paths resolve: explicit arg > env (DV_TEXT_DIR / DV_DFP_CSV /
    DV_OUT_DIR, e.g. from a .env) > the CONFIG block. So `python run_pipeline.py` works with a
    .env or an edited CONFIG; the integrated wrapper (run_integrated.py) passes its own paths.
    Each step below is a function further down, in the same order."""
    TEXT_DIR   = text_dir or os.environ.get("DV_TEXT_DIR") or globals()["TEXT_DIR"]
    DFP_CSV    = dfp_csv   or os.environ.get("DV_DFP_CSV") or globals()["DFP_CSV"]
    OUT_DIR    = out_dir   or os.environ.get("DV_OUT_DIR") or globals()["OUT_DIR"]
    CACHE      = cache     if cache is not None else globals()["CACHE"]
    # optional steps (in .env): DV_FIELDS=off skips the research-field lookup (Swepub / OpenAlex)
    use_fields = os.environ.get("DV_FIELDS", "on").strip().lower() not in ("off", "no", "0", "false")

    dfp_by, paper_doi, paper_meta = read_llm_output(DFP_CSV)
    per_paper, all_cands, papers = find_candidates(TEXT_DIR, dfp_by, paper_meta)
    print("STAGE 2 verify:")
    verify.verify_candidates(all_cands, cache_path=CACHE)   # mutates candidate dicts in place
    orcids = add_registry_links(per_paper, all_cands, paper_doi, paper_meta, papers)
    fc = fields.FieldCache(os.path.join(HERE, ".field_cache.json"))
    if use_fields:
        add_fields(per_paper, paper_meta, fc)
    else:
        print("STAGE 2d field: skipped (DV_FIELDS=off)")
    print_statement_counts(per_paper, paper_meta)
    print("STAGE classify:")
    n = label_datasets(per_paper, papers, orcids)
    counts = tidy_statuses(per_paper)
    print_label_counts(n, counts)
    if use_fields:
        name_dataset_subjects(per_paper, fc)
    fc.save()
    write_results(per_paper, paper_meta, TEXT_DIR, DFP_CSV, OUT_DIR)


HERE = os.path.dirname(__file__)


# --------------------------------------------------------------------- step 1: the LLM's output
def read_llm_output(dfp_csv):
    """DFP's rows grouped by paper; the paper DOI DFP gave; and DFP's paper-level fields (incl. das_found)
    so merged_output.csv can have a placeholder row for every paper DFP saw, even one with nothing found."""
    dfp_by, paper_doi, paper_meta = {}, {}, {}
    # A wrong path used to give a normal-looking report with the whole LLM half missing.
    if not (dfp_csv and os.path.exists(dfp_csv)):
        sys.exit(f"LLM output not found: {dfp_csv!r}. Set DV_DFP_CSV to the LLM tool's CSV.")
    for r in csv.DictReader(open(dfp_csv, encoding="utf-8-sig", newline="")):
        # The new (LiteLLM) DFP renamed columns: pdf->file, ocr_pages->ocr_page_count, +vlm.
        # Normalise so BOTH the old and new DFP CSVs feed the rest of the pipeline unchanged.
        r.setdefault("file", r.get("pdf") or r.get("source_json") or "")
        r.setdefault("ocr_page_count", r.get("ocr_pages") or "")
        r.setdefault("vlm", "")
        p = stem(r.get("file") or r.get("pdf") or r.get("source_json"))
        dfp_by.setdefault(p, []).append(r)
        pd = (r.get("paper_doi") or "").strip()
        if pd and p not in paper_doi: paper_doi[p] = pd
        if p not in paper_meta:
            paper_meta[p] = {k: (r.get(k) or "") for k in
                             ("file", "paper_doi", "das_found", "ocr_page_count", "openalex_id")}
    return dfp_by, paper_doi, paper_meta


# --------------------------------------------------------------------- step 2: candidates in the text
def read_statements(text, dfp_rows, pmeta):
    """What the paper says about its data, by pattern search, next to the LLM's view of the same thing."""
    pmeta["no_data_signal"]    = statements.signal(statements.statement(text))    # "no new data were generated"
    pmeta["on_request_signal"] = statements.signal(statements.on_request(text))   # "available on request"
    pmeta["supplement_signal"] = statements.signal(statements.supplement(text))   # "data are in the supplement"
    # reuse of other people's data: pattern search, next to the LLM's own judgement (DFP rows it says
    # the authors did not create, software left out). A signal only -- the verdict counts verified reuse.
    pmeta["reuse_signal"] = statements.signal(statements.reuse(text))
    pmeta["reuse_llm"] = "; ".join(dict.fromkeys(
        (r.get("name") or r.get("identifier") or "").strip() for r in dfp_rows
        if detect_union._tri(r.get("created_by_authors")) is False
        and detect_union._tri(r.get("is_code")) is not True))
    # does the paper have a data-availability statement? pattern search (heading as written, or a
    # template sentence) next to the LLM's own das_found, compared like the dataset searches
    pmeta["das_pattern"] = statements.das_statement(text)
    # (older DFP versions write True/False, newer ones 1/0; _tri reads both)
    pmeta["das_llm"] = {True: "yes", False: "no"}.get(detect_union._tri(pmeta.get("das_found")), "")
    # the LLM's view of the same thing: DFP rows it marked as supplementary material
    pmeta["supplement_llm"] = "; ".join(dict.fromkeys(
        (r.get("name") or r.get("identifier") or "").strip() for r in dfp_rows
        if detect_union._tri(r.get("is_supplementary")) is True))


def find_candidates(text_dir, dfp_by, paper_meta):
    """Every dataset id the LLM or the pattern search finds in each paper, with where in the paper it sits
    (data availability statement / body / supplement / references). Returns the candidates per paper, all
    of them in one list, and per paper the text pieces later steps need (first page, flattened text)."""
    per_paper, all_cands, papers = {}, [], {}
    for txt in glob.glob(os.path.join(text_dir, "*.txt")):
        p = stem(txt)
        text = open(txt, encoding="utf-8", errors="ignore").read()
        # The LLM writes at least one row per paper it read. No row = it never read this paper (failed or
        # skipped), which is not the same as "found nothing": flagged per paper and in run_info.json.
        paper_meta.setdefault(p, {})["llm_ran"] = "yes" if p in dfp_by else "no"
        read_statements(text, dfp_by.get(p, []), paper_meta[p])
        cands = detect_union.union_detect(text=text, dfp_rows=dfp_by.get(p, []))
        # in-text provenance: locate each id against the DAS / reference / supplement landmarks.
        # DAS region is found by the heading locator; DFP's own source_section also counts.
        ntext = detect_union.normalize_text(text); ntext_lc = ntext.lower()
        bounds = sections.segment(ntext, with_das=True)
        papers[p] = {"header": text[:2500],                                 # first-page author block (own/reused)
                     "head": detect_union.normalize_text(text[:6000]),     # first page(s), for the paper-DOI check
                     "text_lc": ntext_lc, "bounds": bounds}                 # for landing-page matches
        for c in cands:
            pos = sections.find_positions(ntext_lc, c["identifier"], c.get("kind", ""))
            primary, alllab = sections.locate(pos, bounds, dfp_section=c.get("location", ""))
            c["found_in"] = primary
            c["found_in_all"] = ";".join(sorted(alllab, key=lambda x: sections.PRIORITY.get(x, 9)))
            # DAS membership: the heading locator OR DFP's own source_section, so a DAS-declared-
            # but-dead DOI is tiered 'likely-broken', not 'noise'.
            dfp_das = c.get("location", "") == "data_availability_statement"
            c["in_das"] = ("das" in alllab) or dfp_das
        per_paper[p] = cands; all_cands.extend(cands)
    n_das = sum(1 for c in all_cands if c.get("in_das"))
    loc = Counter(c.get("found_in", "") for c in all_cands)
    print(f"STAGE 1 detect-union: {len(per_paper)} papers, {len(all_cands)} candidates ({n_das} in DAS)")
    print(f"  in-text location: " + " | ".join(f"{k}:{v}" for k, v in loc.most_common()))
    return per_paper, all_cands, papers


# --------------------------------------------------------------------- step 3: registry links
def add_registry_links(per_paper, all_cands, paper_doi, paper_meta, papers):
    """Check each paper's DOI against its first page, read year / journal / publisher / author ORCIDs, and ask
    DataCite which datasets point at the paper: corroborates ids found in the text, repairs near-miss ids,
    and adds datasets not in the text. Returns the paper authors' ORCIDs per paper."""
    print("STAGE 2c registry links (DataCite, reverse lookup):")
    reg = registry_lookup.RegistryCache(os.path.join(HERE, ".registry_cache.json"))
    doi_stat, reg_stat, orcids = Counter(), Counter(), {}
    pdfs = selfcheck.pdf_index(os.environ.get("DV_PDF_DIR"))   # optional: only to explain broken ids
    # No DOI in the LLM output but an OpenAlex work id: ask OpenAlex for the DOI (exact, by id). It is a
    # hint only -- like any DOI it must match the paper's first page (check_paper_doi).
    no_doi = [p for p in per_paper if not paper_doi.get(p) and paper_meta.get(p, {}).get("openalex_id")]
    hints = dict(zip(no_doi, net.pmap(lambda p: reg.openalex_doi(paper_meta[p]["openalex_id"]), no_doi,
                                      label="OpenAlex DOI", checkpoint=reg.save)))
    if no_doi:
        print(f"  no DOI in the LLM output: {len(no_doi)} papers, OpenAlex has one for "
              f"{sum(1 for h in hints.values() if h)}")
    # Crossref ORCIDs 50 papers per request; the rest of each paper's lookups run a few papers at a time
    reg.prefetch_orcids([paper_doi.get(p) or hints.get(p, "") for p in per_paper])
    reg.save()

    def lookup(p):
        """Everything this step asks the registries about one paper (no changes to the paper's data)."""
        doi, st = registry_lookup.check_paper_doi(paper_doi.get(p, ""), papers.get(p, {}).get("head", ""),
                                                  reg, hint=hints.get(p, ""))
        if st == "unconfirmed" or not doi:
            return doi, st, None
        return doi, st, {"year": reg.year(doi),            # publication year (trends over time)
                         "journal": reg.journal(doi),      # journal name
                         "publisher": reg.publisher(doi),  # publisher (policies and DAS templates are per publisher)
                         "orcids": reg.paper_orcids(doi),  # paper authors' ORCIDs (own/reused, step 1a)
                         "links": registry_lookup.reverse_links(doi, reg)}
    found = dict(zip(per_paper, net.pmap(lookup, list(per_paper), label="papers", checkpoint=reg.save)))

    for p, cands in per_paper.items():
        pm = paper_meta.setdefault(p, {})
        pp = papers.get(p, {})
        doi, st, got = found[p]
        pm["dv_paper_doi"], pm["doi_status"] = doi, st
        doi_stat[st] += 1
        if got is None:
            continue
        pm["year"], pm["journal"], pm["publisher"] = got["year"], got["journal"], got["publisher"]
        orcids[p] = got["orcids"]
        ntext_lc, bounds = pp.get("text_lc", ""), pp.get("bounds", {})
        added = registry_lookup.attach(cands, got["links"], text_lc=ntext_lc)
        for c in added:                                # landing-page citations: locate them like any id
            if c.get("_probe"):
                primary, alllab = sections.locate(sections.find_positions(ntext_lc, c["_probe"]), bounds)
                c["found_in"] = primary
                c["found_in_all"] = ";".join(sorted(alllab, key=lambda x: sections.PRIORITY.get(x, 9)))
                c["in_das"] = "das" in alllab
        all_cands.extend(added)
        for c in cands:
            r = c.get("registry", "")
            if r: reg_stat[r.split(" (+")[0].split(" (text had")[0]] += 1
            if r.startswith("repaired"):              # why was it broken? look in the PDF itself
                written = r[len("repaired (text had "):-1]
                c["id_cause"] = selfcheck.id_cause(pdfs.get(p), written, c["identifier"])
    reg.save()
    print(f"  paper DOI: " + " | ".join(f"{k}:{v}" for k, v in doi_stat.most_common()))
    print(f"  DataCite links: " + " | ".join(f"{k}:{v}" for k, v in reg_stat.most_common()))
    return orcids


# --------------------------------------------------------------------- step 4: research field (optional)
def add_fields(per_paper, paper_meta, fc):
    """Field per paper: Swepub SSIF, else Swepub's automatic SSIF classifier on the abstract, else OpenAlex
    -- from the checked paper DOI only. Skipped with DV_FIELDS=off (field and work_type stay empty)."""
    print("STAGE 2d field (Swepub SSIF, else automatic SSIF, else OpenAlex):")
    fstat = Counter()
    def lookup(p):
        pm = paper_meta.get(p, {})
        ok = pm.get("doi_status") in ("confirmed", "corrected", "found")
        doi = pm.get("dv_paper_doi") if ok else ""
        return fields.paper_field(doi, fc), (fc.work_type(doi) if ok else "")   # OpenAlex: article, review ...
    got = dict(zip(per_paper, net.pmap(lookup, list(per_paper), label="fields", checkpoint=fc.save)))
    for p in per_paper:
        pm = paper_meta.setdefault(p, {})
        pm.update(got[p][0])
        fstat[pm.get("field_source") or "none"] += 1
        pm["work_type"] = got[p][1]
    print("  " + " | ".join(f"{k}:{v}" for k, v in fstat.most_common()))


def print_statement_counts(per_paper, paper_meta):
    n_nd = sum(1 for p in per_paper if paper_meta.get(p, {}).get("no_data_signal"))
    n_or = sum(1 for p in per_paper if paper_meta.get(p, {}).get("on_request_signal"))
    n_su = sum(1 for p in per_paper if paper_meta.get(p, {}).get("supplement_signal"))
    print(f"  data statements: {n_nd} say no data were generated, {n_or} say data are available on request, "
          f"{n_su} say data are in the article / supplement")


# --------------------------------------------------------------------- step 5: own / reused, open / restricted
def label_datasets(per_paper, papers, orcids):
    """For each verified dataset: status, own or reused, open or restricted, repository, licence, from its
    registry record. Also Zenodo communities, and a sequencing run's own/reused from its study.
    Returns (datasets labelled, runs given their study's own/reused)."""
    meta = classify.MetaCache(os.path.join(HERE, ".meta_cache.json"))
    n = 0
    for p, cands in per_paper.items():
        hdr = papers.get(p, {}).get("header", "")
        for c in cands:
            c["status"] = classify.status(c)
            if c["status"] == "confirmed" or c["status"].startswith("likely"):
                rec = meta.record(c["identifier"]) if c["kind"] == "doi" else {}
                c["provenance"], c["openness"] = classify.classify(
                    c, rec.get("creators", []), hdr, found_in=c.get("found_in", ""),
                    dataset_orcids=rec.get("orcids", []), paper_orcids=orcids.get(p, []),
                    access=rec.get("access", ""))
                c["subjects"]   = rec.get("subjects", [])
                # repository = the DataCite client that registered the DOI (SND, DORIS, SciLifeLab, Zenodo..);
                # publisher = the responsible institution. Fallbacks: publisher, then DFP's guess.
                c["repository"] = rec.get("repository") or rec.get("publisher") or c.get("repo_hint", "")
                c["publisher"]  = rec.get("publisher", "")
                c["landing"]    = rec.get("url", "")
                c["license"]    = rec.get("license") or c.get("license_hint", "")
                # Code is not data: a DOI the registry types as Software (e.g. a Zenodo "Source code
                # for: ...") is kept in per_dataset.csv as status `software`, but not counted, not in the
                # summary and not on the dashboard (user, 2026-11-10: the line is fluid, keep them apart).
                # The line IS fluid: GitHub releases on Zenodo are always typed Software, also when they
                # hold the data ("All code and associated data files are available from Zenodo"). So a
                # Software record still counts as data when the paper's own words about it mention data.
                if (c["status"] == "confirmed" and rec.get("type") == "Software"
                        and not SAYS_DATA.search(c.get("evidence") or "")):
                    c["status"] = "software"
                n += 1
                if n % 200 == 0: meta.save()          # keep what was looked up if the run stops
    # Zenodo: which community holds each own dataset ("slug: title"). "Ours" is decided in the report by
    # the organisation's name (DV_ORG_NAME) in the community title -- no list of communities to keep.
    for cands in per_paper.values():
        for c in cands:
            if c.get("status") == "confirmed" and c.get("kind") == "doi" and "zenodo" in c["identifier"].lower():
                c["zenodo_community"] = "; ".join(f"{s}: {t}" for s, t in meta.zenodo_communities(c["identifier"]))
    # A sequencing run with no provenance signal of its own (ERR1995253) belongs to a study; when the paper
    # also cites that study (ERP022986) and we know whose it is, the run is the same: ENA says which study.
    n_run = 0
    for cands in per_paper.values():
        known = {c["identifier"].upper(): c for c in cands
                 if c.get("kind") == "accession" and c.get("provenance") in ("own", "reused")}
        for c in cands:
            if (c.get("kind") == "accession" and c.get("status") == "confirmed" and c.get("provenance") == "unknown"
                    and re.match(r"^[EDS]R[RXS]\d", c["identifier"], re.I) and known):
                hit = next((known[s] for s in meta.run_study(c["identifier"]) if s.upper() in known), None)
                if hit:
                    c["provenance"], c["provenance_by"] = hit["provenance"], f"study ({hit['identifier']})"
                    n_run += 1
    meta.save()
    return n, n_run


# --------------------------------------------------------------------- step 6: tidy statuses
def tidy_statuses(per_paper):
    """Rows that are not a separate dataset of the paper get their own status, so they are not counted:
    DataCite-only links, the same dataset written twice, code links, repository front pages.
    Returns how many of each."""
    # Datasets DataCite ties to the paper that the paper itself doesn't cite are reported, but NOT
    # counted as the paper sharing data: sharing = the paper tells the reader where its data is.
    n_reg = 0
    for cands in per_paper.values():
        for c in cands:
            if c.get("registry", "").startswith("not in text") and c.get("status") == "confirmed":
                c["status"] = "datacite-only"; n_reg += 1
    # A web link that points to a dataset already confirmed by its DOI in the same paper is the same
    # dataset written twice, not a second unverifiable one (e.g. zenodo.org/records/N next to 10.5281/zenodo.N).
    n_dup = 0
    for cands in per_paper.values():
        conf = [c for c in cands if c.get("status") == "confirmed" and c.get("kind") == "doi"]
        for c in cands:
            if c.get("kind") == "url" and c.get("status", "").startswith("likely"):
                hit = next((d for d in conf if registry_lookup.same_record(c["identifier"], d["identifier"],
                                                                           d.get("landing", ""))), None)
                if hit:
                    c["status"] = "duplicate"; c["verdict"] = f"same record as {hit['identifier']}"; n_dup += 1
    # The same dataset cited twice in one paper, once with a version suffix ("…9n29p7rmn5" and
    # "…9n29p7rmn5.2", Mendeley; ".v1", figshare): one dataset, so the versioned form is a duplicate.
    def _vbase(x):
        b = re.sub(r"\.v?\d{1,2}$", "", x.lower())
        return b if len(b.rsplit("/", 1)[-1]) >= 6 else x.lower()
    for cands in per_paper.values():
        conf = [c for c in cands if c.get("status") == "confirmed" and c.get("kind") == "doi"]
        base = {}
        for c in sorted(conf, key=lambda c: len(c["identifier"])):          # the shorter (base) form wins
            b = _vbase(c["identifier"])
            if b in base and base[b] is not c:
                c["status"] = "duplicate"; c["verdict"] = f"same dataset as {base[b]['identifier']}"; n_dup += 1
            else:
                base.setdefault(b, c)
    # A declared link to a code host (GitHub / GitLab / Bitbucket: the GH_RX pattern detection already
    # uses) is code, like a Software record: status `software`, not "declared, unverifiable" data --
    # unless the paper's words about it, or the link itself (".../tree/main/data"), say data.
    n_code = 0
    for cands in per_paper.values():
        for c in cands:
            if (c.get("status", "").startswith("likely") and GH_RX.search(c["identifier"])
                    and not SAYS_DATA.search((c.get("evidence") or "") + " " + c["identifier"].split("/", 3)[-1])):
                c["status"] = "software"; n_code += 1
    # A link to a repository's front page ("snd.gu.se/en", "ebi.ac.uk/pride/") is not a record. When the
    # paper also gives a confirmed record of its OWN data, the link is almost always that repository named
    # next to its record -- not a second dataset -- so it is marked `homepage` instead of "declared,
    # unverifiable". Only with a confirmed own record, so it can never change the paper's verdict; the
    # row stays on the Tool check page under a milder label (a second repository named only by its front
    # page would still be visible there).
    n_home = 0
    for cands in per_paper.values():
        if not any(c.get("status") == "confirmed" and c.get("provenance") == "own" for c in cands):
            continue
        for c in cands:
            if c.get("kind") == "url" and c.get("status", "").startswith("likely") and _homepage(c["identifier"]):
                c["status"] = "homepage"; n_home += 1
    return {"reg": n_reg, "dup": n_dup, "code": n_code, "home": n_home}


def print_label_counts(labelled, counts):
    n, n_run = labelled
    print(f"  labelled {n} datasets (confirmed + likely), {counts['reg']} of them DataCite-only (not counted)"
          + (f", {counts['dup']} link(s) merged into a confirmed DOI" if counts["dup"] else "")
          + (f", {counts['home']} repository front-page link(s) next to an own record" if counts["home"] else "")
          + (f", {counts['code']} code link(s) (GitHub etc.) not counted as data" if counts["code"] else "")
          + (f", {n_run} run(s) given their study's own/reused" if n_run else ""))


def name_dataset_subjects(per_paper, fc):
    """Each dataset's own subjects, with SSIF code names from Swepub -- a cross-check, never the anchor."""
    for cands in per_paper.values():
        for c in cands:
            if c.get("subjects"): c["subject"] = fields.format_subjects(c["subjects"], fc)


# --------------------------------------------------------------------- step 7: write results
def write_results(per_paper, paper_meta, text_dir, dfp_csv, out_dir):
    """Per-paper verdicts and the output files (summary.csv, per_dataset.csv, merged_output.csv,
    selfcheck.csv, run_info.json), then a short summary on screen."""
    summary_rows, paper_rows, dataset_rows, merged_rows = fuse.fuse(per_paper, paper_meta=paper_meta)
    fuse.write_outputs(summary_rows, dataset_rows, merged_rows, out_dir)
    # What this run could not see, said out loud (screen, run_info.json -> report) rather than counted as
    # "nothing found": papers the LLM never read, and registry lookups that got no answer.
    import net
    no_llm = sorted((paper_meta.get(p, {}).get("file") or p) for p in per_paper
                    if paper_meta.get(p, {}).get("llm_ran") == "no")
    _write_run_info(out_dir, text_dir, dfp_csv, len(per_paper),
                    {"papers_without_llm": no_llm, "lookups_failed": len(net.FAILED)})
    if no_llm:
        print(f"\nWARNING: {len(no_llm)} paper(s) have no rows in the LLM output (pattern search only): "
              + ", ".join(no_llm))
    if net.FAILED:
        print(f"\nWARNING: {len(net.FAILED)} registry lookup(s) got no answer (rate limit / server error / "
              f"network). Not cached; results for those are incomplete -- run again. First ones:")
        for f in net.FAILED[:5]: print("   ", f)

    own_open_papers = [r for r in paper_rows if r["has_own_open"]]
    print(f"\nRESULT ({len(per_paper)} papers):")
    print(f"  papers with OWN OPEN data : {len(own_open_papers)}")
    print(f"  datasets -> own-open: {sum(r['own_open'] for r in paper_rows)}"
          f" | own-restricted: {sum(r['own_restricted'] for r in paper_rows)}"
          f" | reused: {sum(r['reused'] for r in paper_rows)}"
          f" | own-unknown: {sum(r['own_unknown'] for r in paper_rows)}")
    print(f"  likely-but-unconfirmed (declared in DAS, no verifiable id): "
          f"{sum(r['likely_unconfirmed'] for r in paper_rows)}")
    print(f"  DataCite-only (linked to the paper, not cited in it; not counted): "
          f"{sum(r['datacite_only'] for r in paper_rows)} datasets in "
          f"{sum(1 for r in paper_rows if r['datacite_only'])} papers")
    print()
    for line in selfcheck.run(per_paper, paper_meta, out_dir): print(line)
    print()
    n_disagree = sum(1 for r in merged_rows if r["dv_disagreement"])
    print(f"  merged_output.csv: {len(merged_rows)} rows (DFP cols + dv_), "
          f"{n_disagree} with a tool disagreement")
    print(f"  wrote {out_dir}\\summary.csv (headline), per_dataset.csv, merged_output.csv")


if __name__ == "__main__":
    main()
