# Praxis Toolbox

A Tkinter desktop application for eight teaching workflows:

| Tab | Workflow |
|---|---|
| Quercus Upload | Preview and upload assignment grades and PDF feedback |
| Student List | Download the complete course roster to CSV |
| Copy & Rename | Copy one template file per student |
| Sort Files | Copy or move files into student/section folders |
| PDF → Excel | Extract fillable-PDF fields into a workbook |
| Excel → PDF | Fill rubric templates once per spreadsheet row |
| Team Builder | Form teams using OR-Tools CP-SAT constraints and objectives |
| Seating Planner | Assign teams to tables in MY 150 and export the seating list |

## Setup

Use **Python 3.13** with Tkinter available (included in standard Windows Python;
Linux distributions may require a Tk package). Local verification has been on
Windows; CI is configured for Windows, macOS, and Linux, with native keyrings
mocked in automated tests. Native credential-store access on macOS/Linux still
needs platform smoke testing.

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
python run.py
```

On macOS/Linux, activate the environment with `source .venv/bin/activate` instead.

Only one operation runs at a time. Progress and per-student upload results appear
in the log panel. Inputs are captured when you click Run; later edits affect only
the next operation. Wait for the operation to finish before closing the app.

## Safety and credentials

- Uploads read and validate the entire batch before displaying the course,
  assignment, student count, grade-change count, and attachment count for confirmation.
  Cancelling makes no remote changes.
- Every HTTP response is checked and requests have connection/read timeouts.
  **Writes are not automatically retried.** A timeout may happen after Quercus
  accepted a change: inspect the affected submission before retrying. Re-running
  an attachment upload can add duplicate comments.
- Upload results identify each student's grade status, confirmed attachment
  count, and any error. `unconfirmed` means a grade request failed and its remote
  outcome is unknown. An attachment failure may likewise have an unknown outcome.
- Output batches reject duplicate filenames, unsafe path components, ambiguous
  matches, and attempts to overwrite input files. Existing output files require
  explicit approval in the GUI. Library calls refuse overwrites by default;
  callers can pass `overwrite=True` or `confirm_overwrite=callback`.
- Outputs are written to temporary sibling files before replacement. This protects
  each file from incomplete writes; a multi-file batch is **not** transactional.
  A failure can leave some completed outputs. Keep backups before moving files.
- API key and course ID are shared between Quercus Upload and Student List.
  **Remember API key** is enabled by default on every platform. The key is saved when
  you run either Quercus workflow or close the app, then restored next session.
  Python `keyring` stores it in **Windows Credential Manager**, **macOS Keychain**,
  or a **Linux Secret Service/KWallet** store under `PraxisToolbox.Quercus`.
  The OS manages protection and unlocking; the application stores no master
  password or encryption key. The token is never written to JSON.
  This is not protection against software already running as your account.
  Uncheck Remember to immediately remove the saved key (the current session
  keeps working). Clearing the key field also removes its saved copy on Run/close.
- Course/assignment IDs and the Remember preference are saved separately in
  `%LOCALAPPDATA%/PraxisToolbox/settings.json` (or `~/.config/PraxisToolbox/`).
  Linux requires a running, unlocked Secret Service (e.g. GNOME Keyring) or
  KWallet and its backend dependencies. Minimal/headless installations may need
  additional setup; macOS may ask you to allow Keychain access. If the credential
  store is missing, locked, or denied, persistence fails visibly and the key can
  still be used for the current session. Null/plaintext fallback backends are
  rejected; no home-grown encryption with a bundled master key is used.
  Previous Windows `api_key.dpapi` files are automatically migrated to the keyring
  on the original Windows account and removed only after successful verification.
  A failed migration preserves the encrypted file. These files cannot be moved
  to another OS/account to transfer the key: enter it again on that machine.
  Older project-local JSON tokens are not restored and are removed when writable;
  if such a file is read-only, remove its plaintext token manually.
- Student workbooks, exported CSVs, and logs can contain personal information.
  Keep them in an appropriately protected location; do not commit credentials or
  real student data.

## Workflow details

### Quercus Upload

Provide an API token, numeric course/assignment IDs, and a CSV:

```csv
id,grade
student001,82.5
student002,91
```

For individual assignments, `id` is the student's **Canvas SIS user ID**, not the
numeric Canvas `id` column. Verify it against the downloaded roster. For group
assignments, `id` must exactly match the Quercus group name; the tool expands it to
members and updates each member's grade/comments individually.

- Grades must be finite, non-negative numbers. Extra-credit grades are allowed.
- **Files only** leaves grades unchanged; its CSV needs only `id`.
- Additional upload folders: one folder per line. Each folder must contain
  **exactly one PDF per requested student/group**, searched recursively.
- PDF filenames must start with the literal ID/group name, followed by the end of
  the stem or a non-alphanumeric delimiter: `student001.pdf`,
  `student001_rubric.pdf`, or `Team 1-feedback.pdf`. `12` does not match `123.pdf`.
- Missing or multiple matches stop the batch before any grade/file writes. Each
  listed folder supplies a separate attachment; do not list overlapping folders.
- Duplicate CSV IDs, repeated group members, and students absent from the course
  roster are rejected.

### Student List

Downloads all roster pages to `<output_folder>/<course_id>_student_list.csv`.
Columns include `sis_user_id`, numeric Canvas `id`, `integration_id`, `name`,
`sortable_name`, `fname`, and `lname`. Some API fields may be blank.

### Copy & Rename

Select a student CSV, an input template, an output folder, and comma-separated
zero-based column positions or column names (e.g. `0,1` or `sis_user_id,lname`).
Blank columns means the first column. Names are joined with underscores, followed
by the original template filename, lowercased with spaces replaced by underscores.
CSV identifiers are read as text to preserve leading zeroes.

### Sort Files

Select the CSV, input/output folders, naming columns, and ID-column position.
Naming columns become nested directories; blank means a directory per ID.
Source files are matched non-recursively by literal IDs bounded by
non-alphanumeric delimiters. A file matching more than one student is rejected.
The log reports students without files. **Move** requires confirmation and deletes
each source only after its destination has been written successfully.

### PDF → Excel

Reads fillable PDFs in the chosen folder (not subfolders). Blank field selection
extracts all fields. Otherwise, enter comma-separated **field names**, including
numeric names as text. Include all fields adds other fields to the selection.
Output includes `source_file` for provenance; this name is reserved. Invalid,
unreadable, or non-fillable PDFs stop the operation rather than silently creating
empty records. Output defaults to `pdf_form_data.xlsx` if not specified.

### Excel → PDF

The first spreadsheet column supplies the output filename (`<value>.pdf`). Other
column names must match PDF form field names. Text and choice fields on all pages
are filled; button/checkbox fields are left unchanged. Blank cells preserve the
template's default values. Each row starts from a fresh copy of the template.

### Team Builder

The GUI exposes input/output paths, block mappings, constraints, objectives,
exceptions, and solver settings directly; it does not load `team_config.json`.
Disable rules you do not need and remove or uncheck unused categorical/binary objective rows.
Enabled rules with missing columns cause an explicit error.
Each built-in constraint/objective has a short explanation displayed below its
controls. Custom-rule explanations update when you change the behavior or switch
between a hard constraint and a soft objective.

#### Priority sliders

Each soft objective has a **Very low → Low → Medium → High → Very high** slider.
Its checkbox turns it off. Categorical spread and binary balance have an editable
column, checkbox, and slider per row; use **+ Add column** or **Remove** as needed.
The description below each slider explains the behavior it favors.

The five levels map to relative weights **1, 2, 4, 8, 16**. Each step doubles an
objective's influence for the same normalized score improvement. This is **not**
a percentage, a guarantee of satisfaction, or a strict ordering: several smaller
preferences can outweigh a larger one. Hard constraints are never relaxed.
**Advanced: show/edit numeric weights** exposes the values (including custom
non-negative finite weights). Moving a slider replaces its custom weight with
one of the five preset values. Advanced weight 0 contributes nothing.

The GUI normalizes each objective **separately within each solver block**, using
data-aware lower/upper score bounds, before applying its priority. For example,
matching residence pairs no longer dominate simply because they generate larger
numbers than category diversity. Each categorical or binary column is a separate
objective. Preferred-pair exceptions share one overall priority; CSV weights
rank individual pairs within it (blank = 1 in the GUI).

Bounds account for team capacities, category counts, and eligible students, but
do not solve for the exact best/worst score under all hard constraints. Equal
priorities are therefore more comparable, **not guaranteed equal outcomes**.
Constant objectives have no influence. Defaults start residence/grade spread at
Medium, commute/Mandarin support at High, HPILSA/BB at Medium, and Pronouns/binary
balance at Very low; these are starting preferences, not calibrated teaching policy.

Script configs retain legacy raw-score behavior if `normalize_objectives` is
absent or false. Set `"normalize_objectives": true` at the top level to opt into
normalization, and set each objective's `weight` to the desired relative value.
For exceptions, `prefer_pair_weight` controls the overall objective (default 1);
`prefer_pair_default_weight` remains the fallback for individual CSV pairs
(legacy default 3). Do not assume old raw weights produce identical teams after
enabling normalization.

#### Additional constraints and objectives

In **Custom constraints and objectives**:

1. Select the Student Excel workbook and sheet, then click **Load Excel columns**.
   Column dropdowns update from that sheet; names can also be typed manually.
2. Click **+ Add custom rule**, optionally name it, and select a column.
3. Choose **Hard constraint** (mandatory for every team) or **Soft objective**
   (prefer satisfaction, with a Priority slider).
4. Choose a behavior and limit/target. For matching-member counts, supply the
   values to match as a comma-separated list. Quote a value containing commas.

| Behavior | Limit means | Example |
|---|---|---|
| At least / at most / exactly N matching members | Member count per team | At least 1 `Experienced` programmer |
| Never exactly N matching members | Forbidden member count per team | Never exactly 1 member matching the listed values |
| At least / at most N distinct values | Number of categories per team | At least 2 disciplines; at most 1 preferred meeting time |
| Team average at least / at most / equals target | Numeric column's average per team | Prefer an average grade of 75 |

Matching and distinct-category comparisons trim whitespace and ignore case.
Matching values are literal text, not substring searches; list multiple values
to count members matching **any** of them. Count limits must be non-negative
integers. Numeric columns and targets must contain finite numbers with at most
three decimal places and absolute values no greater than 1,000,000. Blanks in a
selected custom column are rejected rather than silently treated as zero or a
category. Generated `team_label`/`team_index` columns cannot be inputs.

Every rule applies independently to **every team within each block**. To specify
a range, add minimum and maximum rules for the same column. Numeric hard equality
is exact at the supported input precision; use a soft target if approximate
equality is intended. Hard rules may conflict and make a block infeasible; they
are never silently relaxed. The error lists enabled custom hard rules, but does
not claim to identify the particular conflicting rule.

Soft rules penalize departures from the target: shortfall/excess, absolute
distance for equality, or a one-point penalty for a forbidden exact count.
Numeric penalties measure average distance, so different team sizes do not get
different influence just because of size. Custom objectives participate in the
same normalization and weighting as existing objectives. An infeasible soft
target is allowed, but no priority can guarantee it will be satisfied.

When custom rules are enabled, the output adds a **CustomRules** audit sheet with
one row per rule/team: behavior, limit, matching values, weight, actual value,
deviation, and satisfaction. Custom hard checks contribute to TeamStats,
BlockStats, and failed-constraint flags. An unmet soft target is reported in the
audit sheet but is **not** a failed hard constraint. No custom sheet is added if
there are no enabled custom rules.

Custom rules can also be supplied in a script config:

```json
{
  "normalize_objectives": true,
  "custom_rules": [
    {
      "name": "Programming support",
      "col": "Programming",
      "mode": "hard",
      "behavior": "count_min",
      "values": ["Experienced"],
      "limit": 1
    },
    {
      "name": "Grade target",
      "col": "P1 Grade",
      "mode": "soft",
      "behavior": "average_exact",
      "limit": 75,
      "weight": 8
    }
  ]
}
```

Merge these keys into the existing config, not a standalone replacement.
Behavior codes: `count_min`, `count_max`, `count_exact`, `count_not_exact`,
`distinct_min`, `distinct_max`, `average_min`, `average_max`, `average_exact`.
Each rule also accepts `"enabled": false`. The GUI editor is per-session; use
JSON script configs to retain reusable rule definitions.

#### Rules and output

- Blocks prevent students from being assigned across incompatible tutorials.
- Team sizes must be positive integers. All listed sizes are supported; the
  planner preserves the original preference for fewer large teams (for `[4,5]`,
  it minimizes five-person teams). The chosen capacities are fixed before solving.
- Hard constraints: no previous teammates, long-commuter support, no single
  member in the configured gender group, no single off-campus member, BAND pairing.
- Soft objectives: categorical/grade spread, binary balance, residence/commute
  matching, Mandarin support, and preferred pairs. **Soft objectives are not guarantees.**
- The default gender-group values include `Non-binary`; review these with your
  teaching policy rather than assuming this classification fits every course.
- Unknown on-campus values are conservatively treated as off-campus for the hard
  rule. Review input values and assignment flags before using the output.
- Exceptions are off by default. If enabled, an existing CSV is required; it may
  be empty. Columns: `type,student_a,student_b,team_label,weight`. Types:
  `cannot_pair`, `prefer_pair`, `force_team`. Pair rows use two student IDs;
  `force_team` uses a label such as `BLOCK_A-T01`. Unused cells may be blank.
- Workbook sheets: Assignments, Summary, TeamStats, BlockStats, Flags. Statistics
  contain one row per team/block and checks honor enabled rules and configured
  BAND values. Flags also include informational warnings, not just failures.

For script use, edit `team_config.json` and run:

```powershell
python -m core.team_builder
```

Its input, output, and exception paths resolve relative to the configuration
directory. Supply your own `students.xlsx`; no real student data is included.
The PDF extractor also supports `python -m core.pdf_extractor` using `config.json`.
These noninteractive entry points refuse existing output files rather than prompting.

The legacy `cheesegrader.py` CLI uses `config.yml` and prompts before uploads,
overwrites, and moves. Prefer the `QUERCUS_API_TOKEN` environment variable over
putting credentials into this tracked configuration file.

### Seating Planner

1. Select the Team Builder workbook and load it with the room configuration. The
   `Assignments` sheet supplies one student per row, grouped by `team_label`.
2. To restrict a team, select it, choose the first and last allowed rows, and
   click **Set range**. Choose A–H to clear the restriction.
3. Click **Randomize seating**. Select a table on the map to see its capacity
   and occupants, or select a team in the list to see its full assignment.
4. Click **Export Excel** for one row per team with its main and overflow tables.
   Unseated teams stay in the list and are marked **Unseated**.

The supplied `seating_config.json` follows the MY 150 plan, with row A nearest the
video wall and table numbers increasing left to right across the aisles. Copy the
file to customize names, ordinary seats (`seats`), excluded tables (`excluded`),
and reserved overflow tables (`overflow`). Keep each section in physical order.
Section boundaries are aisles. The marked `wheelchair_spaces` are recorded on
the relevant tables. Set `wheelchair_seats` to the number of those spaces to
count toward capacity for a given session. The default counts ordinary chairs
and leaves overflow designations unset.

The planner seats as many teams as possible and then favors seating five-person
teams together. Four-person teams can use five-seat tables, and five-person teams
can use larger tables. A five-person team can also use a four-seat table and one
seat at an immediately neighboring overflow table in the same aisle section.
Overflow tables can serve multiple teams within their configured capacity.

## Tests

```powershell
python -B -m unittest discover -s tests -v
python -m pip check
```

Tests use synthetic CSV/Excel/PDF data in temporary directories and mocked HTTP.
They never contact Quercus or modify real keyring credentials. Python 3.13 CI is
configured to run on Windows, macOS, and Linux on pushes and PRs.
Live Canvas integration and packaged builds still need separate smoke testing.

## Portable build

```powershell
python -m pip install pyinstaller
python build.py
```

Copy the whole `dist/PraxisToolbox/` folder to a compatible machine on the same OS
and architecture. Python does not need to be installed on the target machine.
Build on the target OS; PyInstaller does not cross-compile. Validate the generated
application before distributing it.

## Project layout

- `app/main.py`: GUI, input capture, background-job coordination, confirmation dialogs.
- `src/`: checked Canvas API access, upload planning, file workflows, output safeguards.
- `core/`: PDF extraction/filling and CP-SAT team assignment/statistics.
- `tests/`: offline regression tests.
- `run.py`, `build.py`: source launcher and portable-build script.

These modules originated in separate teaching scripts and now include validation,
bug fixes, and safety checks; they are no longer verbatim copies of those scripts.
