#!/usr/bin/env python3
"""
Build the human-disease layer for PseudoenzymeDB and splice it into the explorer.

Joins three sources on UniProt accession / HGNC symbol for every protein scored in
the database (n = 2670) and writes:

    data/pseudoenzyme_disease_layer.csv   gene-level disease evidence
    data/disease_variants.csv             curated disease-causing variants
    data/clinvar_gene_layer.csv           per-gene ClinVar counts
    data/disease_payload.json             compact payload for the explorer

The explorer itself is patched separately, by LAYER 3 of explorer_features.py,
which reads data/disease_payload.json.

Sources
-------
UniProt       cc_disease + ft_variant   curated Mendelian disease involvement and
                                        disease-causing point variants (OMIM-linked)
ClinVar       vcf_GRCh38/clinvar.vcf.gz pathogenic / likely-pathogenic counts
Open Targets  GraphQL v4                genetic association (association != causation)

ClinVar caveat: records whose GENEINFO names more than one gene are dropped. Large
CNVs are attributed to every gene they span and otherwise inflate the counts --
RAB20 goes from 0 to 111 "pathogenic" variants without this filter.

Usage
-----
    python3 build_disease_layer.py --explorer index.html
    python3 explorer_features.py --file index.html
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import csv
import gzip
import io
import json
import math
import os
import re
import time
from collections import Counter, defaultdict

import pandas as pd
import requests

UNIPROT = "https://rest.uniprot.org/uniprotkb/search"
UNIPROT_FIELDS = (
    "accession,id,protein_name,gene_primary,length,cc_disease,ft_variant,"
    "ft_act_site,ft_binding,ft_site,xref_mim,xref_ensembl"
)
CLINVAR_VCF = "https://ftp.ncbi.nlm.nih.gov/pub/clinvar/vcf_GRCh38/clinvar.vcf.gz"
OPENTARGETS = "https://api.platform.opentargets.org/api/v4/graphql"

OT_QUERY = """query T($id:String!){ target(ensemblId:$id){ approvedSymbol
  associatedDiseases(page:{index:0,size:5}, orderByScore:"genetic_association"){
    count rows{ score datatypeScores{id score} disease{ id name } } } } }"""

PLP_SIG = {
    "Pathogenic", "Likely_pathogenic", "Pathogenic/Likely_pathogenic",
    "Pathogenic|risk_factor", "Likely_pathogenic|risk_factor",
    "Pathogenic/Likely_pathogenic|risk_factor",
}
REVIEW_2STAR = {
    "criteria_provided,_multiple_submitters,_no_conflicts",
    "reviewed_by_expert_panel",
    "practice_guideline",
}
CLASS_CODE = {
    "1_mendelian_causal_variants": 1,
    "2_mendelian_gene_no_point_variants": 2,
    "3_clinvar_pathogenic_reviewed": 3,
    "4_clinvar_pathogenic_low_review": 4,
    "5_genetic_association_only": 5,
    "6_no_disease_link": 6,
}


# --------------------------------------------------------------------------- #
# explorer payload
# --------------------------------------------------------------------------- #
def read_explorer_rows(path: str) -> list[dict]:
    """Extract the main <script id="data"> JSON payload from the explorer."""
    html = open(path, encoding="utf-8").read()
    i = html.find('<script id="data" type="application/json">')
    b = html.index(">", i) + 1
    e = html.index("</script>", b)
    return json.loads(html[b:e])


# --------------------------------------------------------------------------- #
# UniProt
# --------------------------------------------------------------------------- #
def fetch_uniprot(accessions: list[str], batch: int = 50) -> dict[str, dict]:
    sess, out = requests.Session(), {}
    for i in range(0, len(accessions), batch):
        chunk = accessions[i:i + batch]
        query = " OR ".join(f"accession:{a}" for a in chunk)
        for attempt in range(4):
            try:
                r = sess.get(
                    UNIPROT,
                    params=dict(query=query, fields=UNIPROT_FIELDS, format="json", size=500),
                    timeout=180,
                )
                r.raise_for_status()
                for d in r.json()["results"]:
                    out[d["primaryAccession"]] = d
                break
            except Exception:
                time.sleep(3)
    return out


def _positions(feat: dict) -> list[int]:
    loc = feat["location"]
    s, e = loc["start"].get("value"), loc["end"].get("value")
    return [] if (s is None or e is None) else list(range(int(s), int(e) + 1))


def parse_uniprot(recs: dict[str, dict]) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Return (gene-level table, variant-level table).

    A natural variant counts as disease-causing only when its description opens
    with "in <ACRONYM>" and that acronym matches a DISEASE comment on the same
    entry. This is the UniProt convention and avoids sweeping in polymorphisms.
    """
    gene_rows, var_rows = [], []
    for acc, r in recs.items():
        gene = (r.get("genes") or [{}])[0].get("geneName", {}).get("value", "")

        diseases = []
        for c in r.get("comments", []):
            if c["commentType"] != "DISEASE":
                continue
            dz = c.get("disease")
            if dz:
                diseases.append(dict(
                    name=dz.get("diseaseId"),
                    acronym=dz.get("acronym"),
                    mim=(dz.get("diseaseCrossReference") or {}).get("id"),
                ))
            else:
                text = " ".join(t["value"] for t in (c.get("note", {}) or {}).get("texts", []))
                if text:
                    diseases.append(dict(name=None, acronym=None, mim=None, note=text))
        acronyms = {d["acronym"] for d in diseases if d.get("acronym")}

        sites = defaultdict(set)
        for f in r.get("features", []):
            if f["type"] in ("Active site", "Binding site", "Site"):
                sites[f["type"]].update(_positions(f))
        all_sites = set().union(*sites.values()) if sites else set()

        n_disease_var = n_at_site = 0
        for f in r.get("features", []):
            if f["type"] != "Natural variant":
                continue
            desc = f.get("description", "") or ""
            m = re.match(r"^in ([A-Z0-9]{2,12})(?:[;,]|$)", desc)
            if not (m and m.group(1) in acronyms):
                continue
            n_disease_var += 1
            pos = _positions(f)
            alt = f.get("alternativeSequence", {}) or {}
            at_site = bool(set(pos) & all_sites)
            n_at_site += int(at_site)
            var_rows.append(dict(
                acc=acc, gene=gene, variant_id=f.get("featureId"),
                pos_start=pos[0] if pos else None, pos_end=pos[-1] if pos else None,
                orig=alt.get("originalSequence"),
                alt=";".join(alt.get("alternativeSequences") or []),
                disease_acronym=m.group(1), description=desc,
                pmids=";".join(e["id"] for e in f.get("evidences", []) if e.get("source") == "PubMed"),
                hits_active_site=bool(set(pos) & sites.get("Active site", set())),
                hits_binding_site=bool(set(pos) & sites.get("Binding site", set())),
                hits_any_annot_site=at_site,
                min_dist_to_site=(min(abs(p - q) for p in pos for q in all_sites)
                                  if (pos and all_sites) else None),
            ))

        xrefs = r.get("uniProtKBCrossReferences", [])
        mims = [x["id"] for x in xrefs if x["database"] == "MIM" and any(
            p.get("key") == "Type" and p.get("value") == "phenotype" for p in x.get("properties", []))]
        ensg = sorted({p["value"].split(".")[0] for x in xrefs if x["database"] == "Ensembl"
                       for p in x.get("properties", [])
                       if p.get("key") == "GeneId" and p.get("value", "").startswith("ENSG")})

        gene_rows.append(dict(
            acc=acc, uniprot_gene=gene, length=r.get("sequence", {}).get("length"),
            ensg=ensg[0] if ensg else None,
            n_uniprot_diseases=len([d for d in diseases if d.get("name")]),
            uniprot_diseases="; ".join(
                f"{d['name']} ({d['acronym']}, MIM:{d['mim']})" for d in diseases if d.get("name")),
            uniprot_disease_note="; ".join(d.get("note", "") for d in diseases if d.get("note")),
            omim_phenotype_mims=";".join(mims),
            n_uniprot_disease_variants=n_disease_var,
            n_disease_variants_at_site=n_at_site,
            n_annot_active_site=len(sites.get("Active site", set())),
            n_annot_binding_site=len(sites.get("Binding site", set())),
        ))
    return pd.DataFrame(gene_rows), pd.DataFrame(var_rows)


