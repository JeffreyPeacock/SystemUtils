# File Manager — Ticket Priority Review

The SystemUtils project board (#14) on GitHub holds the authoritative detail; this doc is the
at-a-glance ordering view the board doesn't give cleanly.

**Snapshot:** 2026-12-01 21:23 MST · 9 open · 7 Ready, 2 Backlog

|  Pri   | #  |  Status |    Area   | Title | Note |
|:------:|:--:|:-------:|:---------:|-------|------|
| **p1** | 85 |  Ready  | Reporting | Epic: report-duplicates writes a removal script<br>that keeps one file per group | Tracking issue: work the children, nothing to build<br>here. Owner, 2026-12-01: Ready at p1 as urgent. The<br>report stays a report and becomes a removal script<br>of `/usr/bin/rm -fv` lines, and its `removed`<br>output feeds audit-db (#91). Children #86-#91. |
| **p1** | 86 |  Ready  |  Database | Sort the paths in a duplicate group by byte order | Foundation for #87-#89. The query sorts by `md5sum`<br>only, so "the first file in the group" is whatever<br>order SQLite returns, and the file kept can change<br>between runs. |
| **p1** | 87 |  Ready  | Reporting | Choose the file to keep without a prefix: the<br>original name before a (N) copy, then the first<br>path | The no-prefix rule: keep `<name>.<suffix>` over<br>`<name> (N).<suffix>`, else the first path. Six<br>open points (digits, space, directory, case): the<br>fixer applies the proposals unless the owner<br>changes them. |
| **p1** | 88 |  Ready  | Reporting | report-duplicates --keep-path-prefix chooses the<br>file to keep | Both primary use cases. Open point, proposal<br>applies: match whole path components, because a<br>plain `startswith` makes `/mnt/a/01` match<br>`/mnt/a/010`. |
| **p1** | 89 |  Ready  | Reporting | report-duplicates writes a removal script in place<br>of the listing | Changes the output format, so every test of the old<br>listing changes. The whole of stdout must run under<br>bash. Each remove is `/usr/bin/rm -fv`, and its<br>stdout must hold only `removed` lines for #91. |
| **p1** | 90 |  Ready  | Reporting | Removal script removes nothing in a group whose<br>kept file is missing or changed | Not in the owner's request: a proposal, moved to<br>Ready with the epic. Without it, a kept file<br>deleted after the last scan means the script<br>removes every copy. The size guard applies unless<br>the owner changes it. |
| **p1** | 91 |  Ready  |  Database | audit-db reads the rm -v log from a removal script<br>and removes the rows of the files it removed | Closes the loop: audit-db reads the `removed` lines<br>and drops those rows. `rm -v` quotes a name with<br>`'` as `"..."` and a newline as `$'...'`, so<br>`shlex` is not enough. An unparsed line exits 3. |
| **p3** | 83 | Backlog |  Database | A file whose name is not valid UTF-8 cannot be<br>recorded: sqlite3 rejects the path | sqlite3 encodes a bound `str` as strict UTF-8, so<br>the path is counted as failed and never indexed. It<br>is reported, not silent, and exits 3. Needs an<br>owner decision on the storage form (BLOB, an<br>escaped text form, or refuse and rename) before any<br>code. Renaming the file with #82's output is the<br>workaround. |
| **p4** | 53 | Backlog |    GUI    | New utility: a GUI duplicate browser and editor,<br>separate from the CLI scanner | Carries the decision from #11 — the requirements<br>gap was resolved by making the GUI its own<br>application rather than revising the requirement.<br>Carries the defect from #3 as well: the old GUI<br>wrote `PY_VAR3`, the checkbox object, not a path,<br>so its `rm_commands.txt` was never runnable. Build<br>the path logic outside the widget tree this time.<br>Still needs a name and its own `component:` label. |

## Tally

| Priority | p1 | p2 | p3 | p4 | p5 | — | Total |
|----------|---:|---:|---:|---:|---:|--:|------:|
| Open | 7 | 0 | 1 | 1 | 0 | 0 | 9 |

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
