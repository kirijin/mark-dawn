<!-- page 1 -->

Journal of Document Engineering

# Introduction

Document conversion pipelines lose structure at every stage, and the loss is rarely visible until retrieval quality drops. This chapter states the problem in terms a maintainer can test.

Vol. 12, No. 3

1

<!-- page 2 -->

Journal of Document Engineering

# Method

We normalise the document in six deterministic stages, each of which is independently testable and free of model inference. Page boundaries survive as HTML comments rather than headings, so the heading tree reflects the document's own ontology.

Vol. 12, No. 3

2

<!-- page 3 -->

Journal of Document Engineering

# Results

Running headers and footers are detected by repetition across pages, then removed before paragraph reconstruction runs. Hard-wrapped lines are joined into semantic paragraphs.

Vol. 12, No. 3

3

<!-- page 4 -->

Journal of Document Engineering

# Discussion

The gate reports findings as codes, not prose, so a CI job can fail on structure without failing on style. _Figure 1  Pipeline stages and their failure modes._

Vol. 12, No. 3

4
