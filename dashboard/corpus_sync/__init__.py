"""POP corpus sync: discover every document in the WorkDrive corpus, compare
each with what POP holds, and -- after review -- add what is missing.

    python -m dashboard.corpus_sync <command> ...

    crawl    list every folder and file under the corpus root            crawl.py
    fetch    download a crawl's PDFs, sha256 them and check they open    fetch.py
    report   crawl and download reports: coverage, dates, duplicates     report.py
    map      Stage 3: map each folder onto a POP state and crop or       mapping.py
             organisation; unmapped and ambiguous folders reported
    compare  Stages 3 and 4: the mapping, then every crawled file        compare.py
             classified against the POP catalogue (A-F)
    plan     Stage 5: the changes a reviewed comparison allows           migrate.py
    apply    dry-run a plan (read-only), or --execute it                 migrate.py
    verify   check an applied run against a fresh read-only snapshot     migrate.py

The catalogue is read by catalogue.py: from a local export, from staging
through a read-only login, or -- only with --production-readonly -- from
production through a read-only login.

Each stage reads the previous stage's files under fix/out/corpus_sync/; crawl,
fetch and apply can be interrupted and resumed. Everything up to and including
a dry-run only READS. `apply --execute` is the one command that writes: new
documents and placements only, through its own write login, guarded against
any delete or overwrite, with production behind explicit confirmation. Nothing
ever writes to WorkDrive. See docs/corpus_sync_runbook.md.

This replaces scripts/crawl_zoho_root.py, which did the September crawl and was
never committed (scripts/ is gitignored) -- which is why this lives under
dashboard/ instead.
"""
