"""POP corpus sync: find the documents added to the WorkDrive corpus since the
September 2026 load, and how each compares with what POP-Management holds.

    python -m dashboard.corpus_sync <command> ...

    crawl    list the corpus folders and files from WorkDrive            crawl.py
    fetch    download a crawl's PDFs, sha256 them and check they open    fetch.py
    report   crawl and download reports: coverage, dates, duplicates     report.py
    map      Stage 3: map each folder onto a POP state and crop or       mapping.py
             organisation; unmapped and ambiguous folders reported
    compare  Stages 3 and 4: the mapping, then every crawled file        compare.py
             classified against the POP catalogue (A-F)

The catalogue for map and compare is read by catalogue.py, from a local export
or from staging through a read-only login.

Each stage reads the previous stage's files under fix/out/corpus_sync/; crawl
and fetch can be interrupted and resumed. All five commands only READ: nothing
here writes to a database or to WorkDrive. Adding what a reviewed comparison
says is missing is a later stage and is not implemented.

This replaces scripts/crawl_zoho_root.py, which did the September crawl and was
never committed (scripts/ is gitignored) -- which is why this lives under
dashboard/ instead.
"""
