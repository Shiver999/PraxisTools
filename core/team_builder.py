#!/usr/bin/env python3
"""
make_teams.py

Team assignment tool using OR-Tools CP-SAT.

Key features implemented:
- Teams formed within solver blocks (e.g., blocks composed of multiple tutorials)
- Team sizes 4 or 5 (configurable)
- Hard constraints:
  - No repeat teammates based on last term "Team" column
  - Gender rule: no team with exactly one female
  - BAND rule: if any BAND in {0,1} on a team, then exactly one such student and all others BAND==3
  - BAND1 Mandarin rule: if a team has any BAND==1 student, require >=2 Mandarin=="comfortable" students
- Soft objectives:
  - Categorical spread (e.g., HPILSA and BB diversity)
  - Binary balance (optional)
  - On-campus residence matching (pair-based reward)
  - Off-campus commute matching (pair-based reward using commute categories)
  - P1 Grade spread via bucket column
  - Exceptions CSV preferences (prefer_pair)
- Exceptions CSV (may be missing or empty without error):
  - cannot_pair, prefer_pair, force_team
- Output workbook includes:
  - Assignments, Summary, TeamStats, BlockStats, Flags
  - Constraint checks in TeamStats (gender + BAND pairing rule)

Run:
  python make_teams.py

Requires:
  pandas, openpyxl, ortools
"""

import json
import os
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd
from ortools.sat.python import cp_model


# ----------------------------
# Helpers: normalization
# ----------------------------

def normalize_str(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, float) and pd.isna(val):
        return ""
    return str(val).strip().lower()


def normalize_bool(val: Any) -> Optional[int]:
    """
    Convert spreadsheet truthy/falsey values into {0,1} where possible.
    Returns None for blank/unparseable.
    """
    if val is None:
        return None
    if isinstance(val, float) and pd.isna(val):
        return None
    if isinstance(val, bool):
        return 1 if val else 0
    if isinstance(val, (int, float)) and not pd.isna(val):
        return 1 if int(val) != 0 else 0
    s = str(val).strip().lower()
    if not s:
        return None
    if s in {"1", "true", "t", "yes", "y" , "Yes"}:
        return 1
    if s in {"0", "false", "f", "no", "n", "No"}:
        return 0
    # Sometimes spreadsheets encode "On Campus" as "On campus"/"Off campus"
    if s in {"on campus", "on-campus", "oncampus"}:
        return 1
    if s in {"off campus", "off-campus", "offcampus"}:
        return 0
    return None

def normalize_on_campus(val: Any) -> int:
    """
    Returns 1 if clearly on-campus, else 0.
    Conservative policy: unknown/blank/unparseable => 0 (treat as off-campus).
    This prevents 'single off-campus' teams caused by ambiguous values.
    """
    b = normalize_bool(val)
    if b in (0, 1):
        return b

    s = normalize_str(val)
    if not s:
        return 0  # conservative: blank treated as off-campus

    # Common textual variants
    if s in {"on campus", "on-campus", "oncampus"}:
        return 1
    if s in {"off campus", "off-campus", "offcampus"}:
        return 0

    # If it starts with 'y' treat as yes; starts with 'n' treat as no
    if s.startswith("y"):
        return 1
    if s.startswith("n"):
        return 0

    # Conservative default
    return 0

def normalize_int(val: Any) -> Optional[int]:
    """
    Convert spreadsheet numeric-ish values to int.
    Returns None for blanks/unparseable.
    """
    if val is None:
        return None
    if isinstance(val, float) and pd.isna(val):
        return None
    s = str(val).strip()
    if not s:
        return None
    try:
        return int(float(s))
    except Exception:
        return None


def norm_text(val: Any) -> str:
    """
    Robust text normalization for categorical comparisons.
    """
    if val is None or (isinstance(val, float) and pd.isna(val)):
        return ""
    return str(val).strip().lower()


def normalized_categories(series: pd.Series) -> List[str]:
    """
    Robust extraction of sorted, unique, non-empty categories as strings.
    Avoids mixed-type sort errors.
    """
    return sorted({
        str(v).strip()
        for v in series.dropna().tolist()
        if str(v).strip() != ""
    })


# ----------------------------
# Block mapping and P1 buckets
# ----------------------------

def apply_block_mapping(df: pd.DataFrame, cfg: Dict[str, Any]) -> pd.DataFrame:
    """
    Creates/overwrites a SOLVER_BLOCK column based on config-defined sets of tutorials.
    """
    bd = cfg.get("block_definition")
    if not bd:
        return df

    if bd.get("type") != "explicit_tutorial_sets":
        raise ValueError(f"Unknown block_definition.type: {bd.get('type')}")

    tutorial_col = bd.get("tutorial_col", "Tutorial")
    if tutorial_col not in df.columns:
        raise ValueError(f"Tutorial column '{tutorial_col}' not found (needed for block mapping).")

    tutorial_to_block: Dict[str, str] = {}
    for block_name, tutorials in bd.get("blocks", {}).items():
        if not isinstance(tutorials, list) or len(tutorials) == 0:
            raise ValueError(f"Block '{block_name}' has no tutorials listed.")
        for tut in tutorials:
            key = str(tut).strip()
            if key in tutorial_to_block and tutorial_to_block[key] != block_name:
                raise ValueError(
                    f"Tutorial '{key}' assigned to multiple blocks: "
                    f"'{tutorial_to_block[key]}' and '{block_name}'."
                )
            tutorial_to_block[key] = block_name

    out = df.copy()
    out["SOLVER_BLOCK"] = out[tutorial_col].astype(str).str.strip().map(tutorial_to_block)

    if out["SOLVER_BLOCK"].isna().any():
        missing = sorted(out.loc[out["SOLVER_BLOCK"].isna(), tutorial_col].astype(str).str.strip().unique().tolist())
        raise ValueError(f"The following tutorials are not assigned to any block in the config: {missing}")

    return out