# --------------------------------------------------------------------------- #
# ClinVar
# --------------------------------------------------------------------------- #
def download_clinvar(dst: str = "clinvar.vcf.gz") -> str:
    """Resumable ranged download; the plain stream drops on a 200 MB file."""
    total = int(requests.head(CLINVAR_VCF, timeout=60).headers["content-length"])
    for _ in range(60):
        have = os.path.getsize(dst) if os.path.exists(dst) else 0
        if have >= total:
            break
        try:
            with requests.get(CLINVAR_VCF, headers={"Range": f"bytes={have}-"},
                              stream=True, timeout=600) as r:
                if r.status_code not in (200, 206):
                    time.sleep(5)
                    continue
                mode = "ab" if (have and r.status_code == 206) else "wb"
                with open(dst, mode) as f:
                    for chunk in r.iter_content(1 << 20):
                        if chunk:
                            f.write(chunk)
        except Exception:
            time.sleep(3)
    if os.path.getsize(dst) != total:
        raise RuntimeError(f"incomplete download: {os.path.getsize(dst)} of {total} bytes")
    return dst


def parse_clinvar(vcf_path: str, genes: set[str]) -> pd.DataFrame:
    def info_dict(s: str) -> dict:
        d = {}
        for kv in s.split(";"):
            if "=" in kv:
                k, v = kv.split("=", 1)
                d[k] = v
        return d

    stats = defaultdict(lambda: dict(n_plp=0, n_plp_missense=0, n_plp_2star=0,
                                     n_plp_lof=0, n_vus=0, phen=Counter()))
    with gzip.open(vcf_path, "rt", encoding="utf-8", errors="replace") as f:
        for line in f:
            if line[0] == "#":
                continue
            parts = line.rstrip("\n").split("\t")
            if len(parts) < 8:
                continue
            info = info_dict(parts[7])
            gi = info.get("GENEINFO")
            if not gi:
                continue
            symbols = [g.split(":")[0] for g in gi.split("|")]
            if len(symbols) > 1:          # multi-gene (CNV-style) record
                continue
            gene = symbols[0]
            if gene not in genes:
                continue
            sig = info.get("CLNSIG", "")
            rev = info.get("CLNREVSTAT", "")
            mc = info.get("MC", "")
            s = stats[gene]
            if sig in PLP_SIG:
                s["n_plp"] += 1
                if "missense_variant" in mc:
                    s["n_plp_missense"] += 1
                if any(t in mc for t in ("nonsense", "frameshift_variant",
                                         "splice_donor_variant", "splice_acceptor_variant",
                                         "stop_gained")):
                    s["n_plp_lof"] += 1
                if rev in REVIEW_2STAR:
                    s["n_plp_2star"] += 1
                for d in (info.get("CLNDN", "") or "").split("|"):
                    d = d.replace("_", " ").strip()
                    if d and d.lower() not in ("not provided", "not specified"):
                        s["phen"][d] += 1
            elif sig.startswith("Uncertain"):
                s["n_vus"] += 1

    return pd.DataFrame([
        {"gene": g, **{k: v for k, v in s.items() if k != "phen"},
         "clinvar_top_phenotypes": "; ".join(f"{d} ({n})" for d, n in s["phen"].most_common(3))}
        for g, s in stats.items()
    ])


