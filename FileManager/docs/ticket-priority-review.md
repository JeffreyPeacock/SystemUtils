# File Manager — Ticket Priority Review

The SystemUtils project board (#14) on GitHub holds the authoritative detail; this doc is the
at-a-glance ordering view the board doesn't give cleanly.

**Snapshot:** 2026-12-02 20:44 MST · 6 open · all in Backlog

|  Pri   |  #  |  Status |    Area   | Title | Note |
|:------:|:---:|:-------:|:---------:|-------|------|
| **p1** | 100 | Backlog | Reporting | Removal script deletes a copy that changed after<br>the scan: only the kept file is tested | The script tests only the kept file, so a copy<br>edited, appended to or replaced after the scan is<br>deleted with its new data. Test each copy for its<br>recorded size and mtime. Skip a changed one and<br>exit 3. |
| **p2** |  96 | Backlog |  Database | --prefix matches with SQL LIKE: _ and % are<br>wildcards, and case is ignored | Every `--prefix` query uses `LIKE`, so `_` and `%`<br>are wildcards and ASCII case is ignored. Since #94<br>the removal script of `report-duplicates --prefix`<br>can then hold `rm` lines outside the named tree. |
| **p3** |  83 | Backlog |  Database | A file whose name is not valid UTF-8 cannot be<br>recorded: sqlite3 rejects the path | sqlite3 encodes a bound `str` as strict UTF-8, so<br>the path is counted as failed and never indexed. It<br>is reported, not silent, and exits 3. Needs an<br>owner decision on the storage form (BLOB, an<br>escaped text form, or refuse and rename) before any<br>code. Renaming the file with #82's output is the<br>workaround. |
| **p3** |  98 | Backlog |  Database | scan: one writer thread with batched commits, not<br>two connections per file | Two connections per file cost 9.22 ms (measured);<br>batched commits cost 0.012 ms. About 41 hours on<br>`/home2`, small for video. Depends on #97;<br>revertable on its own. |
| **p3** |  99 | Backlog |  Scanning | Measure scan throughput by --threads on a spinning<br>disk (sdd) | Eight readers on one spinning disk can lower<br>throughput. Desktop-Ops is measuring 8 and 4<br>threads and adds its findings here. |
| **p4** |  53 | Backlog |    GUI    | New utility: a GUI duplicate browser and editor,<br>separate from the CLI scanner | Carries the decision from #11 — the requirements<br>gap was resolved by making the GUI its own<br>application rather than revising the requirement.<br>Carries the defect from #3 as well: the old GUI<br>wrote `PY_VAR3`, the checkbox object, not a path,<br>so its `rm_commands.txt` was never runnable. Build<br>the path logic outside the widget tree this time.<br>Still needs a name and its own `component:` label. |

## Tally

| Priority | p1 | p2 | p3 | p4 | p5 | — | Total |
|----------|---:|---:|---:|---:|---:|--:|------:|
| Open | 1 | 1 | 3 | 1 | 0 | 0 | 6 |

&nbsp;

**Legend** — what each priority means:

| Pri | Meaning |  | Pri | Meaning |
|-----|---------|---|-----|---------|
| **p1** | Critical — data loss or a feature completely broken; fix now |  | **p4** | Low — minor / cosmetic / rarely hit; batch when convenient |
| **p2** | High — major impairment, no acceptable workaround |  | **p5** | Trivial — enhancement / deferred / no current impact |
| **p3** | Medium — impaired but a workaround exists; schedule soon |  |  |  |

## Refresh

```bash
LABEL="component:file-manager"
gh api graphql -f query='
query($num:Int!) { user(login:"JeffreyPeacock") { projectV2(number:$num) {
  items(first:100) { nodes {
    content { __typename
      ... on Issue { number title state labels(first:20){nodes{name}} } }
    fieldValues(first:20) { nodes {
      ... on ProjectV2ItemFieldSingleSelectValue {
        name field { ... on ProjectV2SingleSelectField { name } } } } }
} } } } }' -F num=14 --jq '
.data.user.projectV2.items.nodes[]
| select(.content.__typename=="Issue" and .content.state=="OPEN")
| select([.content.labels.nodes[].name] | index("'"$LABEL"'"))
| (.fieldValues.nodes) as $fv
| ( [ $fv[] | select(.field.name=="Priority") | .name ][0] // "p9" ) as $pri
| ( [ $fv[] | select(.field.name=="Status")   | .name ][0] // "--" ) as $st
| ( [ $fv[] | select(.field.name=="Area")     | .name ][0] // "--" ) as $area
| select($st != "Completed")
| [$pri, (.content.number|tostring), $st, $area, .content.title] | @tsv' \
| LC_ALL=C sort -t$'\t' -k1,1 -k2,2n
```

Or run `/priority-review file-manager`, which regenerates this file and preserves
every Note.