def add_grade_buckets(df: pd.DataFrame, cfg: Dict[str, Any]) -> pd.DataFrame:
    """
    Adds a bucket column for P1 Grade spread objective (if enabled).
    """
    gcfg = cfg.get("objectives", {}).get("p1_grade_spread", {})
    if not gcfg.get("enabled", False):
        return df

    grade_col = gcfg.get("grade_col", "P1 Grade")
    out_col = gcfg.get("output_bucket_col", "P1_Grade_Bucket")
    edges = gcfg.get("bucket_edges", [0, 60, 70, 80, 90, 101])
    labels = gcfg.get("bucket_labels", ["<60", "60-69", "70-79", "80-89", "90-100"])

    if grade_col not in df.columns:
        return df

    out = df.copy()
    grades = pd.to_numeric(out[grade_col], errors="coerce")
    out[out_col] = pd.cut(grades, bins=edges, labels=labels, right=False, include_lowest=True)
    out[out_col] = out[out_col].astype(str).replace("nan", "")
    return out


# ----------------------------
# Exceptions
# ----------------------------

def load_exceptions(cfg: Dict[str, Any]) -> pd.DataFrame:
    """
    Returns a normalized exceptions dataframe with columns:
    type, student_a, student_b, team_label, weight

    Does NOT error if the file is missing or empty.
    """
    ex_cfg = cfg.get("exceptions", {})
    if not ex_cfg.get("enabled", False):
        return pd.DataFrame(columns=["type", "student_a", "student_b", "team_label", "weight"])

    path = ex_cfg.get("csv_path", "")
    if not path:
        return pd.DataFrame(columns=["type", "student_a", "student_b", "team_label", "weight"])

    if not os.path.exists(path) or os.path.getsize(path) == 0:
        return pd.DataFrame(columns=["type", "student_a", "student_b", "team_label", "weight"])

    try:
        df_ex = pd.read_csv(path)
    except Exception:
        # If file exists but is malformed, fail explicitly (this is usually a real issue)
        raise

    if df_ex.empty:
        return pd.DataFrame(columns=["type", "student_a", "student_b", "team_label", "weight"])

    for col in ["type", "student_a", "student_b", "team_label", "weight"]:
        if col not in df_ex.columns:
            df_ex[col] = None

    df_ex["type"] = df_ex["type"].astype(str).str.strip().str.lower()
    df_ex["student_a"] = df_ex["student_a"].astype(str).str.strip()
    df_ex["student_b"] = df_ex["student_b"].fillna("").astype(str).str.strip()
    df_ex["team_label"] = df_ex["team_label"].fillna("").astype(str).str.strip()
    df_ex["weight"] = pd.to_numeric(df_ex["weight"], errors="coerce")

    valid = {"cannot_pair", "prefer_pair", "force_team"}
    bad = df_ex.loc[~df_ex["type"].isin(valid)]
    if len(bad) > 0:
        raise ValueError(f"exceptions.csv contains invalid type(s): {sorted(bad['type'].unique().tolist())}")

    return df_ex


def build_student_key_lookup(
    df_block: pd.DataFrame,
    id_col: str,
    fallback_id_col: Optional[str],
) -> Dict[str, int]:
    """
    Map normalized ID strings (UTORid and optionally Email Address) to row index in df_block.
    """
    lookup: Dict[str, int] = {}
    for i in range(len(df_block)):
        if id_col in df_block.columns:
            v1 = df_block.loc[i, id_col]
            k1 = normalize_str(v1)
            if k1:
                lookup[k1] = i

        if fallback_id_col and fallback_id_col in df_block.columns:
            v2 = df_block.loc[i, fallback_id_col]
            k2 = normalize_str(v2)
            if k2:
                lookup[k2] = i
    return lookup


# ----------------------------
# Team sizing plan
# ----------------------------

@dataclass(frozen=True)
class TeamPlan:
    capacities: List[int]


def compute_team_capacities(n: int, allowed_sizes: List[int]) -> TeamPlan:
    """
    Compute a list of team sizes (capacities) that sums to n using allowed sizes.
    Preference: fewer larger teams (you can adjust preference if desired).
    """
    allowed_sizes = sorted(allowed_sizes)
    if n <= 0:
        return TeamPlan([])

    # General approach: try combinations of allowed sizes.
    # For your current use (4/5), this is fast and deterministic.
    best = None  # (key, capacities)

    for k in range(0, n + 1):
        # k = number of max-size teams, solve remainder with min-size
        max_size = allowed_sizes[-1]
        min_size = allowed_sizes[0]
        remaining = n - k * max_size
        if remaining < 0:
            continue
        if remaining % min_size != 0:
            continue
        m = remaining // min_size
        capacities = [max_size] * k + [min_size] * m

        # Key: prefer fewer 5s, then fewer teams (slightly)
        key = (k, len(capacities))
        if best is None or key < best[0]:
            best = (key, capacities)

    if best is None:
        raise ValueError(f"Cannot partition {n} students into team sizes {allowed_sizes}.")

    # Put larger teams first for readability
    capacities = sorted(best[1], reverse=True)
    return TeamPlan(capacities=capacities)