# --------------------------------------------------------------------------- #
# Open Targets
# --------------------------------------------------------------------------- #
def fetch_opentargets(pairs: list[tuple[str, str]], workers: int = 10) -> pd.DataFrame:
    sess = requests.Session()

    def one(pair):
        acc, ensg = pair
        for _ in range(4):
            try:
                j = sess.post(OPENTARGETS, json={"query": OT_QUERY, "variables": {"id": ensg}},
                              timeout=120).json()
                t = (j.get("data") or {}).get("target")
                if t is None:
                    return acc, None
                ad = t["associatedDiseases"]
                best, best_score, overall = None, -1, None
                for row in ad["rows"]:
                    g = next((d["score"] for d in row["datatypeScores"]
                              if d["id"] == "genetic_association"), 0)
                    if g > best_score:
                        best_score, best, overall = g, row["disease"]["name"], row["score"]
                return acc, dict(
                    ot_symbol=t["approvedSymbol"],
                    ot_n_assoc_diseases=ad["count"],
                    ot_top_genetic_disease=best,
                    ot_max_genetic_score=round(best_score, 4) if best_score >= 0 else None,
                    ot_top_overall_score=round(overall, 4) if overall is not None else None,
                )
            except Exception:
                time.sleep(2)
        return acc, None

    rows = []
    with cf.ThreadPoolExecutor(workers) as ex:
        for acc, out in ex.map(one, pairs):
            if out:
                rows.append({"acc": acc, **out})
    return pd.DataFrame(rows)


