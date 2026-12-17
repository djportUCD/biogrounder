# Sources, citations and data licences

This project stands on the work below. If you use BioGrounder in published
work, **please cite the sources you relied on** as well as this repository. Licences and terms are
summarised here; the source's own page is authoritative.

## Ontologies (searched live through OLS)

| Ontology | Used for | Cite | Licence |
|---|---|---|---|
| **MONDO** (Mondo Disease Ontology) | diseases; source of the disease medical-code cross-references | Vasilevsky NA et al. (2026) *Genetics* 232(4):iyaf215. [doi:10.1093/genetics/iyaf215](https://doi.org/10.1093/genetics/iyaf215) | CC BY 4.0 |
| **DO** (Human Disease Ontology) | diseases, MONDO ⇄ DOID | Baron JA et al. (2026) *Nucleic Acids Res* 54(D1):D1425–D1436. [doi:10.1093/nar/gkaf1213](https://doi.org/10.1093/nar/gkaf1213) | CC0 1.0 |
| **GO** (Gene Ontology) | functions, processes, cell locations | Ashburner M et al. (2000) *Nat Genet* 25(1):25–29. [doi:10.1038/75556](https://doi.org/10.1038/75556); The Gene Ontology Consortium (2026) *Nucleic Acids Res* 54(D1):D1779–D1792. [doi:10.1093/nar/gkaf1292](https://doi.org/10.1093/nar/gkaf1292) (correction [doi:10.1093/nar/gkag678](https://doi.org/10.1093/nar/gkag678)) | CC BY 4.0; please report the GO release used |
| **HPO** (Human Phenotype Ontology) | human phenotypes | Gargano MA et al. (2024) *Nucleic Acids Res* 52(D1):D1333–D1346. [doi:10.1093/nar/gkad1005](https://doi.org/10.1093/nar/gkad1005) | HPO licence: free to use with attribution and the version shown; do not modify the ontology |
| **MP** (Mammalian Phenotype Ontology) | mouse and other mammalian phenotypes | Bello SM et al. (2025) *Dis Model Mech* 18(10):dmm052385. [doi:10.1242/dmm.052385](https://doi.org/10.1242/dmm.052385); Smith CL, Eppig JT (2012) *Mamm Genome* 23(9–10):653–668. [doi:10.1007/s00335-012-9421-3](https://doi.org/10.1007/s00335-012-9421-3) | CC BY 4.0 |
| **Uberon** | tissues and anatomy | Mungall CJ et al. (2012) *Genome Biol* 13(1):R5. [doi:10.1186/gb-2012-13-1-r5](https://doi.org/10.1186/gb-2012-13-1-r5); Haendel MA et al. (2014) *J Biomed Semantics* 5:21. [doi:10.1186/2041-1480-5-21](https://doi.org/10.1186/2041-1480-5-21) | CC BY 3.0 |
| **CL** (Cell Ontology) | cell types | Tan SZK et al. (2026) *Sci Data* 13(1):946. [doi:10.1038/s41597-026-07173-8](https://doi.org/10.1038/s41597-026-07173-8); Diehl AD et al. (2016) *J Biomed Semantics* 7(1):44. [doi:10.1186/s13326-016-0088-7](https://doi.org/10.1186/s13326-016-0088-7) | CC BY 4.0 |
| **CLO** (Cell Line Ontology) | named cell lines | Sarntivijai S et al. (2014) *J Biomed Semantics* 5(1):37. [doi:10.1186/2041-1480-5-37](https://doi.org/10.1186/2041-1480-5-37) | CC BY 4.0 |
| **ChEBI** | chemicals | Malik A et al. (2026) *Nucleic Acids Res* 54(D1):D1768–D1778. [doi:10.1093/nar/gkaf1271](https://doi.org/10.1093/nar/gkaf1271) | CC BY 4.0 |
| **NCBI Taxonomy** | organisms | Schoch CL et al. (2020) *Database* baaa062. [doi:10.1093/database/baaa062](https://doi.org/10.1093/database/baaa062) | Public domain (US government work) |
| **BAO** (BioAssay Ontology) | assays and test methods | Glenny-Pescov J et al. (2026) *J Biomed Semantics* 17(1):6. [doi:10.1186/s13326-025-00342-5](https://doi.org/10.1186/s13326-025-00342-5); Abeyruwan S et al. (2014) *J Biomed Semantics* 5(Suppl 1):S5. [doi:10.1186/2041-1480-5-S1-S5](https://doi.org/10.1186/2041-1480-5-S1-S5) | CC BY 4.0 |
| **OBI** (Ontology for Biomedical Investigations) | assays, methods, instruments | Bandrowski A et al. (2016) *PLoS One* 11(4):e0154556. [doi:10.1371/journal.pone.0154556](https://doi.org/10.1371/journal.pone.0154556) | CC BY 4.0 |
| **MAxO** (Medical Action Ontology) | treatments, procedures, diagnostic actions | Carmody LC et al. (2023) *Med* 4(12):913–927.e3. [doi:10.1016/j.medj.2023.10.003](https://doi.org/10.1016/j.medj.2023.10.003) | CC BY 4.0 |
| **GENO** (Genotype Ontology) | zygosity, genotypes, allele types | [github.com/monarch-initiative/GENO-ontology](https://github.com/monarch-initiative/GENO-ontology) (Monarch Initiative) | See the repository |
| **CHR** (chromosome and band ontology) | chromosome regions such as 22q11.2 | [OLS: chr](https://www.ebi.ac.uk/ols4/ontologies/chr) (Monarch Initiative) | See the OLS page |

Any other ontology you add in `config.yaml` keeps its own citation and licence.

## Services and databases queried

| Service | Used for | Cite | Terms |
|---|---|---|---|
| **EMBL-EBI Ontology Lookup Service (OLS4)** | ontology search, term details, cross-references | McLaughlin J et al. (2025) *Bioinformatics* 41(5):btaf279. [doi:10.1093/bioinformatics/btaf279](https://doi.org/10.1093/bioinformatics/btaf279) | Software Apache-2.0; [EMBL-EBI terms of use](https://www.ebi.ac.uk/about/terms-of-use) |
| **BioThings APIs**: MyGene.info, MyDisease.info, MyChem.info, MyVariant.info | genes, diseases and reverse code lookups, chemicals and CAS numbers, variants | Xin J et al. (2016) *Genome Biol* 17(1):91. [doi:10.1186/s13059-016-0953-9](https://doi.org/10.1186/s13059-016-0953-9); Lelong S et al. (2022) *Bioinformatics* 38(7):2077–2079. [doi:10.1093/bioinformatics/btac017](https://doi.org/10.1093/bioinformatics/btac017); Wu C et al. (2013) *Nucleic Acids Res* 41(D1):D561–D565. [doi:10.1093/nar/gks1114](https://doi.org/10.1093/nar/gks1114) | Scripps Research terms of use (no open licence); aggregated data keep each source's licence |
| **NCBI Gene** (via MyGene.info) | gene IDs | Brown GR et al. (2015) *Nucleic Acids Res* 43(D1):D36–D42. [doi:10.1093/nar/gku1055](https://doi.org/10.1093/nar/gku1055) | Public domain |
| **dbSNP** (via MyVariant.info) | rsIDs | Sherry ST et al. (2001) *Nucleic Acids Res* 29(1):308–311. [doi:10.1093/nar/29.1.308](https://doi.org/10.1093/nar/29.1.308) | Public domain |
| **ClinVar** (via MyVariant.info) | variant–condition links | Landrum MJ et al. (2018) *Nucleic Acids Res* 46(D1):D1062–D1067. [doi:10.1093/nar/gkx1153](https://doi.org/10.1093/nar/gkx1153) | Public domain |
| **Monarch Initiative** | diseases and phenotypes (second opinion); extra disease and gene codes; gene–disease causal links; curated phenotype profiles of diseases and genes | Putman TE et al. (2024) *Nucleic Acids Res* 52(D1):D938–D949. [doi:10.1093/nar/gkad1082](https://doi.org/10.1093/nar/gkad1082) | Software BSD-3-Clause; data under each source's licence |
| **Monarch semantic similarity** (semsimian over PHENIO, served by the Monarch API) | near misses across species; phenotypes vs a disease's or gene's curated profile | [semsimian](https://github.com/monarch-initiative/semsimian), [PHENIO](https://github.com/monarch-initiative/phenio); with Putman TE et al. (2024) above | Software BSD-3-Clause; data under each source's licence |
| **QuickGO** (GO annotations) | is this gene annotated to this function, including curators' "NOT" | Binns D et al. (2009) *Bioinformatics* 25(22):3045–3046. [doi:10.1093/bioinformatics/btp536](https://doi.org/10.1093/bioinformatics/btp536); GO citations above | Annotations CC BY 4.0; [EMBL-EBI terms of use](https://www.ebi.ac.uk/about/terms-of-use) |
| **maxo-annotations** | curated treatments of a disease's phenotypes, with PMIDs | [github.com/monarch-initiative/maxo-annotations](https://github.com/monarch-initiative/maxo-annotations); Carmody LC et al. (2023) above | CC BY 4.0 |
| **DisMech** | links from a disease to its mechanism page and cited papers | [dismech.monarchinitiative.org](https://dismech.monarchinitiative.org), [github.com/monarch-initiative/dismech](https://github.com/monarch-initiative/dismech). Entries are drafted by AI agents and reviewed by people; not medical advice | Repository BSD-3-Clause; parts contain LOINC content under LOINC's terms. Only links, summaries and PMIDs are shown |
| **genesets** (Monarch Initiative; a copy of part of it comes with BioGrounder) | the GO processes and cell parts judged core to the gene sets of a disease, cell type, phenotype or chemical, with the gene sets and PMIDs | genesets-rs contributors, [github.com/monarch-initiative/genesets](https://github.com/monarch-initiative/genesets) (the commit copied is named in the first line of `src/biogrounder/data/genesets.tsv`). Most gene sets are named and defined by MSigDB: Liberzon A et al. (2015) *Cell Syst* 1(6):417–425. [doi:10.1016/j.cels.2015.12.004](https://doi.org/10.1016/j.cels.2015.12.004). Interpretations are drafted with AI and curated; background, not evidence about your text | MIT, as its schema and packages declare (notice in `src/biogrounder/data/genesets.LICENSE`). Changed: only core terms kept; descriptions, notes and quoted sentences left out. GO terms CC BY 4.0 |
| **Cellosaurus** (SIB) | named cell lines and their origin | Bairoch A (2018) *J Biomol Tech* 29(2):25–38. [doi:10.7171/jbt.18-2902-002](https://doi.org/10.7171/jbt.18-2902-002) | CC BY 4.0 |
| **Reactome** | pathways | Ragueneau E et al. (2026) *Nucleic Acids Res* 54(D1):D673–D681. [doi:10.1093/nar/gkaf1223](https://doi.org/10.1093/nar/gkaf1223) | CC0 |
| **NCBI E-utilities** | NCBI Taxonomy queries | Entrez Programming Utilities Help, NCBI, [ncbi.nlm.nih.gov/books/NBK25497](https://www.ncbi.nlm.nih.gov/books/NBK25497/); Sayers EW et al. (2026) Database resources of the NCBI, *Nucleic Acids Res* 54(D1):D20–D27. [doi:10.1093/nar/gkaf1060](https://doi.org/10.1093/nar/gkaf1060) | Public domain; [NCBI usage policies](https://www.ncbi.nlm.nih.gov/home/about/policies/) |
| **NCBI Datasets** (ortholog data) | which gene is the counterpart of another species' gene | O'Leary NA et al. (2024) *Sci Data* 11:732. [doi:10.1038/s41597-024-03571-y](https://doi.org/10.1038/s41597-024-03571-y) | Public domain; NCBI usage policies |
| **PubTator3** | entity names, literature relations, example papers, text annotation | Wei CH et al. (2024) *Nucleic Acids Res* 52(W1):W540–W546. [doi:10.1093/nar/gkae235](https://doi.org/10.1093/nar/gkae235) | Public domain; at most 3 requests/second |
| **PubMed** | the papers PubTator3 links to (PMIDs) | National Library of Medicine, [pubmed.ncbi.nlm.nih.gov](https://pubmed.ncbi.nlm.nih.gov/) | Citations are public; article text keeps its publisher's copyright |
| **NCBO BioPortal** and its Annotator (optional, needs a key) | 1,000+ ontologies, text annotation | Vendetti J et al. (2025) *Nucleic Acids Res* 53(W1):W84–W94. [doi:10.1093/nar/gkaf402](https://doi.org/10.1093/nar/gkaf402); Whetzel PL et al. (2011) *Nucleic Acids Res* 39:W541–W545. [doi:10.1093/nar/gkr469](https://doi.org/10.1093/nar/gkr469); Jonquet C, Shah NH, Musen MA (2009) *Summit Transl Bioinform* 2009:56–60 ([PMID 21347171](https://pubmed.ncbi.nlm.nih.gov/21347171/)) | [BioPortal terms](https://bioportal.bioontology.org/); each ontology keeps its own licence |
| **UniProt** | protein names, to find the gene that makes a protein; the proteins themselves (optional, off by default) | The UniProt Consortium (2025) *Nucleic Acids Res* 53(D1):D609–D617. [doi:10.1093/nar/gkae1010](https://doi.org/10.1093/nar/gkae1010) | CC BY 4.0 |
| **NAMO** (Monarch New Approach Methodology Ontology and Schema) | model systems that replace animal testing (`namo:` IDs) | [github.com/monarch-initiative/namo](https://github.com/monarch-initiative/namo) | BSD-3-Clause |
| **BC5CDR** (BioCreative V CDR corpus; benchmark only, downloaded on request) | expert-annotated chemicals and diseases in 1,500 PubMed abstracts | Li J et al. (2016) *Database* 2016:baw068. [doi:10.1093/database/baw068](https://doi.org/10.1093/database/baw068); Wei CH et al. (2016) *Database* 2016:baw032. [doi:10.1093/database/baw032](https://doi.org/10.1093/database/baw032) | Public domain (NCBI); abstracts keep their publishers' copyright |
| **CRAFT** (Colorado Richly Annotated Full-Text corpus v5.2.0; benchmark only, downloaded on request) | expert concept annotations in 97 full-text articles | Bada M et al. (2012) *BMC Bioinformatics* 13:161. [doi:10.1186/1471-2105-13-161](https://doi.org/10.1186/1471-2105-13-161); [github.com/lhunter-lab/CRAFT](https://github.com/lhunter-lab/CRAFT) | Annotations CC BY 3.0; articles under their own open-access licences |
| **Anthropic Claude** (optional server-side brain) | reading the text and choosing among candidates | [Anthropic API](https://platform.claude.com/docs/en/home) | [Anthropic terms](https://www.anthropic.com/legal) |
| **Other model providers** (optional server-side brain): OpenAI, Google Gemini, Mistral AI, Groq, DeepSeek, xAI, OpenRouter, Together AI, or a local server (Ollama, LM Studio, llama.cpp, vLLM) | the same two steps, through the [OpenAI-compatible chat API](https://developers.openai.com/api/reference/resources/chat) | Each provider's own API documentation | Each provider's own terms; a local model keeps its own model licence |

## Code systems passed through as cross-references

These identifiers are **not looked up from the code systems themselves**. They are copied from the
cross-references that MONDO, the Monarch Initiative, MyGene.info and MyChem.info publish, and named by `code_systems` in
`config.yaml`. They belong to their owners, and some need a licence for some uses:
[OMIM](https://www.omim.org/) (Johns Hopkins University) ·
[Orphanet](https://www.orpha.net/) (INSERM) ·
[ICD-10 / ICD-11](https://icd.who.int/) (WHO) and [ICD-10-CM / ICD-9-CM](https://www.cdc.gov/nchs/icd/) (CDC/NCHS) ·
[MeSH](https://www.nlm.nih.gov/mesh/) (NLM) ·
[UMLS](https://www.nlm.nih.gov/research/umls/) (NLM; UMLS licence) ·
[SNOMED CT](https://www.snomed.org/) (SNOMED International; affiliate licence) ·
[NCI Thesaurus](https://evsexplore.semantics.cancer.gov/evsexplore/welcome) (NCI) ·
[MedDRA](https://www.meddra.org/) (ICH; subscription) ·
[MedGen](https://www.ncbi.nlm.nih.gov/medgen/) (NCBI) ·
[GARD](https://rarediseases.info.nih.gov/) (NIH NCATS) ·
[NANDO](https://nanbyodata.jp/ontology/nando) (Nanbyo Disease Ontology, Japanese intractable diseases; DBCLS) ·
[NCBI Gene](https://www.ncbi.nlm.nih.gov/gene/) (NCBI) ·
[HGNC](https://www.genenames.org/) ·
[MGI](https://www.informatics.jax.org/) ·
[Ensembl](https://www.ensembl.org/) ·
[CAS Registry](https://www.cas.org/) (American Chemical Society) ·
[DrugBank](https://go.drugbank.com/) (restricted licence) ·
[PubChem](https://pubchem.ncbi.nlm.nih.gov/) ·
[KEGG](https://www.kegg.jp/) (licence for some uses) ·
[HMDB](https://hmdb.ca/) ·
[FMA](http://si.washington.edu/projects/fma).

## Standards and inspiration

- **Model Context Protocol** specification, [modelcontextprotocol.io/specification/2026-07-28](https://modelcontextprotocol.io/specification/2026-07-28).
- **RE-Place** ([re-place.be](https://www.re-place.be)), the Belgian platform for New Approach
  Methodologies coordinated by Sciensano and the Vrije Universiteit Brussel. Its way of describing
  test methods (in vitro, ex vivo, in chemico, in silico, lower-organism in vivo) inspired the
  `test-methods` guideline and the `assay` concept kind. No RE-Place content is copied or scraped.
- [OntoGPT / SPIRES](https://github.com/monarch-initiative/ontogpt) and
  [CurateGPT](https://github.com/monarch-initiative/curategpt) (Monarch Initiative), as prior work on
  LLM-assisted, ontology-grounded curation. The ID statuses and the check that each term is
  supported by the text follow OntoGPT's approach.
- How a gene is matched by its name was worked out after reading how others do it. The code is our own; none of theirs
  was copied. [Gilda](https://github.com/gyorilab/gilda) (BSD-2-Clause; Gyori BM et al. (2022) *Bioinform Adv*
  2(1):vbac034. [doi:10.1093/bioadv/vbac034](https://doi.org/10.1093/bioadv/vbac034)): protein names filed under the
  gene, spelling variants, the kind of name matched. The NCATS Translator's
  [Babel](https://github.com/NCATSTranslator/Babel) and
  [Name Resolver](https://github.com/NCATSTranslator/NameResolution) (MIT): one entry for a gene and its protein, and
  whole names far above partial ones. [GNorm2](https://github.com/ncbi/GNorm2) (NCBI; Wei CH et al. (2023)
  *Bioinformatics* 39(10):btad599. [doi:10.1093/bioinformatics/btad599](https://doi.org/10.1093/bioinformatics/btad599)):
  the species in the text decides whose gene it is, and antibodies do not count.
- Finding what a text says an abbreviation stands for follows the idea of Schwartz AS, Hearst MA (2003) *Pac Symp
  Biocomput* 2003:451–462 ([PMID 12603049](https://pubmed.ncbi.nlm.nih.gov/12603049/)): match the letters of the
  short form to the words beside the bracket. The rules and code are our own.
- [Atomic Curator](https://github.com/monarch-initiative/atomic-curator) (Monarch Initiative, BSD-3-Clause) publishes
  where its own curation goes wrong. Two of its findings, that short abbreviations are often pointed at the wrong
  disease and that a model chooses better from an offered list than from memory, shaped the long-form search and
  the offering of a gene's diseases. No code or data of it is used.
- **Biolink Model**, the schema of the KGX export: Unni DR et al. (2022) *Clin Transl Sci*
  15(8):1848–1855. [doi:10.1111/cts.13302](https://doi.org/10.1111/cts.13302). **KGX**
  ([github.com/biolink/kgx](https://github.com/biolink/kgx)), the exchange format; the Monarch
  Initiative's practice of flagging model-inferred edges as `ai_generated`.
- **GA4GH Phenopacket schema v2**, the Phenopacket export: Jacobsen JOB et al. (2022) *Nat Biotechnol*
  40(6):817–820. [doi:10.1038/s41587-022-01357-4](https://doi.org/10.1038/s41587-022-01357-4). Its evidence
  codes come from **ECO**, the Evidence and Conclusion Ontology: Nadendla S et al. (2022) *Nucleic Acids Res*
  50(D1):D1515–D1521. [doi:10.1093/nar/gkab1025](https://doi.org/10.1093/nar/gkab1025) (CC0 1.0).
- **OMOP Common Data Model** and the OHDSI standardized vocabularies, the OMOP export: Hripcsak G et al.
  (2015) *Stud Health Technol Inform* 216:574–578 ([PMID 26262116](https://pubmed.ncbi.nlm.nih.gov/26262116/));
  [ohdsi.github.io/CommonDataModel](https://ohdsi.github.io/CommonDataModel/). The vocabularies are not
  included: each user downloads their own from [Athena](https://athena.ohdsi.org) under its licences.
  [mondo2omop](https://github.com/monarch-initiative/mondo2omop) (Monarch Initiative, MIT) showed the route
  from cross-references to OMOP concepts through "Maps to".

## Software

Built with [Python](https://www.python.org/), the [MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk) (MIT),
the [Anthropic Python SDK](https://github.com/anthropics/anthropic-sdk-python) (MIT),
[FastAPI](https://fastapi.tiangolo.com/) (MIT), [Uvicorn](https://uvicorn.dev/) (BSD-3-Clause),
[HTTPX](https://www.python-httpx.org/) (BSD-3-Clause), [Pydantic](https://pydantic.dev/docs/) (MIT),
[PyYAML](https://pyyaml.org/) (MIT) and [keyring](https://github.com/jaraco/keyring) (MIT); tested with
[pytest](https://pytest.org/) (MIT) and [RESPX](https://lundberg.github.io/respx/) (BSD-3-Clause); linted and
formatted with [Ruff](https://docs.astral.sh/ruff/) (MIT) and locked with [uv](https://docs.astral.sh/uv/) (MIT / Apache-2.0).

## Data licences

This project's licence covers its own code and knowledge files only. **Everything it fetches stays
under its source's licence and terms**, as summarised above. One file in the package is someone else's data:
`src/biogrounder/data/genesets.tsv`, from the Monarch Initiative's genesets, is under the MIT licence printed
beside it in `genesets.LICENSE`, not under this project's licence. In particular: BioThings APIs are
provided under Scripps Research's terms of use; HPO must not be modified and its version should be
shown; DrugBank, SNOMED CT, UMLS, MedDRA, KEGG and some ICD uses need their own licences. Check
these before you redistribute results.
