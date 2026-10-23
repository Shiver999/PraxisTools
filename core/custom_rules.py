"""Validated, declarative per-team rules. No executable user expressions."""

from dataclasses import dataclass
from decimal import Decimal, DecimalException

import pandas as pd

from core.objectives import weight_value

NUMERIC_SCALE = 1000
BEHAVIORS = {
    "count_min": ("At least N matching members", "count", "min"),
    "count_max": ("At most N matching members", "count", "max"),
    "count_exact": ("Exactly N matching members", "count", "exact"),
    "count_not_exact": ("Never exactly N matching members", "count", "not_exact"),
    "distinct_min": ("At least N distinct values", "distinct", "min"),
    "distinct_max": ("At most N distinct values", "distinct", "max"),
    "average_min": ("Team average at least target", "average", "min"),
    "average_max": ("Team average at most target", "average", "max"),
    "average_exact": ("Team average equals target", "average", "exact"),
}


def _number(value, numeric):
    try:
        number = Decimal(str(value).strip())
        scaled = number * (NUMERIC_SCALE if numeric else 1)
        if not scaled.is_finite() or scaled != scaled.to_integral_value() or abs(scaled) > 10**9:
            raise ValueError
        if not numeric and scaled < 0:
            raise ValueError
        return int(scaled)
    except (DecimalException, ValueError, TypeError):
        detail = "finite numbers with at most 3 decimal places" if numeric else "non-negative whole numbers"
        raise ValueError(f"Use {detail} within the supported numeric range.") from None


def category(value):
    return "" if pd.isna(value) else str(value).strip().casefold()


@dataclass
class Rule:
    name: str
    col: str
    mode: str
    behavior: str
    limit: int
    matches: set
    weight: float
    values: list

    @property
    def kind(self):
        return BEHAVIORS[self.behavior][1]

    @property
    def operation(self):
        return BEHAVIORS[self.behavior][2]

    def measure(self, indices):
        values = [self.values[i] for i in indices]
        if self.kind == "average":
            return sum(values), self.limit * len(values), NUMERIC_SCALE * len(values)
        if self.kind == "count":
            return sum(v in self.matches for v in values), self.limit, 1
        return len(set(values)), self.limit, 1


def prepare_rules(df, rules):
    if not isinstance(rules, list):
        raise ValueError("custom_rules must be a list.")
    result = []
    names = set()
    for index, raw in enumerate(rules):
        if not isinstance(raw, dict):
            raise ValueError("Each custom rule must be an object.")
        if type(raw.get("enabled", True)) is not bool:
            raise ValueError("Custom rule 'enabled' must be true or false.")
        if raw.get("enabled", True) is False:
            continue
        name = str(raw.get("name", "")).strip() or f"Custom rule {index + 1}"
        try:
            col = raw.get("col")
            if not isinstance(col, str) or not col or col not in df.columns:
                raise ValueError(f"Input column not found: {col!r}")
            if col in {"team_label", "team_index"}:
                raise ValueError("Generated assignment columns cannot be used as rule inputs.")
            if name in names:
                raise ValueError("Rule names must be unique.")
            behavior = raw.get("behavior")
            if behavior not in BEHAVIORS:
                raise ValueError("Choose a supported behavior.")
            mode = raw.get("mode", "hard")
            if mode not in {"hard", "soft"}:
                raise ValueError("Mode must be 'hard' or 'soft'.")
            numeric = BEHAVIORS[behavior][1] == "average"
            limit = _number(raw.get("limit"), numeric)
            matches = raw.get("values", [])
            if BEHAVIORS[behavior][1] == "count":
                if not isinstance(matches, list) or not matches or any(not category(v) for v in matches):
                    raise ValueError("Select at least one non-blank matching value.")
                matches = {category(v) for v in matches}
            else:
                matches = set()
            data = df[col].tolist()
            if any(not category(v) for v in data):
                raise ValueError("The selected column contains blank cells; fill them before running.")
            values = [_number(v, True) for v in data] if numeric else [category(v) for v in data]
            weight = weight_value(raw.get("weight", 4)) if mode == "soft" else 0
            result.append(Rule(name, col, mode, behavior, limit, matches, weight, values))
            names.add(name)
        except (ValueError, TypeError) as exc:
            raise ValueError(f"{name}: {exc}") from None
    return result


