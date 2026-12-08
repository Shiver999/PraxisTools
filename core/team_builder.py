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
- Soft objectives:
  - Prefer >=2 Mandarin=="comfortable" students on teams with a BAND==1 student
  - Categorical spread (e.g., HPILSA and BB diversity)
  - Binary balance (optional)
  - On-campus residence matching (pair-based reward)
  - Off-campus commute matching (pair-based reward using commute categories)
  - P1 Grade spread via bucket column
  - Exceptions CSV preferences (prefer_pair)
- Exceptions CSV (must exist if enabled; empty is allowed):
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
from pathlib import Path
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd
from ortools.sat.python import cp_model

from src.safety import atomic_write, check_outputs
from core.objectives import ObjectiveScores, categorical_bounds, pair_bounds, weight_value
from core.custom_rules import apply_rules, prepare_rules, rule_report


# ----------------------------
# Helpers: normalization
# ----------------------------

def normalize_str(val: Any) -> str:
    if val is None or pd.isna(val):
        return ""
    return str(val).strip().lower()


def normalize_bool(val: Any) -> Optional[int]:
    """
    Convert spreadsheet truthy/falsey values into {0,1} where possible.
    Returns None for blank/unparseable.
    """
    if val is None or pd.isna(val):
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
    if val is None or pd.isna(val):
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
    if val is None or pd.isna(val):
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

    Errors if enabled without an existing file; empty files are allowed.
    """
    ex_cfg = cfg.get("exceptions", {})
    if not ex_cfg.get("enabled", False):
        return pd.DataFrame(columns=["type", "student_a", "student_b", "team_label", "weight"])

    path = ex_cfg.get("csv_path", "")
    if not path or not os.path.isfile(path):
        raise ValueError("Exceptions are enabled; choose an existing CSV or disable exceptions.")
    if os.path.getsize(path) == 0:
        return pd.DataFrame(columns=["type", "student_a", "student_b", "team_label", "weight"])

    try:
        df_ex = pd.read_csv(path, dtype=str, keep_default_na=False)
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
                if k1 in lookup and lookup[k1] != i:
                    raise ValueError(f"Ambiguous student ID or fallback ID: {k1}")
                lookup[k1] = i

        if fallback_id_col and fallback_id_col in df_block.columns:
            v2 = df_block.loc[i, fallback_id_col]
            k2 = normalize_str(v2)
            if k2:
                if k2 in lookup and lookup[k2] != i:
                    raise ValueError(f"Ambiguous student ID or fallback ID: {k2}")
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
    Preference: fewer largest teams, preserving the original 4/5 policy.
    Uses every allowed size, including intermediate sizes.
    """
    if not allowed_sizes or any(type(s) is not int or s <= 0 for s in allowed_sizes):
        raise ValueError("Team sizes must be a non-empty list of positive integers.")
    allowed_sizes = sorted(set(allowed_sizes))
    if n <= 0:
        return TeamPlan([])

    plans = {0: ()}
    def preference(capacities):
        return tuple(capacities.count(s) for s in reversed(allowed_sizes[1:])) + (len(capacities),)
    for total in range(1, n + 1):
        candidates = [plans[total - s] + (s,) for s in allowed_sizes if total - s in plans]
        if candidates:
            plans[total] = min(candidates, key=preference)
    if n not in plans:
        raise ValueError(f"Cannot partition {n} students into team sizes {allowed_sizes}.")

    # Put larger teams first for readability
    capacities = sorted(plans[n], reverse=True)
    return TeamPlan(capacities=capacities)


def make_block_label(block_key: Tuple[Any, ...]) -> str:
    if len(block_key) == 1:
        return str(block_key[0])
    return "-".join(str(v).replace("%", "%25").replace("-", "%2D") for v in block_key)