def make_block_label(block_key: Tuple[Any, ...]) -> str:
    return "-".join(str(v) for v in block_key)


# ----------------------------
# Core solver: one block
# ----------------------------

def solve_block(
    df_block: pd.DataFrame,
    cfg: Dict[str, Any],
    df_ex: pd.DataFrame,
    block_key: Tuple[Any, ...],
) -> pd.DataFrame:
    constraints = cfg.get("constraints", {})
    objectives = cfg.get("objectives", {})

    n = len(df_block)
    plan = compute_team_capacities(n, constraints["team_sizes_allowed"])
    capacities = plan.capacities
    num_teams = len(capacities)

    model = cp_model.CpModel()
    students = list(range(n))
    teams = list(range(num_teams))

    # x[s,t] = 1 if student s assigned to team t
    x = {(s, t): model.NewBoolVar(f"x_s{s}_t{t}") for s in students for t in teams}

    # Each student in exactly one team
    for s in students:
        model.Add(sum(x[(s, t)] for t in teams) == 1)

    # Team sizes
    for t in teams:
        model.Add(sum(x[(s, t)] for s in students) == capacities[t])

    # ----------------------------
    # Hard constraints
    # ----------------------------

    # Hard: no repeat teammates (last-term "Team")
    rpt_cfg = constraints.get("no_repeat_teammates", {})
    if rpt_cfg.get("enabled", False):
        prev_team_col = rpt_cfg.get("prev_team_col", "Team")
        if prev_team_col in df_block.columns:
            prev_groups = df_block.groupby(prev_team_col, dropna=False).indices
            for _, idxs in prev_groups.items():
                idxs = list(idxs)
                if len(idxs) < 2:
                    continue
                prev_val = df_block.loc[idxs[0], prev_team_col]
                if normalize_str(prev_val) == "":
                    continue

                # For each pair in that last-term team, forbid co-assignment now
                for i in range(len(idxs)):
                    for j in range(i + 1, len(idxs)):
                        s1, s2 = idxs[i], idxs[j]
                        for t in teams:
                            model.Add(x[(s1, t)] + x[(s2, t)] <= 1)
    # Hard constraint: If a team has any long-commute student (60-90min or >90min),
    # require at least two students with commute in {30-60min, 60-90min, >90min}.
    cs_cfg = constraints.get("commute_support_for_long_commuters", {})
    if cs_cfg.get("enabled", False):
        commute_col = cs_cfg.get("commute_col", "Commute")
        long_values = {str(v).strip().lower() for v in cs_cfg.get("long_values", ["60-90min", ">90min"])}
        support_values = {str(v).strip().lower() for v in cs_cfg.get("support_values", ["30-60min", "60-90min", ">90min"])}

        if commute_col not in df_block.columns:
            raise ValueError(f"commute_support_for_long_commuters enabled, but '{commute_col}' column not found.")

        commute_norm = [norm_text(df_block.loc[i, commute_col]) for i in students]

        is_long = [1 if commute_norm[i] in long_values else 0 for i in students]
        is_support = [1 if commute_norm[i] in support_values else 0 for i in students]

        for t in teams:
            long_count = model.NewIntVar(0, capacities[t], f"long_commute_count_t{t}")
            model.Add(long_count == sum(is_long[s] * x[(s, t)] for s in students))

            has_long = model.NewBoolVar(f"has_long_commute_t{t}")
            model.Add(long_count >= 1).OnlyEnforceIf(has_long)
            model.Add(long_count == 0).OnlyEnforceIf(has_long.Not())

            support_count = model.NewIntVar(0, capacities[t], f"support_commute_count_t{t}")
            model.Add(support_count == sum(is_support[s] * x[(s, t)] for s in students))

            # If there is at least one long-commute student, require >=2 support-category commuters
            model.Add(support_count >= 2).OnlyEnforceIf(has_long)

    # Hard: gender rule - not exactly one female per team
    g_cfg = constraints.get("gender_constraint", {})
    if g_cfg.get("enabled", False) and g_cfg.get("rule") == "not_exactly_one_female":
        gender_col = g_cfg.get("gender_col", "Gender")
        female_values = {normalize_str(v) for v in g_cfg.get("female_values", ["female", "f", "woman"])}

        is_female = []
        for i in students:
            val = normalize_str(df_block.loc[i, gender_col]) if gender_col in df_block.columns else ""
            is_female.append(1 if val in female_values else 0)

        for t in teams:
            female_count = model.NewIntVar(0, capacities[t], f"female_count_t{t}")
            model.Add(female_count == sum(is_female[s] * x[(s, t)] for s in students))
            model.Add(female_count != 1)

    # Hard constraint: No team may have exactly one off-campus student.
    n1oc_cfg = constraints.get("no_single_off_campus_member", {})
    if n1oc_cfg.get("enabled", False):
        on_campus_col = n1oc_cfg.get("on_campus_col", "On Campus")
        if on_campus_col not in df_block.columns:
            raise ValueError(
                f"no_single_off_campus_member enabled, but '{on_campus_col}' column not found."
            )

        offcampus = []
        for i in students:
            oc = normalize_on_campus(df_block.loc[i, on_campus_col])  # 1 or 0
            offcampus.append(1 - oc)

        for t in teams:
            off_count = model.NewIntVar(0, capacities[t], f"offcampus_count_t{t}")
            model.Add(off_count == sum(offcampus[s] * x[(s, t)] for s in students))
            model.Add(off_count != 1)


    # Hard: BAND pairing rule
    # If any BAND in {0,1} on a team -> exactly one such student AND all others BAND==3
    band_cfg = constraints.get("band_pairing_rule", {})
    if band_cfg.get("enabled", False):
        band_col = band_cfg.get("band_col", "BAND")
        low_values = set(band_cfg.get("low_values", [0, 1]))
        required = int(band_cfg.get("required_value_for_others", 3))

        if band_col in df_block.columns:
            band_val = [normalize_int(df_block.loc[i, band_col]) for i in students]
            is_low = [1 if (v in low_values) else 0 for v in band_val]
            is_req = [1 if (v == required) else 0 for v in band_val]

            for t in teams:
                low_count = model.NewIntVar(0, capacities[t], f"band_low_count_t{t}")
                req_count = model.NewIntVar(0, capacities[t], f"band_req_count_t{t}")

                model.Add(low_count == sum(is_low[s] * x[(s, t)] for s in students))
                model.Add(req_count == sum(is_req[s] * x[(s, t)] for s in students))

                has_low = model.NewBoolVar(f"band_has_low_t{t}")
                model.Add(low_count >= 1).OnlyEnforceIf(has_low)
                model.Add(low_count == 0).OnlyEnforceIf(has_low.Not())

                # If there is a low-band student:
                model.Add(low_count == 1).OnlyEnforceIf(has_low)
                model.Add(req_count == capacities[t] - 1).OnlyEnforceIf(has_low)


    # ----------------------------
    # Exceptions (hard + soft)
    # ----------------------------

    objective_terms = []

    block_label = make_block_label(block_key)
    student_lookup = build_student_key_lookup(df_block, cfg["id_col"], cfg.get("fallback_id_col"))

    ex_cfg = cfg.get("exceptions", {})
    if ex_cfg.get("enabled", False) and len(df_ex) > 0:
        df_pairs = df_ex[df_ex["type"].isin(["cannot_pair", "prefer_pair"])].copy()
        df_force = df_ex[df_ex["type"] == "force_team"].copy()

        # Hard: cannot_pair
        for _, r in df_pairs[df_pairs["type"] == "cannot_pair"].iterrows():
            a = normalize_str(r["student_a"])
            b = normalize_str(r["student_b"])
            if a in student_lookup and b in student_lookup:
                s1, s2 = student_lookup[a], student_lookup[b]
                for t in teams:
                    model.Add(x[(s1, t)] + x[(s2, t)] <= 1)

        # Soft: prefer_pair
        default_w = int(ex_cfg.get("prefer_pair_default_weight", 3))
        for _, r in df_pairs[df_pairs["type"] == "prefer_pair"].iterrows():
            a = normalize_str(r["student_a"])
            b = normalize_str(r["student_b"])
            if a in student_lookup and b in student_lookup:
                s1, s2 = student_lookup[a], student_lookup[b]
                w = int(r["weight"]) if pd.notna(r["weight"]) else default_w

                y = []
                for t in teams:
                    yt = model.NewBoolVar(f"prefer_{s1}_{s2}_t{t}")
                    model.Add(yt <= x[(s1, t)])
                    model.Add(yt <= x[(s2, t)])
                    model.Add(yt >= x[(s1, t)] + x[(s2, t)] - 1)
                    y.append(yt)
                objective_terms.append(w * sum(y))


        # Hard: force_team (team_label must target this block)
        for _, r in df_force.iterrows():
            a = normalize_str(r["student_a"])
            tl = r["team_label"].strip()
            if not tl:
                continue
            if not tl.startswith(f"{block_label}-T"):
                continue
            if a not in student_lookup:
                continue

            try:
                team_num = int(tl.split("-T")[-1])
                t_index = team_num - 1
            except Exception:
                raise ValueError(f"Invalid team_label in exceptions.csv: '{tl}'")

            if not (0 <= t_index < num_teams):
                raise ValueError(f"force_team target out of range for block {block_label}: '{tl}'")

            s = student_lookup[a]
            model.Add(x[(s, t_index)] == 1)

    # ----------------------------
    # Soft objectives
    # ----------------------------

    # Inject P1 bucket into categorical spread (if enabled)
    p1cfg = objectives.get("p1_grade_spread", {})
    if p1cfg.get("enabled", False):
        bucket_col = p1cfg.get("output_bucket_col", "P1_Grade_Bucket")
        w = int(p1cfg.get("weight", 1))
        objectives = dict(objectives)  # shallow copy
        objectives.setdefault("categorical_spread", [])
        objectives["categorical_spread"] = [{"col": bucket_col, "weight": w}] + objectives["categorical_spread"]

    # Soft: On-campus residence match (pair-based reward)
    oc_res_cfg = objectives.get("on_campus_residence_match", {})
    if oc_res_cfg.get("enabled", False):
        on_campus_col = oc_res_cfg.get("on_campus_col", "On Campus")
        residence_col = oc_res_cfg.get("residence_col", "Residence")
        weight = int(oc_res_cfg.get("weight", 1))

        if on_campus_col in df_block.columns and residence_col in df_block.columns:
            oncampus = []
            for i in students:
                v = normalize_bool(df_block.loc[i, on_campus_col])
                oncampus.append(1 if v == 1 else 0)

            residences = normalized_categories(df_block[residence_col])
            residences_norm = [r.strip() for r in residences if r.strip()]

            residence_of_student = [
                (str(df_block.loc[i, residence_col]).strip() if pd.notna(df_block.loc[i, residence_col]) else "")
                for i in students
            ]

            for t in teams:
                for r in residences_norm:
                    c = model.NewIntVar(0, capacities[t], f"oncampus_res_{t}_{r}_count")
                    model.Add(
                        c == sum(
                            oncampus[s] * x[(s, t)]
                            for s in students
                            if residence_of_student[s] == r
                        )
                    )

                    # reward pairs: c*(c-1) (safe domain for c-1 is [-1, cap-1])
                    c_minus_1 = model.NewIntVar(-1, capacities[t] - 1, f"oncampus_res_{t}_{r}_cm1")
                    model.Add(c_minus_1 == c - 1)

                    p2 = model.NewIntVar(0, capacities[t] * (capacities[t] - 1), f"oncampus_res_{t}_{r}_p2")
                    model.AddMultiplicationEquality(p2, [c, c_minus_1])

                    objective_terms.append(weight * p2)

    # Soft objective: If a team has BAND==1, prefer having >=2 Mandarin=="comfortable"
    b1o_cfg = objectives.get("band1_mandarin_comfortable_pair", {})
    if b1o_cfg.get("enabled", False):
        band_col = b1o_cfg.get("band_col", "BAND")
        band1_value = int(b1o_cfg.get("band1_value", 1))
        mandarin_col = b1o_cfg.get("mandarin_col", "Mandarin")
        comfortable_value = str(b1o_cfg.get("comfortable_value", "comfortable")).strip().lower()
        weight = int(b1o_cfg.get("weight", 1))

        if band_col in df_block.columns and mandarin_col in df_block.columns:
            band_vals = [normalize_int(df_block.loc[i, band_col]) for i in students]
            is_band1 = [1 if v == band1_value else 0 for v in band_vals]

            is_comfortable = [
                1 if norm_text(df_block.loc[i, mandarin_col]) == comfortable_value else 0
                for i in students
            ]

            for t in teams:
                band1_count = model.NewIntVar(0, capacities[t], f"band1_count_obj_t{t}")
                model.Add(band1_count == sum(is_band1[s] * x[(s, t)] for s in students))

                has_band1 = model.NewBoolVar(f"has_band1_obj_t{t}")
                model.Add(band1_count >= 1).OnlyEnforceIf(has_band1)
                model.Add(band1_count == 0).OnlyEnforceIf(has_band1.Not())

                comfortable_count = model.NewIntVar(0, capacities[t], f"mand_comf_count_obj_t{t}")
                model.Add(comfortable_count == sum(is_comfortable[s] * x[(s, t)] for s in students))

                has_two_comf = model.NewBoolVar(f"has_two_comf_t{t}")
                model.Add(comfortable_count >= 2).OnlyEnforceIf(has_two_comf)
                model.Add(comfortable_count <= 1).OnlyEnforceIf(has_two_comf.Not())

                # good = 1 iff (has_band1 AND has_two_comf)
                good = model.NewBoolVar(f"band1_comf_good_t{t}")
                model.Add(good <= has_band1)
                model.Add(good <= has_two_comf)
                model.Add(good >= has_band1 + has_two_comf - 1)

                # Reward only when a BAND==1 student exists and the team has >=2 "comfortable"
                objective_terms.append(weight * good)


    # Soft: Off-campus commute match (pair-based reward within commute bands)
    occ_cfg = objectives.get("off_campus_commute_match", {})
    if occ_cfg.get("enabled", False):
        on_campus_col = occ_cfg.get("on_campus_col", "On Campus")
        commute_col = occ_cfg.get("commute_col", "Commute")
        categories = occ_cfg.get("categories", ["0-30min", "30-60min", "60-90min", ">90min"])
        weight = int(occ_cfg.get("weight", 1))

        if on_campus_col in df_block.columns and commute_col in df_block.columns:
            categories_norm = [str(c).strip().lower() for c in categories if str(c).strip()]

            offcampus = []
            for i in students:
                v = normalize_bool(df_block.loc[i, on_campus_col])
                offcampus.append(1 if v == 0 else 0)

            commute_of_student = [norm_text(df_block.loc[i, commute_col]) for i in students]

            for t in teams:
                for cat in categories_norm:
                    c = model.NewIntVar(0, capacities[t], f"offcampus_commute_{t}_{cat}_count")
                    model.Add(
                        c == sum(
                            offcampus[s] * x[(s, t)]
                            for s in students
                            if commute_of_student[s] == cat
                        )
                    )

                    c_minus_1 = model.NewIntVar(-1, capacities[t] - 1, f"offcampus_commute_{t}_{cat}_cm1")
                    model.Add(c_minus_1 == c - 1)

                    p2 = model.NewIntVar(0, capacities[t] * (capacities[t] - 1), f"offcampus_commute_{t}_{cat}_p2")
                    model.AddMultiplicationEquality(p2, [c, c_minus_1])

                    objective_terms.append(weight * p2)

    # Soft: categorical spread (max distinct categories per team)
    for item in objectives.get("categorical_spread", []):
        col = item["col"]
        weight = int(item.get("weight", 1))
        if col not in df_block.columns:
            continue

        categories = normalized_categories(df_block[col])
        cat_of_student = [
            (str(df_block.loc[i, col]).strip() if pd.notna(df_block.loc[i, col]) else "")
            for i in students
        ]

        # present[t, cat] = 1 if category 'cat' present in team t
        present = {}
        for t in teams:
            for cat in categories:
                present[(t, cat)] = model.NewBoolVar(f"present_{col}_t{t}_{cat}")

        for t in teams:
            for cat in categories:
                members = [x[(s, t)] for s in students if cat_of_student[s] == cat]
                if not members:
                    model.Add(present[(t, cat)] == 0)
                else:
                    model.AddMaxEquality(present[(t, cat)], members)

        objective_terms.append(weight * sum(present[(t, cat)] for t in teams for cat in categories))

    # Soft: binary balance (minimize deviation from proportional distribution)
    for item in objectives.get("binary_balance", []):
        col = item["col"]
        weight = int(item.get("weight", 1))
        if col not in df_block.columns:
            continue

        b = []
        for i in students:
            v = normalize_bool(df_block.loc[i, col])
            b.append(v if v in (0, 1) else 0)

        total = sum(b)

        for t in teams:
            team_b = model.NewIntVar(0, capacities[t], f"{col}_count_t{t}")
            model.Add(team_b == sum(b[s] * x[(s, t)] for s in students))

            target = int(round(total * (capacities[t] / max(1, n))))
            dev = model.NewIntVar(0, capacities[t], f"{col}_dev_t{t}")
            model.Add(dev >= team_b - target)
            model.Add(dev >= target - team_b)

            objective_terms.append(-weight * dev)

    # Set objective
    if objective_terms:
        model.Maximize(sum(objective_terms))

    # Solve
    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = float(cfg.get("solver_max_time_seconds", 60.0))
    solver.parameters.num_search_workers = int(cfg.get("solver_num_workers", 8))

    status = solver.Solve(model)
    if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        raise RuntimeError(
            f"No feasible solution for block {block_label} with {n} students. "
            f"Constraints may be too tight or data may be inconsistent."
        )

    # Extract assignments
    assignments = []
    for s in students:
        t_assigned = next(t for t in teams if solver.Value(x[(s, t)]) == 1)
        assignments.append(t_assigned)

    out = df_block.copy()
    out["team_index"] = assignments
    out["team_label"] = [f"{block_label}-T{t+1:02d}" for t in out["team_index"]]
    return out