def deviation(value, target, operation):
    if operation == "min":
        return max(0, target - value)
    if operation == "max":
        return max(0, value - target)
    if operation == "not_exact":
        return int(value == target)
    return abs(value - target)


def apply_rules(model, assignments, capacities, df, rules, scores):
    for rule_index, rule in enumerate(prepare_rules(df, rules)):
        terms = []
        max_penalty = 0
        for team, capacity in enumerate(capacities):
            prefix = f"custom_{rule_index}_t{team}"
            scale = 1
            target = rule.limit
            if rule.kind == "count":
                members = [i for i, v in enumerate(rule.values) if v in rule.matches]
                expression = sum(assignments[i, team] for i in members)
                low, high = max(0, len(members) - (len(df) - capacity)), min(capacity, len(members))
            elif rule.kind == "distinct":
                present = []
                for cat_index, value in enumerate(sorted(set(rule.values))):
                    flag = model.NewBoolVar(f"{prefix}_cat{cat_index}")
                    model.AddMaxEquality(flag, [assignments[i, team] for i, v in enumerate(rule.values) if v == value])
                    present.append(flag)
                expression = sum(present)
                low, high = 1, min(capacity, len(present))
            else:
                expression = sum(value * assignments[i, team] for i, value in enumerate(rule.values))
                ordered = sorted(rule.values)
                low, high = sum(ordered[:capacity]), sum(ordered[-capacity:])
                target *= capacity
                scale = NUMERIC_SCALE * capacity

            if rule.mode == "hard":
                if rule.operation == "min":
                    model.Add(expression >= target)
                elif rule.operation == "max":
                    model.Add(expression <= target)
                elif rule.operation == "not_exact":
                    model.Add(expression != target)
                else:
                    model.Add(expression == target)
                continue

            upper = max(deviation(low, target, rule.operation), deviation(high, target, rule.operation))
            if rule.operation == "not_exact":
                upper = 1 if low <= target <= high else 0
            penalty = model.NewIntVar(0, upper, f"{prefix}_penalty")
            if rule.operation == "min":
                model.AddMaxEquality(penalty, [0, target - expression])
            elif rule.operation == "max":
                model.AddMaxEquality(penalty, [0, expression - target])
            elif rule.operation == "not_exact":
                model.Add(expression == target).OnlyEnforceIf(penalty)
                model.Add(expression != target).OnlyEnforceIf(penalty.Not())
            else:
                model.AddAbsEquality(penalty, expression - target)
            terms.append(penalty * (1 / scale))
            max_penalty += upper / scale
        # One normalized preference per rule; team averages have equal influence
        # regardless of whether a team has four or five members.
        scores.add(-sum(terms), rule.weight, -max_penalty, 0)


def rule_report(df, cfg):
    rules = prepare_rules(df, cfg.get("custom_rules", []))
    rows = []
    for key, sub in df.groupby(cfg["block_cols"] + ["team_label"], sort=False):
        for rule in rules:
            value, target, scale = rule.measure(sub.index)
            gap = deviation(value, target, rule.operation)
            rows.append({**dict(zip(cfg["block_cols"] + ["team_label"], key)),
                         "Rule": rule.name, "Mode": rule.mode, "Column": rule.col,
                         "Behavior": BEHAVIORS[rule.behavior][0], "Limit": target / scale,
                         "Matching values": ", ".join(sorted(rule.matches)),
                         "Weight": rule.weight if rule.mode == "soft" else None,
                         "Actual": value / scale, "Deviation": gap / scale,
                         "Satisfied": gap == 0})
    return pd.DataFrame(rows)
