# Security policy

## Reporting a vulnerability

Please report security problems **privately** by email to **bsphinney@ucdavis.edu**.
Do **not** open a public GitHub issue, pull request or discussion for a security problem.

Include what you found, how to reproduce it, and which URL or file is affected. You will get a reply
as soon as the maintainer can manage; please allow reasonable time to fix the problem before
disclosing it publicly.

## Scope

In scope:

- the public site, https://fran.stan-proteomics.org;
- the code in this repository (the FastAPI app, the ingest scripts and the generated schema).

Of particular interest: any way to read the confidential layer (customer or PI names, file paths,
submission provenance) without authorisation, to write to the database, or to run arbitrary SQL.

Out of scope: denial-of-service testing against the public site, and third-party services FRAN
depends on (PG Farm, Azure, Koina).
