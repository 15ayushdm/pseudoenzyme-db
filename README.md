# Human PseudoenzymeDB Explorer

A self-contained, interactive explorer for **catalytically dead pseudoenzymes that retain a small-molecule pocket** — the IRBIT / AHCYL1 "metabolite-sensor" pattern (a dead enzyme that still binds its cofactor).

**Live tool:** https://15ayushdm.github.io/pseudoenzyme-db/

The explorer scores **2,670 human proteins across 919 catalytic families** and ranks candidates by whether they have (a) lost catalysis and (b) kept a pocket that could still sense a metabolite, cofactor, or metal.

## What's in this repo

| File | Description |
|------|-------------|
| `index.html` | The explorer — a single self-contained HTML file (all data embedded; no server needed). This is what the live Pages site serves. Open it locally or use the link above. |
| `explorer_features.py` | Re-appliable feature layers for `index.html` (see below). |
| `EXPLORER_V2_CHANGELOG.md` | Full build log and rationale for every analytical step and revision. |
| `data/metabolite_relevance.csv` | Per-protein metabolite-relevance scores and bins. |
| `data/motif_calls.csv` | Family-specific death-motif calls (VAIK/HRD/DFG, CX5R, GHKL). |
| `data/benchmark_by_class_v2.csv` | Recall/specificity benchmark on 43 gold-standard pseudoenzymes. |
| `data/cofactor_channel.csv` | Experimental cofactor channel (PISA/PELSA) and concordance tiers. |
| `build_disease_layer.py` | Builds the human-disease layer from UniProt, ClinVar and Open Targets. |
| `data/pseudoenzyme_disease_layer.csv` | Gene-level disease evidence for all 2,670 scored proteins. |
| `data/disease_variants.csv` | 10,249 curated disease-causing variants with position, domain call and site overlap. |
| `data/clinvar_gene_layer.csv` | Per-gene ClinVar pathogenic / likely-pathogenic counts. |
| `data/disease_payload.json` | Compact disease payload embedded into `index.html` by LAYER 3. |

## How the pipeline works (summary)

1. **Catalytic-residue detection** — per-family M-CSA catalytic/substrate/cofactor residues tested for intactness against every matching human protein.
2. **Family-specific death motifs** — explicit kinase/phosphatase/GHKL signatures override the generic call (recall 0.67 → 0.86 on gold-standard pseudoenzymes).
3. **Structural confirmation** — AlphaFold active-site geometry + pLDDT.
4. **Domain architecture** (Pfam/InterPro) — only whole-protein pseudoenzymes are called.
5. **Extended catalytic templates** from UniProt active-site annotations.
6. **Metabolite-relevance** = pocket-retention × structural confidence — compound-agnostic (a metal or nucleotide sensor scores like an NAD sensor).
7. **Experimental cofactor binding** — PISA & PELSA proteome-wide screens; concordance with the predicted cofactor (this is how AHCYL1/NAD was confirmed).
8. **Population constraint** — gene-level gnomAD v4 (LOEUF, pLI, missense o/e) as context.
9. **Functional genomics** — DepMap co-essentiality.
10. **Literature validation** — PubMed + UniProt screen.
11. **Expression** — Human Protein Atlas tissue/cell-type context.
12. **Human disease** — UniProt/OMIM curated disease involvement and disease-causing point variants, ClinVar pathogenic/likely-pathogenic counts, Open Targets genetic association.

Full detail is in the tool's **About** panel and in `EXPLORER_V2_CHANGELOG.md`.

## Human disease layer

Does a degenerate catalytic site still matter to the organism? The disease layer
covers all 2,670 scored proteins — not only the 478 literature-reviewed ones — so
pseudoenzymes can be compared against active enzymes in the same families.

| Source | Contributes |
|---|---|
| UniProt `cc_disease` + `ft_variant` | Curated Mendelian disease involvement and disease-causing point variants, OMIM-linked. The causal layer. |
| ClinVar `vcf_GRCh38` | Pathogenic / likely-pathogenic counts by molecular consequence and review status. The breadth layer. |
| Open Targets GraphQL | Genetic association score and top associated disease. **Association, not causation** — kept in its own columns. |

