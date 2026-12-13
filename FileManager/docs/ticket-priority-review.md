# File Manager — Ticket Priority Review

The SystemUtils project board (#14) on GitHub holds the authoritative detail; this doc is the
at-a-glance ordering view the board doesn't give cleanly.

**Snapshot:** 2026-12-11 22:54 MST · 14 open · 12 Backlog, 2 In Progress

|  Pri   |  #  |    Status   |    Area   | Title | Note |
|:------:|:---:|:-----------:|:---------:|-------|------|
| **p2** |  96 |   Backlog   |  Database | --prefix matches with SQL LIKE: _ and % are<br>wildcards, and case is ignored | Every `--prefix` query uses `LIKE` , so `_` and `%`<br>are wildcards and ASCII case is ignored. Since #94<br>the removal script of `report-duplicates --prefix`<br>can then hold `rm` lines outside the named tree. |
| **p3** |  83 |   Backlog   |  Database | A file whose name is not valid UTF-8 cannot be<br>recorded: sqlite3 rejects the path | sqlite3 encodes a bound `str` as strict UTF-8, so<br>the path is counted as failed and never indexed. It<br>is reported, not silent, and exits 3. Needs an<br>owner decision on the storage form (BLOB, an<br>escaped text form, or refuse and rename) before any<br>code. Renaming the file with #82's output is the<br>workaround. |
| **p3** |  98 | In Progress |  Database | scan: one writer thread with batched commits, not<br>two connections per file | Two connections per file cost 9.22 ms (measured);<br>batched commits cost 0.012 ms. About 41 hours on<br>`/<mount-point>` , small for video. Depends on #97;<br>revertable on its own. |
| **p3** |  99 |   Backlog   |  Scanning | Measure scan throughput by --threads on a spinning<br>disk (sdd) | Eight readers on one spinning disk can lower<br>throughput. Production data (comment 7432527664): 4<br>threads read within 5% of 8, with 40% less wait per<br>read. Recommends 4; the controlled test is still<br>needed for a firm number. |
| **p3** | 112 |   Backlog   | Reporting | report-duplicates: as the last keep rule, keep the<br>file with the longest name | Replaces byte order as the last keep rule. The<br>copy-name rule must apply to every candidate first,<br>or `name (1).mp4` wins over `name.mp4` by length. |
| **p3** | 113 |   Backlog   | Reporting | Copy-name rule: &lt;stem&gt;-(N).&lt;suffix&gt; is<br>a copy of &lt;stem&gt;.&lt;suffix&gt; | Needed before #112: without it the longest-name<br>rule keeps `x-(0001).wmv` over `x.wmv` . 6 groups<br>in one real database. |
| **p3** | 114 |   Backlog   | Reporting | Copy-name rule: a year in parentheses is not a copy<br>number | `<stem> (2012).mp4` is treated as a copy of<br>`&lt;stem&gt;.mp4` today and removed, although it<br>has more information. 582 such names in one real<br>database. |
| **p3** | 119 |   Backlog   |     —     | Epic: verify-db and scan in time-boxed runs that<br>track their own progress | |
| **p3** | 120 |   Backlog   |  Database | verify-db: take several prefixes in one run, from<br>the command line or a file | |
| **p3** | 133 | In Progress |  Scanning | Walks cross mount points: stay on the filesystem of<br>each given path by default | `os.walk` does not stop at a mount point, so a scan<br>of one path can walk every filesystem mounted below<br>it. Default to one filesystem. Decide first how to<br>detect a mount: `st_dev` also stops at each btrfs<br>subvolume. |
| **p3** | 139 |   Backlog   | Reporting | verify-db: show progress on the terminal | A verify of a large database runs more than a day<br>with no sign of progress. One status line on a<br>terminal, with `\r` and erase-line only; nothing<br>when stderr is not a terminal. |
| **p4** |  53 |   Backlog   |    GUI    | New utility: a GUI duplicate browser and editor,<br>separate from the CLI scanner | Carries the decision from #11 — the requirements<br>gap was resolved by making the GUI its own<br>application rather than revising the requirement.<br>Carries the defect from #3 as well: the old GUI<br>wrote `PY_VAR3` , the checkbox object, not a path,<br>so its `rm_commands.txt` was never runnable. Build<br>the path logic outside the widget tree this time.<br>Still needs a name and its own `component:` label. |
| **p4** | 136 |   Backlog   |  Tooling  | Docs: the mypy opt-out modules have four errors<br>each, not one | The docs say each mypy opt-out module needs one<br>annotation; each needs four. Fix the docs, or add<br>the eight annotations and drop both stanzas. |
| **p4** | 140 |   Backlog   | Reporting | Rename report-duplicates: its output is a removal<br>script, not a report | Its output is a bash removal script, not a report.<br>Choose the name (owner proposed<br>`rm-duplicates-script`) and whether the old name is<br>refused or kept as an alias. |

## Tally

| Priority | p1 | p2 | p3 | p4 | p5 | — | Total |
|----------|---:|---:|---:|---:|---:|--:|------:|
| Open | 0 | 1 | 10 | 3 | 0 | 0 | 14 |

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