# ----------------------------
# Output statistics
# ----------------------------

def add_statistics_sheets(final: pd.DataFrame, cfg: Dict[str, Any], writer: pd.ExcelWriter) -> None:
    """
    Writes TeamStats, BlockStats, and Flags sheets into the workbook.
    Includes explicit constraint checks (gender + BAND pairing rule).
    Adds commute clustering stats for off-campus students.
    """
    block_cols = cfg["block_cols"]

    constraints = cfg.get("constraints", {})
    objectives = cfg.get("objectives", {})

    # Config references
    gender_cfg = constraints.get("gender_constraint", {})
    gender_col = gender_cfg.get("gender_col", "Gender")
    female_values = {str(v).strip().lower() for v in gender_cfg.get("female_values", ["female", "f", "woman"])}

    on_campus_col = objectives.get("on_campus_residence_match", {}).get("on_campus_col", "On Campus")
    residence_col = objectives.get("on_campus_residence_match", {}).get("residence_col", "Residence")

    commute_col = objectives.get("off_campus_commute_match", {}).get("commute_col", "Commute")

    band_col = constraints.get("band_pairing_rule", {}).get("band_col", "BAND")

    df = final.copy()

    # Derived fields
    if gender_col in df.columns:
        df["_is_female"] = df[gender_col].apply(lambda v: 1 if norm_text(v) in female_values else 0)
    else:
        df["_is_female"] = 0

    if on_campus_col in df.columns:
        df["_on_campus"] = df[on_campus_col].apply(normalize_on_campus)
    else:
        df["_on_campus"] = 0

    df["_off_campus"] = (1 - df["_on_campus"]).astype(int)

    if residence_col in df.columns:
        df["_residence"] = df[residence_col].apply(lambda v: str(v).strip() if pd.notna(v) else "")
    else:
        df["_residence"] = ""

    if commute_col in df.columns:
        df["_commute"] = df[commute_col].apply(norm_text)
    else:
        df["_commute"] = ""

    if band_col in df.columns:
        df["_band"] = df[band_col].apply(normalize_int)
    else:
        df["_band"] = None

    team_group_cols = block_cols + ["team_label"]

    # Team size
    team_sizes = df.groupby(team_group_cols).size().rename("team_size").reset_index()

    # Female counts
    female_counts = df.groupby(team_group_cols)["_is_female"].sum().rename("female_count").reset_index()

    # On-campus counts
    oncampus_counts = df.groupby(team_group_cols)["_on_campus"].sum().rename("on_campus_count").reset_index()

    # BAND distribution per team (robust to float / string)
    def band_counts(s: pd.Series) -> Dict[str, int]:
        out = {
            "band_0": 0, "band_1": 0, "band_2": 0, "band_3": 0,
            "band_other": 0, "band_missing": 0
        }
        for raw in s.tolist():
            if raw is None or (isinstance(raw, float) and pd.isna(raw)):
                out["band_missing"] += 1
                continue
            try:
                v = int(float(str(raw).strip()))
            except Exception:
                out["band_other"] += 1
                continue
            if v in (0, 1, 2, 3):
                out[f"band_{v}"] += 1
            else:
                out["band_other"] += 1
        return out

    band_dist = (
        df.groupby(team_group_cols, sort=False)["_band"]
        .apply(band_counts)
        .apply(pd.Series)
        .reset_index()
    )

    # On-campus residence concentration: top on-campus residence + its count
    def top_oncampus_residence(sub: pd.DataFrame) -> Tuple[str, int]:
        oc = sub[sub["_on_campus"] == 1]
        if len(oc) == 0:
            return ("", 0)
        vc = oc["_residence"].replace("", pd.NA).dropna().value_counts()
        if len(vc) == 0:
            return ("", 0)
        return (str(vc.index[0]), int(vc.iloc[0]))

    top_res = (
        df.groupby(team_group_cols, sort=False)[["_on_campus", "_residence"]]
        .apply(lambda g: pd.Series(
            top_oncampus_residence(g),
            index=["top_oncampus_residence", "top_oncampus_residence_count"]
        ))
        .reset_index()
    )

    # Off-campus commute concentration: top off-campus commute band + its count
    def top_offcampus_commute(sub: pd.DataFrame) -> Tuple[str, int]:
        oc = sub[sub["_off_campus"] == 1]
        if len(oc) == 0:
            return ("", 0)
        vc = oc["_commute"].replace("", pd.NA).dropna().value_counts()
        if len(vc) == 0:
            return ("", 0)
        return (str(vc.index[0]), int(vc.iloc[0]))

    top_commute = (
        df.groupby(team_group_cols, sort=False)[["_off_campus", "_commute"]]
        .apply(lambda g: pd.Series(
            top_offcampus_commute(g),
            index=["top_offcampus_commute_band", "top_offcampus_commute_count"]
        ))
        .reset_index()
    )

    # Assemble TeamStats
    team_stats = team_sizes.merge(female_counts, on=team_group_cols, how="left")
    team_stats = team_stats.merge(oncampus_counts, on=team_group_cols, how="left")
    team_stats = team_stats.merge(band_dist, on=team_group_cols, how="left")
    team_stats = team_stats.merge(top_res, on=team_group_cols, how="left")
    team_stats = team_stats.merge(top_commute, on=team_group_cols, how="left")

    team_stats["female_frac"] = team_stats["female_count"] / team_stats["team_size"]
    team_stats["on_campus_frac"] = team_stats["on_campus_count"] / team_stats["team_size"]
            # Off-campus count and check (no exactly one off-campus member)
    team_stats["off_campus_count"] = team_stats["team_size"] - team_stats["on_campus_count"]
    team_stats["check_offcampus_ok"] = team_stats["off_campus_count"] != 1

    # -------------------------
    # Explicit constraint checks
    # -------------------------

    # Check 1: Gender (not exactly one female)
    team_stats["check_gender_ok"] = team_stats["female_count"] != 1

    # Check 2: BAND pairing rule (if enabled)
    band_enabled = bool(constraints.get("band_pairing_rule", {}).get("enabled", False))
    if band_enabled:
        for c in ["band_0", "band_1", "band_3", "band_missing", "band_other"]:
            if c not in team_stats.columns:
                team_stats[c] = 0

        team_stats["band_low_count"] = team_stats["band_0"].fillna(0) + team_stats["band_1"].fillna(0)
        team_stats["band_expected_3_if_low"] = team_stats["team_size"] - 1

        team_stats["check_band_ok"] = (
            (team_stats["band_low_count"] == 0)
            | (
                (team_stats["band_low_count"] == 1)
                & (team_stats["band_3"].fillna(0) == team_stats["band_expected_3_if_low"])
            )
        )
    else:
        team_stats["band_low_count"] = 0
        team_stats["band_expected_3_if_low"] = None
        team_stats["check_band_ok"] = True



    team_stats["check_all_ok"] = (
    team_stats["check_gender_ok"]
    & team_stats["check_band_ok"]
    & team_stats["check_offcampus_ok"]
)


    # -------------------------
    # BlockStats
    # -------------------------

    block_sizes = df.groupby(block_cols).size().rename("block_size").reset_index()
    block_female = df.groupby(block_cols)["_is_female"].sum().rename("block_female").reset_index()
    block_oncampus = df.groupby(block_cols)["_on_campus"].sum().rename("block_on_campus").reset_index()

    def band_supply(s: pd.Series) -> Dict[str, int]:
        out = {"band_low_0_1": 0, "band_3": 0, "band_missing": 0}
        for v in s.tolist():
            if v is None or (isinstance(v, float) and pd.isna(v)):
                out["band_missing"] += 1
            else:
                try:
                    vi = int(float(str(v).strip()))
                except Exception:
                    continue
                if vi in (0, 1):
                    out["band_low_0_1"] += 1
                elif vi == 3:
                    out["band_3"] += 1
        return out

    block_band = (
        df.groupby(block_cols, sort=False)["_band"]
        .apply(band_supply)
        .apply(pd.Series)
        .reset_index()
    )

    block_stats = block_sizes.merge(block_female, on=block_cols, how="left")
    block_stats = block_stats.merge(block_oncampus, on=block_cols, how="left")
    block_stats = block_stats.merge(block_band, on=block_cols, how="left")

    block_checks = team_stats.groupby(block_cols)["check_all_ok"].all().rename("block_all_checks_ok").reset_index()
    block_stats = block_stats.merge(block_checks, on=block_cols, how="left")

    # -------------------------
    # Flags
    # -------------------------

    flags = team_stats.copy()
    flags["flag_failed_constraints"] = ~flags["check_all_ok"]
    flags["flag_no_females"] = flags["female_count"] == 0
    flags["flag_band_low_present"] = (flags.get("band_0", 0).fillna(0) + flags.get("band_1", 0).fillna(0)) > 0
    flags["flag_band_missing"] = flags.get("band_missing", 0).fillna(0) > 0
    flags["flag_single_offcampus_member"] = ~flags["check_offcampus_ok"]


    # Weak residence cluster: if >=2 on-campus students but top residence count < 2
    if "top_oncampus_residence_count" in flags.columns:
        flags["flag_weak_residence_cluster"] = (flags["on_campus_count"] >= 2) & (flags["top_oncampus_residence_count"] < 2)
    else:
        flags["flag_weak_residence_cluster"] = False

    # Weak commute cluster: if >=2 off-campus students but top commute count < 2
    offcampus_count = flags["team_size"] - flags["on_campus_count"]
    if "top_offcampus_commute_count" in flags.columns:
        flags["flag_weak_commute_cluster"] = (offcampus_count >= 2) & (flags["top_offcampus_commute_count"] < 2)
    else:
        flags["flag_weak_commute_cluster"] = False

    flag_cols = [c for c in flags.columns if isinstance(c, str) and c.startswith("flag_")]
    flags = flags[flags[flag_cols].any(axis=1)].reset_index(drop=True)

    # Write sheets
    team_stats.to_excel(writer, index=False, sheet_name="TeamStats")
    block_stats.to_excel(writer, index=False, sheet_name="BlockStats")
    flags.to_excel(writer, index=False, sheet_name="Flags")