ClinVar records whose `GENEINFO` names more than one gene are dropped. Large CNVs
are attributed to every gene they span, and without that filter RAB20 — which has
no single-gene pathogenic variant at all — reports 111 of them.

**What it shows.** 866 of 2,670 proteins carry mutations known to cause human
disease, 799 of them with curated Mendelian causal point variants. Within the
pseudoenzyme calls that is 99 of 376 strictly-called pseudoenzymes (142 of 528
including conserved-site and active+degenerate-domain proteins), against 34.2% for
active enzymes. **612 curated disease mutations fall inside a domain the pipeline
called degenerate**, across 79 proteins, and **43 proteins the literature review
called catalytically dead carry disease-causing mutations** — SLC3A1 leads with 37
cystinuria mutations in the dead glycosidase domain, then MKKS, RHOBTB2, TG, NLGN1,
EPB42, IDH3G; PCSK9, STRADA, SBF1/SBF2, PDHX and NDRG1 recover as expected. Read
the other way the join is an audit: 36 proteins the screen called pseudoenzymes but
the review called active also carry disease mutations (ARSB, BTD, CTSA, GUCY2D…) —
motif-gate false positives, now visible as such.

`disease_evidence_class` runs 1–6: curated causal point variants; disease gene
whose causal evidence is deletion/LoF rather than point mutations; ClinVar P/LP at
>=2-star review; ClinVar P/LP below 2-star; genetic association only; nothing
recorded. `has_disease_causing_mutation` is class 1, or ClinVar P/LP at >=2 stars.

**Caveats.** The degenerate-domain overlap is at *domain* resolution — the payload
carries domain boundaries, not per-residue catalytic positions — so residue-level
hits fall back on UniProt's own `ACT_SITE` / `BINDING` annotations (814 of 10,249
variants). A domain called degenerate *against a family profile* is not a dead
protein: DLD and PARK7 are in that set and are textbook active enzymes. 977
proteins have no disease record, which usually means nobody has looked rather than
that the gene is dispensable. Coverage: UniProt 2,670/2,670; ClinVar 2,453 genes
with any record; Open Targets 2,598 (56 proteins have no Ensembl gene ID).

## Exporting what you see

Every table has an **⤓ Export CSV** button next to the result count. The download reflects the view
you are currently looking at — search string, toggles, chips and sort order — and the filter is
recorded in the filename, e.g.
`pseudoenzymedb_candidates_search-nad_sensor-only_sort-metabolite-relevance-desc_2026-08-16.csv`.

The export contains the **full filtered set**, not just the 500 rows the page draws, and reads values
from the underlying data (full numeric precision, no markup). Secondary buttons widen the column set:
`all fields` on the candidate table (83 columns — motif gate, pocket retention, structural
confidence, experimental channel, DepMap breakdown), and `+ rationales & claims` on the literature
table (adds every PMID-backed claim and the reference list). Files are UTF-8 with a BOM so Excel
opens accented ligand names correctly.

## Rebuilding the explorer

`index.html` has no upstream generator — it is maintained by patching. All post-base features live in
`explorer_features.py` as numbered, marker-guarded layers:
Layer 1 is the CSV export, layer 2 the metabolic-coessentiality column, layer 3 the
human-disease column. Layer 3 reads its payload from `data/disease_payload.json`,
which `build_disease_layer.py` regenerates from UniProt, ClinVar and Open Targets.

```bash
python3 explorer_features.py --file index.html --check   # which layers are present
python3 explorer_features.py --file index.html           # apply any that are missing
```

Re-running is a no-op, and every edit asserts it matched exactly once, so a layer fails loudly rather
than mispatching if the base HTML changes shape. Run it after regenerating the base file.

## Note on file size

`index.html` is ~22 MB because the complete scored dataset — including the 478-protein literature
review with its claims and references — is embedded directly in the page. This is intentional, so the
tool runs entirely offline with no backend.