# --------------------------------------------------------------------------- #
# merge and classify
# --------------------------------------------------------------------------- #
def classify(r) -> str:
    if r.n_uniprot_disease_variants > 0:
        return "1_mendelian_causal_variants"
    note = r.uniprot_disease_note
    if r.n_uniprot_diseases > 0 or (isinstance(note, str) and note.strip()):
        return "2_mendelian_gene_no_point_variants"
    if r.n_plp_2star > 0:
        return "3_clinvar_pathogenic_reviewed"
    if r.n_plp > 0:
        return "4_clinvar_pathogenic_low_review"
    if (r.ot_max_genetic_score or 0) >= 0.5:
        return "5_genetic_association_only"
    return "6_no_disease_link"


def domain_call_for(domains: list[dict], start, end) -> tuple:
    """Which pipeline-called domain does a variant land in? Degenerate wins ties."""
    if start is None or (isinstance(start, float) and math.isnan(start)):
        return (None, None)
    best = None
    for d in domains:
        ds, de = d.get("s"), d.get("e")
        if ds is None or de is None:
            continue
        in_start = ds <= start <= de
        in_end = end is not None and not (isinstance(end, float) and math.isnan(end)) and ds <= end <= de
        if in_start or in_end:
            if best is None or d.get("call") == "degenerate":
                best = d
    return (best.get("call"), best.get("fam")) if best else (None, None)


def build_payload(layer: pd.DataFrame, variants: pd.DataFrame, max_variants: int = 12) -> str:
    def S(v):
        return None if (v is None or (isinstance(v, float) and math.isnan(v))) else str(v)

    def I(v):
        return 0 if (v is None or (isinstance(v, float) and math.isnan(v))) else int(v)

    def F(v):
        return None if (v is None or (isinstance(v, float) and math.isnan(v))) else round(float(v), 3)

    v = variants.copy()
    # degenerate-domain hits first, then annotated-site hits, then the rest
    v["_pri"] = (~(v.domain_call == "degenerate")).astype(int) * 2 \
              + (~v.hits_any_annot_site.astype(bool)).astype(int)
    vmap = {}
    for acc, grp in v.sort_values(["_pri", "pos_start"]).groupby("acc"):
        vmap[acc] = [dict(p=I(r.pos_start), o=S(r.orig), a=S(r.alt), ac=S(r.disease_acronym),
                          dg=bool(r.domain_call == "degenerate"),
                          st=bool(r.hits_any_annot_site),
                          r=";".join(str(r.pmids).split(";")[:2]) if S(r.pmids) else None)
                     for r in grp.head(max_variants).itertuples()]

    payload = {}
    for r in layer.itertuples():
        e = {"c": CLASS_CODE[r.disease_evidence_class], "dm": bool(r.has_disease_causing_mutation)}
        if S(r.uniprot_diseases):
            e["d"] = S(r.uniprot_diseases)
        if S(r.uniprot_disease_note):
            e["nt"] = S(r.uniprot_disease_note)[:600]
        for key, src in [("nv", r.n_uniprot_disease_variants),
                         ("ndeg", r.n_dz_var_in_degenerate_domain),
                         ("nst", r.n_dz_var_at_annot_site),
                         ("p", r.n_plp), ("p2", r.n_plp_2star),
                         ("pm", r.n_plp_missense), ("pl", r.n_plp_lof), ("vu", r.n_vus)]:
            if I(src):
                e[key] = I(src)
        if S(r.clinvar_top_phenotypes):
            e["ph"] = S(r.clinvar_top_phenotypes)
        if F(r.ot_max_genetic_score) is not None:
            e["og"] = F(r.ot_max_genetic_score)
        if S(r.ot_top_genetic_disease):
            e["od"] = S(r.ot_top_genetic_disease)
        if I(r.ot_n_assoc_diseases):
            e["on"] = I(r.ot_n_assoc_diseases)
        if S(r.omim_phenotype_mims):
            e["mim"] = S(r.omim_phenotype_mims)
        if r.acc in vmap:
            e["v"] = vmap[r.acc]
        payload[r.acc] = e
    return json.dumps(payload, separators=(",", ":"))