# ----------------------------
# Main
# ----------------------------

def run(cfg: Dict[str, Any], log=print) -> None:
    """Run the full team-building pipeline from a config dictionary."""
    df = pd.read_excel(cfg["input_excel"], sheet_name=cfg.get("sheet_name", 0))

    # Apply block mapping (creates SOLVER_BLOCK)
    df = apply_block_mapping(df, cfg)

    # Add P1 grade buckets if enabled
    df = add_grade_buckets(df, cfg)

    # Ensure ID column exists
    id_col = cfg["id_col"]
    fallback_id_col = cfg.get("fallback_id_col")
    if id_col not in df.columns and (not fallback_id_col or fallback_id_col not in df.columns):
        raise ValueError(f"Need '{id_col}' or fallback '{fallback_id_col}' column to uniquely identify students.")
    if id_col not in df.columns and fallback_id_col in df.columns:
        df[id_col] = df[fallback_id_col].astype(str)

    # Group columns
    block_cols = cfg["block_cols"]
    for c in block_cols:
        if c not in df.columns:
            raise ValueError(f"Block column '{c}' not found in data. (Did block mapping run?)")

    # Load exceptions (safe if missing/empty)
    df_ex = load_exceptions(cfg)

    # Solve per block
    results = []
    for block_key, df_block in df.groupby(block_cols, sort=True):
        if not isinstance(block_key, tuple):
            block_key = (block_key,)
        df_block = df_block.reset_index(drop=True)
        solved = solve_block(df_block, cfg, df_ex, block_key)
        results.append(solved)

    final = pd.concat(results, ignore_index=True)

    out_path = cfg.get("output_excel", "team_assignments.xlsx")
    with pd.ExcelWriter(out_path, engine="openpyxl") as writer:
        final.to_excel(writer, index=False, sheet_name="Assignments")

        summary = final.groupby(cfg["block_cols"] + ["team_label"]).size().reset_index(name="team_size")
        summary.to_excel(writer, index=False, sheet_name="Summary")

        add_statistics_sheets(final, cfg, writer)

    log(f"Wrote: {out_path}")


def main(config_path: str = "team_config.json", log=print) -> None:
    with open(config_path, "r", encoding="utf-8") as f:
        cfg = json.load(f)
    run(cfg, log=log)


if __name__ == "__main__":
    main()