def force_team_number(label: str, block_key: Tuple[Any, ...]) -> Optional[int]:
    block_label, separator, number = label.rpartition("-T")
    # Older exceptions use unescaped labels. The student ID determines the block.
    labels = {make_block_label(block_key), "-".join(str(v) for v in block_key)}
    if separator and block_label in labels and number.isdecimal():
        return int(number)
    return None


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

    scores = ObjectiveScores(cfg.get("normalize_objectives", False))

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
        default_w = weight_value(ex_cfg.get("prefer_pair_default_weight", 3))
        preference_terms = []
        preference_max = 0
        for _, r in df_pairs[df_pairs["type"] == "prefer_pair"].iterrows():
            a = normalize_str(r["student_a"])
            b = normalize_str(r["student_b"])
            if a in student_lookup and b in student_lookup:
                s1, s2 = student_lookup[a], student_lookup[b]
                w = weight_value(r["weight"]) if pd.notna(r["weight"]) else default_w

                y = []
                for t in teams:
                    yt = model.NewBoolVar(f"prefer_{s1}_{s2}_t{t}")
                    model.Add(yt <= x[(s1, t)])
                    model.Add(yt <= x[(s2, t)])
                    model.Add(yt >= x[(s1, t)] + x[(s2, t)] - 1)
                    y.append(yt)
                preference_terms.append(w * sum(y))
                preference_max += w

        # CSV weights rank pairs within this objective; its overall priority is separate.
        scores.add(sum(preference_terms), ex_cfg.get("prefer_pair_weight", 1), 0, preference_max)


        # Hard: force_team (team_label must target this block)
        for _, r in df_force.iterrows():
            a = normalize_str(r["student_a"])
            tl = r["team_label"].strip()
            if a not in student_lookup:
                continue

            team_num = force_team_number(tl, block_key)
            if team_num is None:
                continue
            t_index = team_num - 1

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
        w = weight_value(p1cfg.get("weight", 1))
        objectives = dict(objectives)  # shallow copy
        objectives.setdefault("categorical_spread", [])
        objectives["categorical_spread"] = [{"col": bucket_col, "weight": w}] + objectives["categorical_spread"]

    # Soft: On-campus residence match (pair-based reward)
    oc_res_cfg = objectives.get("on_campus_residence_match", {})
    if oc_res_cfg.get("enabled", False):
        on_campus_col = oc_res_cfg.get("on_campus_col", "On Campus")
        residence_col = oc_res_cfg.get("residence_col", "Residence")
        weight = weight_value(oc_res_cfg.get("weight", 1))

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

            residence_terms = []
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

                    residence_terms.append(p2)
            counts = [sum(oncampus[s] for s in students if residence_of_student[s] == r)
                      for r in residences_norm]
            scores.add(sum(residence_terms), weight, *pair_bounds(counts, capacities))

    # Soft objective: If a team has BAND==1, prefer having >=2 Mandarin=="comfortable"
    b1o_cfg = objectives.get("band1_mandarin_comfortable_pair", {})
    if b1o_cfg.get("enabled", False):
        band_col = b1o_cfg.get("band_col", "BAND")
        band1_value = int(b1o_cfg.get("band1_value", 1))
        mandarin_col = b1o_cfg.get("mandarin_col", "Mandarin")
        comfortable_value = str(b1o_cfg.get("comfortable_value", "comfortable")).strip().lower()
        weight = weight_value(b1o_cfg.get("weight", 1))

        if band_col in df_block.columns and mandarin_col in df_block.columns:
            band_vals = [normalize_int(df_block.loc[i, band_col]) for i in students]
            is_band1 = [1 if v == band1_value else 0 for v in band_vals]

            is_comfortable = [
                1 if norm_text(df_block.loc[i, mandarin_col]) == comfortable_value else 0
                for i in students
            ]

            mandarin_terms = []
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
                mandarin_terms.append(good)
            scores.add(sum(mandarin_terms), weight, 0,
                       min(num_teams, sum(is_band1), sum(is_comfortable) // 2))


    # Soft: Off-campus commute match (pair-based reward within commute bands)
    occ_cfg = objectives.get("off_campus_commute_match", {})
    if occ_cfg.get("enabled", False):
        on_campus_col = occ_cfg.get("on_campus_col", "On Campus")
        commute_col = occ_cfg.get("commute_col", "Commute")
        categories = occ_cfg.get("categories", ["0-30min", "30-60min", "60-90min", ">90min"])
        weight = weight_value(occ_cfg.get("weight", 1))

        if on_campus_col in df_block.columns and commute_col in df_block.columns:
            categories_norm = sorted({str(c).strip().lower() for c in categories if str(c).strip()})

            offcampus = []
            for i in students:
                v = normalize_bool(df_block.loc[i, on_campus_col])
                offcampus.append(1 if v == 0 else 0)

            commute_of_student = [norm_text(df_block.loc[i, commute_col]) for i in students]

            commute_terms = []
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

                    commute_terms.append(p2)
            counts = [sum(offcampus[s] for s in students if commute_of_student[s] == cat)
                      for cat in categories_norm]
            scores.add(sum(commute_terms), weight, *pair_bounds(counts, capacities))

    # Soft: categorical spread (max distinct categories per team)
    for item in objectives.get("categorical_spread", []):
        col = item["col"]
        weight = weight_value(item.get("weight", 1))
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

        counts = [cat_of_student.count(cat) for cat in categories]
        scores.add(sum(present[(t, cat)] for t in teams for cat in categories),
                   weight, *categorical_bounds(counts, capacities))

    # Soft: binary balance (minimize deviation from proportional distribution)
    for item in objectives.get("binary_balance", []):
        col = item["col"]
        weight = weight_value(item.get("weight", 1))
        if col not in df_block.columns:
            continue

        b = []
        for i in students:
            v = normalize_bool(df_block.loc[i, col])
            b.append(v if v in (0, 1) else 0)

        total = sum(b)

        deviations = []
        min_deviation = max_deviation = 0
        for t in teams:
            team_b = model.NewIntVar(0, capacities[t], f"{col}_count_t{t}")
            model.Add(team_b == sum(b[s] * x[(s, t)] for s in students))

            target = int(round(total * (capacities[t] / max(1, n))))
            dev = model.NewIntVar(0, capacities[t], f"{col}_dev_t{t}")
            model.AddAbsEquality(dev, team_b - target)

            deviations.append(dev)
            low = max(0, total - (n - capacities[t]))
            high = min(total, capacities[t])
            min_deviation += max(0, low - target, target - high)
            max_deviation += max(abs(low - target), abs(high - target))
        scores.add(-sum(deviations), weight, -max_deviation, -min_deviation)

    apply_rules(model, x, capacities, df_block, cfg.get("custom_rules", []), scores)

    # Set objective
    if scores.terms:
        model.Maximize(sum(scores.terms))

    # Solve
    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = float(cfg.get("solver_max_time_seconds", 60.0))
    solver.parameters.num_search_workers = int(cfg.get("solver_num_workers", 8))

    status = solver.Solve(model)
    if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        raise RuntimeError(
            f"No feasible solution for block {block_label} with {n} students. "
            f"Constraints may be too tight or data may be inconsistent. "
            f"Enabled custom hard rules: {[r.name for r in prepare_rules(df_block, cfg.get('custom_rules', [])) if r.mode == 'hard']}"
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

    offcampus_rule = constraints.get("no_single_off_campus_member", {})
    campus_source = (offcampus_rule if offcampus_rule.get("enabled", False)
                     else objectives.get("on_campus_residence_match", {}))
    on_campus_col = campus_source.get("on_campus_col", "On Campus")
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

    band_cfg = constraints.get("band_pairing_rule", {})
    low_values = set(band_cfg.get("low_values", [0, 1]))
    required = band_cfg.get("required_value_for_others", 3)
    band_rows = []
    for key, sub in df.groupby(team_group_cols, sort=False):
        row = dict(zip(team_group_cols, key))
        row.update(band_counts(sub["_band"]))
        row["band_low_count"] = sub["_band"].isin(low_values).sum()
        row["band_required_count"] = sub["_band"].eq(required).sum()
        band_rows.append(row)
    band_dist = pd.DataFrame(band_rows)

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
    team_stats["check_offcampus_ok"] = (
        team_stats["off_campus_count"] != 1
        if constraints.get("no_single_off_campus_member", {}).get("enabled", False) else True
    )

    # -------------------------
    # Explicit constraint checks
    # -------------------------

    # Check 1: Gender (not exactly one female)
    team_stats["check_gender_ok"] = (
        team_stats["female_count"] != 1 if gender_cfg.get("enabled", False) else True
    )

    # Check 2: BAND pairing rule (if enabled)
    band_enabled = bool(constraints.get("band_pairing_rule", {}).get("enabled", False))
    if band_enabled:
        for c in ["band_0", "band_1", "band_3", "band_missing", "band_other"]:
            if c not in team_stats.columns:
                team_stats[c] = 0

        team_stats["band_expected_required_if_low"] = team_stats["team_size"] - 1

        team_stats["check_band_ok"] = (
            (team_stats["band_low_count"] == 0)
            | (
                (team_stats["band_low_count"] == 1)
                & (team_stats["band_required_count"] == team_stats["band_expected_required_if_low"])
            )
        )
    else:
        team_stats["band_expected_required_if_low"] = None
        team_stats["check_band_ok"] = True
    team_stats["check_all_ok"] = (
        team_stats["check_gender_ok"]
        & team_stats["check_band_ok"]
        & team_stats["check_offcampus_ok"]
    )

    # Validate the other enabled hard rules against the actual assignments too.
    repeat_cfg = constraints.get("no_repeat_teammates", {})
    commute_cfg = constraints.get("commute_support_for_long_commuters", {})
    extra_checks = []
    for key, sub in df.groupby(team_group_cols, sort=False):
        row = dict(zip(team_group_cols, key))
        repeat_ok = True
        if repeat_cfg.get("enabled", False):
            previous = sub[repeat_cfg.get("prev_team_col", "Team")].map(normalize_str)
            repeat_ok = not previous[previous.ne("")].duplicated().any()
        commute_ok = True
        if commute_cfg.get("enabled", False):
            commutes = sub[commute_cfg.get("commute_col", "Commute")].map(norm_text)
            long_values = {norm_text(v) for v in commute_cfg.get("long_values", ["60-90min", ">90min"])}
            support_values = {norm_text(v) for v in commute_cfg.get("support_values", ["30-60min", "60-90min", ">90min"])}
            commute_ok = not commutes.isin(long_values).any() or commutes.isin(support_values).sum() >= 2
        row.update(check_no_repeat_ok=repeat_ok, check_commute_support_ok=commute_ok)
        extra_checks.append(row)
    team_stats = team_stats.merge(pd.DataFrame(extra_checks), on=team_group_cols, how="left")
    team_stats["check_all_ok"] &= team_stats["check_no_repeat_ok"] & team_stats["check_commute_support_ok"]
    custom = rule_report(final.reset_index(drop=True), cfg)
    if not custom.empty:
        hard = custom[custom["Mode"] == "hard"]
        if not hard.empty:
            checks = hard.groupby(team_group_cols)["Satisfied"].all().rename("check_custom_ok").reset_index()
            team_stats = team_stats.merge(checks, on=team_group_cols, how="left")
            team_stats["check_all_ok"] &= team_stats["check_custom_ok"]
        custom.to_excel(writer, index=False, sheet_name="CustomRules")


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

    block_band_rows = []
    for key, sub in df.groupby(block_cols, sort=False):
        if not isinstance(key, tuple):
            key = (key,)
        row = dict(zip(block_cols, key))
        row.update(band_supply(sub["_band"]))
        row["band_low_count"] = sub["_band"].isin(low_values).sum()
        row["band_required_count"] = sub["_band"].eq(required).sum()
        block_band_rows.append(row)
    block_band = pd.DataFrame(block_band_rows)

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
    flags["flag_band_low_present"] = flags["band_low_count"] > 0
    flags["flag_band_missing"] = flags["band_missing"].fillna(0) > 0
    flags["flag_single_offcampus_member"] = flags["off_campus_count"] == 1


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

def validate_input(df: pd.DataFrame, cfg: Dict[str, Any]) -> None:
    """Fail explicitly when enabled rules cannot be applied to the input."""
    if df.empty:
        raise ValueError("Student workbook contains no students.")
    prepare_rules(df, cfg.get("custom_rules", []))
    compute_team_capacities(0, cfg.get("constraints", {}).get("team_sizes_allowed", []))
    if float(cfg.get("solver_max_time_seconds", 60)) <= 0 or int(cfg.get("solver_num_workers", 8)) <= 0:
        raise ValueError("Solver time and worker count must be positive.")
    constraints = cfg.get("constraints", {})
    objectives = cfg.get("objectives", {})
    if type(cfg.get("normalize_objectives", False)) is not bool:
        raise ValueError("normalize_objectives must be true or false.")
    rules = [
        (constraints, "no_repeat_teammates", [("prev_team_col", "Team")]),
        (constraints, "gender_constraint", [("gender_col", "Gender")]),
        (constraints, "band_pairing_rule", [("band_col", "BAND")]),
        (constraints, "no_single_off_campus_member", [("on_campus_col", "On Campus")]),
        (constraints, "commute_support_for_long_commuters", [("commute_col", "Commute")]),
        (objectives, "on_campus_residence_match", [("on_campus_col", "On Campus"), ("residence_col", "Residence")]),
        (objectives, "off_campus_commute_match", [("on_campus_col", "On Campus"), ("commute_col", "Commute")]),
        (objectives, "band1_mandarin_comfortable_pair", [("band_col", "BAND"), ("mandarin_col", "Mandarin")]),
        (objectives, "p1_grade_spread", [("grade_col", "P1 Grade")]),
    ]
    for section, name, columns in rules:
        rule = section.get(name, {})
        if rule.get("enabled", False):
            if section is objectives:
                weight_value(rule.get("weight", 1))
            for key, default in columns:
                col = rule.get(key, default)
                if col not in df.columns:
                    raise ValueError(f"{name} enabled, but column '{col}' not found.")
    gender = constraints.get("gender_constraint", {})
    if gender.get("enabled", False) and gender.get("rule") != "not_exactly_one_female":
        raise ValueError("Unknown gender constraint rule.")
    for name in ("categorical_spread", "binary_balance"):
        for item in objectives.get(name, []):
            weight_value(item.get("weight", 1))
            if item["col"] not in df.columns:
                raise ValueError(f"{name} column '{item['col']}' not found.")


def run(cfg: Dict[str, Any], log=print, *, overwrite=False, confirm_overwrite=None) -> None:
    """Run the full team-building pipeline from a config dictionary."""
    # Preserve string IDs (including leading zeroes) without forcing numeric columns to strings.
    id_types = {col: str for col in (cfg["id_col"], cfg.get("fallback_id_col")) if col}
    df = pd.read_excel(cfg["input_excel"], sheet_name=cfg.get("sheet_name", 0), dtype=id_types)
    validate_input(df, cfg)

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
        df[id_col] = df[fallback_id_col]
    elif fallback_id_col and fallback_id_col in df.columns:
        missing = df[id_col].isna() | df[id_col].astype(str).str.strip().eq("")
        df.loc[missing, id_col] = df.loc[missing, fallback_id_col]
    ids = df[id_col].map(normalize_str)
    if ids.eq("").any() or ids.duplicated().any():
        raise ValueError("Student IDs must be non-blank and unique.")

    # Group columns
    block_cols = cfg["block_cols"]
    if not block_cols:
        raise ValueError("At least one block column is required.")
    for c in block_cols:
        if c not in df.columns:
            raise ValueError(f"Block column '{c}' not found in data. (Did block mapping run?)")
        if df[c].isna().any() or df[c].astype(str).str.strip().eq("").any():
            raise ValueError(f"Block column '{c}' contains blank values.")

    blocks = df.groupby(block_cols, sort=True)
    block_keys_by_label = {}
    for block_key, _ in blocks:
        label = make_block_label(block_key)
        if label in block_keys_by_label:
            raise ValueError(f"Distinct solver blocks share the label {label!r}. Use consistent types in block columns.")
        block_keys_by_label[label] = block_key

    # Validate exceptions before starting any solver.
    df_ex = load_exceptions(cfg)
    if cfg.get("exceptions", {}).get("enabled", False):
        weight_value(cfg["exceptions"].get("prefer_pair_weight", 1))
        weight_value(cfg["exceptions"].get("prefer_pair_default_weight", 3))
    lookup = build_student_key_lookup(df.reset_index(drop=True), id_col, fallback_id_col)
    for _, exception in df_ex.iterrows():
        refs = [exception["student_a"]]
        if exception["type"] != "force_team":
            refs.append(exception["student_b"])
        if any(normalize_str(ref) not in lookup for ref in refs):
            raise ValueError("Exceptions CSV references a blank or unknown student ID.")
        a = lookup[normalize_str(refs[0])]
        block_a = tuple(df.loc[a, c] for c in block_cols)
        if exception["type"] == "force_team":
            label = str(exception["team_label"])
            prefix = label.rpartition("-T")[0]
            # A current label belongs to its block, even if it is also a legacy alias.
            if block_keys_by_label.get(prefix, block_a) != block_a or force_team_number(label, block_a) is None:
                raise ValueError(f"force_team label does not target the student's block: {label!r}")
        else:
            b = lookup[normalize_str(refs[1])]
            if a == b:
                raise ValueError("A pair exception must reference two different students.")
            if exception["type"] == "prefer_pair" and block_a != tuple(df.loc[b, c] for c in block_cols):
                raise ValueError("prefer_pair students belong to different solver blocks.")

    out_path = cfg.get("output_excel", "team_assignments.xlsx")
    check_outputs([out_path], overwrite, confirm_overwrite,
                  inputs=[cfg["input_excel"]] + ([cfg["exceptions"]["csv_path"]] if cfg.get("exceptions", {}).get("csv_path") else []))

    # Solve per block
    log("Soft objectives: " + ("normalized priorities (relative preferences, not guarantees)."
                              if cfg.get("normalize_objectives", False) else "legacy raw-score weights."))
    results = []
    for block_key, df_block in blocks:
        df_block = df_block.reset_index(drop=True)
        label = make_block_label(block_key)
        log(f"Solving block {label}: {len(df_block)} students.")
        solved = solve_block(df_block, cfg, df_ex, block_key)
        results.append(solved)

    final = pd.concat(results, ignore_index=True)

    def write_workbook(path):
        with pd.ExcelWriter(path, engine="openpyxl") as writer:
            final.to_excel(writer, index=False, sheet_name="Assignments")
            summary = final.groupby(cfg["block_cols"] + ["team_label"]).size().reset_index(name="team_size")
            summary.to_excel(writer, index=False, sheet_name="Summary")
            add_statistics_sheets(final, cfg, writer)
    atomic_write(out_path, write_workbook)

    log(f"Wrote: {out_path}")


def main(config_path: str = "team_config.json", log=print) -> None:
    with open(config_path, "r", encoding="utf-8") as f:
        cfg = json.load(f)
    base = Path(config_path).resolve().parent
    for key in ("input_excel", "output_excel"):
        if cfg.get(key) and not Path(cfg[key]).is_absolute():
            cfg[key] = str(base / cfg[key])
    exceptions = cfg.get("exceptions", {})
    if exceptions.get("csv_path") and not Path(exceptions["csv_path"]).is_absolute():
        exceptions["csv_path"] = str(base / exceptions["csv_path"])
    run(cfg, log=log)


if __name__ == "__main__":
    main()