# --------------------------------------------------------------------------- #
def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--explorer", required=True, help="input explorer HTML (v3)")
    ap.add_argument("--data-dir", default="data")
    ap.add_argument("--clinvar", default="clinvar.vcf.gz",
                    help="ClinVar VCF; downloaded if absent")
    args = ap.parse_args()
    os.makedirs(args.data_dir, exist_ok=True)

    print("reading explorer payload ...")
    rows = read_explorer_rows(args.explorer)
    accessions = [r["target_acc"] for r in rows]
    genes = {str(r["gene"]).strip() for r in rows if r.get("gene")}
    print(f"  {len(accessions)} proteins, {len(genes)} gene symbols")

    print("fetching UniProt ...")
    recs = fetch_uniprot(accessions)
    up_gene, up_var = parse_uniprot(recs)
    print(f"  {len(up_gene)} entries, {len(up_var)} curated disease variants")

    print("mapping variants onto pipeline domain calls ...")
    domains = {r["target_acc"]: (r.get("domains") or []) for r in rows}
    calls = [domain_call_for(domains.get(r.acc, []), r.pos_start, r.pos_end)
             for r in up_var.itertuples()]
    up_var["domain_call"] = [c[0] for c in calls]
    up_var["domain_family"] = [c[1] for c in calls]
    up_var["base_status"] = up_var.acc.map(
        {r["target_acc"]: r.get("base_status") for r in rows})

    print("ClinVar ...")
    vcf = args.clinvar if os.path.exists(args.clinvar) else download_clinvar(args.clinvar)
    cv = parse_clinvar(vcf, genes)
    print(f"  {len(cv)} genes with ClinVar records")

    print("Open Targets ...")
    pairs = [(r.acc, r.ensg) for r in up_gene.itertuples() if isinstance(r.ensg, str)]
    ot = fetch_opentargets(pairs)
    print(f"  {len(ot)} of {len(pairs)} targets returned")

    print("merging ...")
    base = pd.DataFrame([{
        "acc": r["target_acc"], "gene": r.get("gene"), "base_status": r.get("base_status"),
        "integrated_tier": r.get("integrated_tier"), "home_family_name": r.get("home_family_name"),
        "catalytic_intact_fraction": r.get("catalytic_intact_fraction"),
        "n_degenerate": r.get("n_degenerate"), "sensor_priority": r.get("sensor_priority"),
    } for r in rows])

    m = base.merge(up_gene, on="acc", how="left").merge(ot, on="acc", how="left") \
            .merge(cv, on="gene", how="left")
    agg = (up_var.groupby("acc")
                 .agg(n_dz_var_in_degenerate_domain=("domain_call", lambda s: (s == "degenerate").sum()),
                      n_dz_var_at_annot_site=("hits_any_annot_site", "sum"))
                 .reset_index())
    m = m.merge(agg, on="acc", how="left")
    for c in ["n_plp", "n_plp_missense", "n_plp_2star", "n_plp_lof", "n_vus",
              "n_dz_var_in_degenerate_domain", "n_dz_var_at_annot_site",
              "n_uniprot_disease_variants", "n_uniprot_diseases"]:
        m[c] = m[c].fillna(0).astype(int)

    m["has_curated_disease_mutation"] = m.n_uniprot_disease_variants > 0
    m["has_clinvar_pathogenic_2star"] = m.n_plp_2star > 0
    m["has_disease_causing_mutation"] = m.has_curated_disease_mutation | m.has_clinvar_pathogenic_2star
    m["disease_evidence_class"] = m.apply(classify, axis=1)

    layer_path = os.path.join(args.data_dir, "pseudoenzyme_disease_layer.csv")
    m.sort_values(["base_status", "disease_evidence_class", "gene"]).to_csv(layer_path, index=False)
    up_var.to_csv(os.path.join(args.data_dir, "disease_variants.csv"), index=False)
    cv.to_csv(os.path.join(args.data_dir, "clinvar_gene_layer.csv"), index=False)
    print(f"  wrote {layer_path}")
    print(m.disease_evidence_class.value_counts().sort_index().to_string())

    payload_path = os.path.join(args.data_dir, "disease_payload.json")
    with open(payload_path, "w", encoding="utf-8") as fh:
        fh.write(build_payload(m, up_var))
    print(f"  wrote {payload_path}")
    print("\nNow fold it into the explorer:")
    print("    python3 explorer_features.py --file index.html")


if __name__ == "__main__":
    main()
