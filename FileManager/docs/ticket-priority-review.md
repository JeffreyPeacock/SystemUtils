# File Manager — Ticket Priority Review

The SystemUtils project board (#14) on GitHub holds the authoritative detail; this doc is the
at-a-glance ordering view the board doesn't give cleanly.

**Snapshot:** 2026-12-01 21:13 MST · 8 open · all in Backlog

|  Pri   | #  |  Status |    Area   | Title | Note |
|:------:|:--:|:-------:|:---------:|-------|------|
| **p3** | 83 | Backlog |  Database | A file whose name is not valid UTF-8 cannot be<br>recorded: sqlite3 rejects the path | sqlite3 encodes a bound `str` as strict UTF-8, so<br>the path is counted as failed and never indexed. It<br>is reported, not silent, and exits 3. Needs an<br>owner decision on the storage form (BLOB, an<br>escaped text form, or refuse and rename) before any<br>code. Renaming the file with #82's output is the<br>workaround. |
| **p3** | 85 | Backlog | Reporting | Epic: report-duplicates writes a removal script<br>that keeps one file per group | Tracking issue, not for Ready. report-duplicates<br>becomes a removal script: one file kept per group,<br>`rm -f` for the others. Owner decided 2026-12-01:<br>the script replaces the listing, "first" means<br>sorted by path, and a group with no file under the<br>prefix uses the default rule. Children #86-#90. |
| **p3** | 86 | Backlog |  Database | Sort the paths in a duplicate group by byte order | Foundation for #87-#89. The query sorts by `md5sum`<br>only, so "the first file in the group" is whatever<br>order SQLite returns, and the file kept can change<br>between runs. |
| **p3** | 87 | Backlog | Reporting | Choose the file to keep without a prefix: the<br>original name before a (N) copy, then the first<br>path | The no-prefix rule: keep `<name>.<suffix>` over<br>`<name> (N).<suffix>`, else the first path. Six<br>points in the ticket (digits, space, directory,<br>case) need the owner before Ready. |
| **p3** | 88 | Backlog | Reporting | report-duplicates --keep-path-prefix chooses the<br>file to keep | Both primary use cases. Needs the owner on prefix<br>matching: a plain `startswith` makes `/mnt/a/01`<br>match `/mnt/a/010`. |
| **p3** | 89 | Backlog | Reporting | report-duplicates writes a removal script in place<br>of the listing | Changes the output format, so every test of the old<br>listing changes. The whole of stdout must run under<br>bash, including the header and a name with `'` or a<br>newline. |
| **p3** | 90 | Backlog | Reporting | Removal script removes nothing in a group whose<br>kept file is missing or changed | Not in the owner's request: a proposal. Without it,<br>a kept file deleted after the last scan means the<br>script removes every copy. Needs the owner's choice<br>of guard before Ready. |
| **p4** | 53 | Backlog |    GUI    | New utility: a GUI duplicate browser and editor,<br>separate from the CLI scanner | Carries the decision from #11 — the requirements<br>gap was resolved by making the GUI its own<br>application rather than revising the requirement.<br>Carries the defect from #3 as well: the old GUI<br>wrote `PY_VAR3`, the checkbox object, not a path,<br>so its `rm_commands.txt` was never runnable. Build<br>the path logic outside the widget tree this time.<br>Still needs a name and its own `component:` label. |

## Tally

| Priority | p1 | p2 | p3 | p4 | p5 | — | Total |
|----------|---:|---:|---:|---:|---:|--:|------:|
| Open | 0 | 0 | 7 | 1 | 0 | 0 | 8 |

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
